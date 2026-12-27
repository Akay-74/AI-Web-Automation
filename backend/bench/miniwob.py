"""MiniWoB++ benchmark for the agent.

Runs the agent's own perceive-decide-act loop on MiniWoB++ tasks and scores
each episode with the task's built-in reward, using the same protocol as
BrowserGym (ServiceNow): seeded episode, a long episode time limit, the human
display (goal text, timer, last reward) removed from the page, and success
meaning a raw reward above 0.

Setup:
    git clone https://github.com/Farama-Foundation/miniwob-plusplus
    # in backend/.env (or the environment): OPENAI_API_KEY, OPENAI_BASE_URL,
    # OPENAI_MODEL. For Gemini:
    #   OPENAI_BASE_URL=https://generativelanguage.googleapis.com/v1beta/openai/
    #   OPENAI_MODEL=gemini-2.5-flash
    python -m bench.miniwob --miniwob-dir ../../miniwob-plusplus/miniwob/html \
        --tasks all --seeds 1 --out miniwob_results.json

The 125 task names are BrowserGym's MiniWoB++ list.
"""

import argparse
import asyncio
import functools
import http.server
import json
import os
import random
import statistics
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Optional

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

ALL_TASKS = (
    "ascending-numbers bisect-angle book-flight book-flight-nodelay buy-ticket choose-date "
    "choose-date-easy choose-date-medium choose-date-nodelay choose-list circle-center click-button "
    "click-button-sequence click-checkboxes click-checkboxes-large click-checkboxes-soft "
    "click-checkboxes-transfer click-collapsible click-collapsible-2 click-collapsible-2-nodelay "
    "click-collapsible-nodelay click-color click-dialog click-dialog-2 click-link click-menu "
    "click-menu-2 click-option click-pie click-pie-nodelay click-scroll-list click-shades click-shape "
    "click-tab click-tab-2 click-tab-2-easy click-tab-2-hard click-tab-2-medium click-test "
    "click-test-2 click-test-transfer click-widget copy-paste copy-paste-2 count-shape count-sides "
    "daily-calendar drag-box drag-circle drag-cube drag-items drag-items-grid drag-shapes "
    "drag-shapes-2 drag-single-shape drag-sort-numbers draw-circle draw-line email-inbox "
    "email-inbox-delete email-inbox-forward email-inbox-forward-nl email-inbox-forward-nl-turk "
    "email-inbox-important email-inbox-nl-turk email-inbox-noscroll email-inbox-reply "
    "email-inbox-star-reply enter-date enter-password enter-text enter-text-2 enter-text-dynamic "
    "enter-time find-greatest find-midpoint find-word focus-text focus-text-2 form-sequence "
    "form-sequence-2 form-sequence-3 generate-number grid-coordinate guess-number highlight-text "
    "highlight-text-2 hot-cold identify-shape login-user login-user-popup multi-layouts "
    "multi-orderings navigate-tree number-checkboxes odd-or-even order-food phone-book read-table "
    "read-table-2 resize-textarea right-angle scroll-text scroll-text-2 search-engine "
    "sign-agreement simple-algebra simple-arithmetic social-media social-media-all "
    "social-media-some stock-market terminal text-editor text-transform tic-tac-toe unicode-test "
    "use-autocomplete use-autocomplete-nodelay use-colorwheel use-colorwheel-2 use-slider "
    "use-slider-2 use-spinner visual-addition"
).split()

# Hides the goal, timer and reward display, as BrowserGym does, so the agent
# only learns the goal from the utterance it is given.
_SETUP_JS = r"""([seed, maxTime]) => {
  const ids = ['reward-display', 'click-canvas', 'sync-task-cover'];
  const stash = {};
  let queryCopy = null;
  const remove = () => {
    core.clearTimer();
    document.body.removeEventListener('click', core.canvasDrawClick);
    queryCopy = document.getElementById('query').cloneNode(true);
    document.getElementById('query').innerHTML = '';
    for (const id of ids) {
      const el = document.getElementById(id);
      if (el) { el.remove(); stash[id] = el; }
    }
  };
  const restore = () => {
    document.getElementById('query').innerHTML = queryCopy.innerHTML;
    for (const id in stash) document.body.appendChild(stash[id]);
    core.createDisplay();
  };
  const getU = core.getUtterance, endE = core.endEpisode, startE = core.startEpisodeReal;
  core.getUtterance = () => { restore(); const u = getU(); remove(); return u; };
  core.endEpisode = (r, t, why) => { restore(); endE(r, t, why); remove(); };
  core.startEpisodeReal = () => { restore(); startE(); remove(); };
  remove();
  Math.seedrandom(seed);
  core.EPISODE_MAX_TIME = maxTime;
  core.startEpisodeReal();
}"""

_INFO_JS = "() => [WOB_RAW_REWARD_GLOBAL, WOB_DONE_GLOBAL, WOB_REWARD_REASON]"


class _QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *args):
        pass


def serve(directory: str) -> tuple[str, http.server.ThreadingHTTPServer]:
    handler = functools.partial(_QuietHandler, directory=directory)
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return f"http://127.0.0.1:{server.server_address[1]}/miniwob/", server


class Throttle:
    """Keeps model calls under a requests-per-minute limit (free API tiers)."""

    def __init__(self, rpm: float):
        self.interval = 60.0 / rpm if rpm > 0 else 0.0
        self._next = 0.0

    async def wait(self) -> None:
        if not self.interval:
            return
        now = time.monotonic()
        if now < self._next:
            await asyncio.sleep(self._next - now)
        self._next = max(now, self._next) + self.interval


async def run_episode(base_url: str, task: str, seed: int, planner=None, throttle: Optional[Throttle] = None) -> dict:
    from app.services.agent.loop import AgentLoop

    url = f"{base_url}{task}.html"
    holder: dict = {}

    async def prepare(browser) -> str:
        page = browser.page
        await page.goto(url, wait_until="load")
        await page.evaluate(_SETUP_JS, [seed, 10_000_000])
        await page.wait_for_function("() => WOB_TASK_READY")
        goal = await page.evaluate("() => core.getUtterance()")
        if isinstance(goal, dict):
            goal = goal.get("utterance", "")
        holder["goal"] = goal
        return goal

    async def is_done(browser) -> bool:
        try:
            _, done, _ = await browser.page.evaluate(_INFO_JS)
            return bool(done)
        except Exception:
            return False

    agent = AgentLoop(task_id=str(uuid.uuid4()), goal="", prepare=prepare, is_done=is_done, sandboxed=True)
    if planner is not None:
        agent.planner = planner
    if throttle is not None:
        decide = agent.planner.decide_next_action

        async def throttled(**kwargs):
            await throttle.wait()
            return await decide(**kwargs)

        agent.planner.decide_next_action = throttled

    # Read the reward before the loop closes the browser.
    reward_box: dict = {}
    original_close = agent.browser.close

    async def close_and_score():
        try:
            raw, done, reason = await agent.browser.page.evaluate(_INFO_JS)
            if agent.browser.page.url != url:
                raw, reason = 0, "left the task page"
            reward_box.update(raw=raw, done=done, reason=reason)
        except Exception as e:
            reward_box.update(raw=0, done=False, reason=f"could not read reward: {e}"[:200])
        await original_close()

    agent.browser.close = close_and_score

    t0 = time.perf_counter()
    result = await agent.run()
    wall = time.perf_counter() - t0
    raw = reward_box.get("raw") or 0
    return {
        "task": task,
        "seed": seed,
        "goal": holder.get("goal", ""),
        "success": float(raw) > 0,
        "raw_reward": raw,
        "env_done": bool(reward_box.get("done")),
        "reason": reward_box.get("reason"),
        "agent_status": result.get("status"),
        # A model call that failed (rate limit, network) says nothing about the
        # agent; such episodes are not saved, so --resume runs them again.
        "infra_error": str(result.get("summary", "")).startswith("Planner failed"),
        "llm_calls": sum(1 for t in agent.timings if "decide_s" in t),
        "steps": result.get("timing", {}).get("steps", 0),
        "timing": result.get("timing", {}),
        "wall_s": round(wall, 2),
    }


def summarize(rows: list[dict]) -> dict:
    n = len(rows)
    ok = sum(r["success"] for r in rows)
    steps = [r["steps"] for r in rows] or [0]
    walls = [r["wall_s"] for r in rows] or [0]
    return {
        "episodes": n,
        "tasks": len({r["task"] for r in rows}),
        "successes": ok,
        "success_rate": round(ok / n, 4) if n else 0.0,
        "mean_steps": round(statistics.mean(steps), 2),
        "mean_llm_calls": round(statistics.mean([r.get("llm_calls", 0) for r in rows] or [0]), 2),
        "mean_wall_s": round(statistics.mean(walls), 2),
        "median_wall_s": round(statistics.median(walls), 2),
    }


async def main_async(args) -> None:
    from app.config import get_settings

    settings = get_settings()
    base_url, server = serve(args.miniwob_dir)
    tasks = ALL_TASKS if args.tasks == "all" else args.tasks.split(",")
    rng = random.Random(args.seed_base)
    rows: list[dict] = []
    out = Path(args.out)
    if args.resume and out.exists():
        rows = json.loads(out.read_text()).get("episodes", [])
    done_keys = {(r["task"], r["seed"]) for r in rows}

    throttle = Throttle(args.rpm)
    errors = 0
    for task in tasks:
        for i in range(args.seeds):
            seed = rng.randint(0, 1_000_000)
            if (task, seed) in done_keys:
                continue
            row = await run_episode(base_url, task, seed, throttle=throttle)
            if row["infra_error"]:
                errors += 1
                print(f"SKIP {task} seed={seed}: model call failed, rerun with --resume", flush=True)
                continue
            rows.append(row)
            mark = "PASS" if row["success"] else "fail"
            print(f"{mark} {task} seed={seed} steps={row['steps']} llm_calls={row['llm_calls']} "
                  f"{row['wall_s']}s", flush=True)
            out.write_text(json.dumps({
                "model": settings.chat_model,
                "summary": summarize(rows),
                "episodes": rows,
            }, indent=2))

    server.shutdown()
    print(json.dumps({"model": settings.chat_model, **summarize(rows), "skipped_for_errors": errors}, indent=2))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--miniwob-dir", required=True, help="path to miniwob-plusplus/miniwob/html")
    parser.add_argument("--tasks", default="all", help="'all' or a comma-separated list")
    parser.add_argument("--seeds", type=int, default=1, help="episodes per task")
    parser.add_argument("--seed-base", type=int, default=0, help="makes the episode seeds repeatable")
    parser.add_argument("--out", default="miniwob_results.json")
    parser.add_argument("--resume", action="store_true", help="skip episodes already in --out")
    parser.add_argument("--rpm", type=float, default=0, help="max model calls per minute (0 = no limit)")
    args = parser.parse_args()
    os.environ.setdefault("SCREENCAST_ENABLED", "false")
    asyncio.run(main_async(args))


if __name__ == "__main__":
    main()
