"""Time the agent's browser side with no LLM in the loop.

A scripted "oracle" planner stands in for the model, so every second measured
here is spent in the browser layer: reading the page, acting, and waiting for
the page to settle. LLM time is reported as a count of calls, since it depends
on the provider.

Two workloads:
  * miniwob: a few MiniWoB++ tasks the oracle can solve from the goal text.
  * heavy:   a local three-page site with 1,500 links and an image that takes
             3 s to load on every page, the way ads and trackers hold up the
             load event on real sites.

    python -m bench.profile --miniwob-dir ../../miniwob-plusplus/miniwob/html
"""

import argparse
import asyncio
import json
import os
import re
import statistics
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

_EL = re.compile(r'^\s*\[(\d+)\] <(\w+)([^>]*)>(?: "([^"]*)")?', re.M)


def elements(page_state: str) -> list[dict]:
    out = []
    for m in _EL.finditer(page_state):
        attrs = m.group(3)
        typ = re.search(r'type="([^"]*)"', attrs)
        out.append({"id": int(m.group(1)), "tag": m.group(2), "type": typ.group(1) if typ else None,
                    "name": m.group(4) or ""})
    return out


def act(action, **params):
    return {"action": action, "params": params, "description": action, "reasoning": "oracle"}


class OraclePlanner:
    """Solves a handful of tasks from the goal text, like a perfect model would.

    With ``batch=True`` it answers the way a model can once the planner accepts
    several actions per call (fill every field, then click), which is what the
    batched planner allows.
    """

    def __init__(self, batch: bool = False):
        self.batch = batch
        self.calls = 0
        self._queue: list[dict] = []
        self._done = False

    async def decide_next_action(self, goal, page_state, history, steps_left, extracted_count=0):
        self.calls += 1
        if self._done:
            return act("finish", result="done", success=True)
        plan = self._plan(goal, elements(page_state))
        self._done = True
        if self.batch and len(plan) > 1:
            return {**plan[0], "then": plan[1:]}
        self._queue = plan[1:]
        self._done = not self._queue
        self.decide_next_action = self._from_queue  # type: ignore[method-assign]
        return plan[0]

    async def _from_queue(self, goal, page_state, history, steps_left, extracted_count=0):
        self.calls += 1
        if self._queue:
            return self._queue.pop(0)
        return act("finish", result="done", success=True)

    def _plan(self, goal: str, els: list[dict]) -> list[dict]:
        quoted = re.findall(r'"([^"]*)"', goal)
        inputs = [e for e in els if e["tag"] in ("input", "textarea") and e["type"] not in ("submit", "button")]
        buttons = [e for e in els if e["tag"] == "button" or e["type"] == "submit"]

        def button(name):
            for b in buttons:
                if b["name"].strip().lower() == name.lower():
                    return b["id"]
            return buttons[-1]["id"]

        if goal.startswith("Click on the") and "button" in goal:
            return [act("click", element_id=button(quoted[0]))]
        if goal.startswith("Enter the username"):
            return [act("type", element_id=inputs[0]["id"], text=quoted[0]),
                    act("type", element_id=inputs[1]["id"], text=quoted[1]),
                    act("click", element_id=button("login"))]
        if goal.startswith("Enter the password"):
            return [act("type", element_id=inputs[0]["id"], text=quoted[0]),
                    act("type", element_id=inputs[1]["id"], text=quoted[0]),
                    act("click", element_id=button("submit"))]
        if goal.startswith("Enter") and "text field" in goal:
            return [act("type", element_id=inputs[0]["id"], text=quoted[0]),
                    act("click", element_id=button("submit"))]
        if goal.startswith("Focus into"):
            return [act("click", element_id=inputs[0]["id"])]
        raise ValueError(f"oracle cannot solve: {goal}")


MINIWOB_TASKS = ["click-button", "enter-text", "login-user", "enter-password", "focus-text"]


# ---------------------------------------------------------------------------
# Heavy local site
# ---------------------------------------------------------------------------

def _heavy_page(title: str, next_path: str, form: bool) -> bytes:
    links = "\n".join(f'<li><a href="/item/{i}">Item number {i}</a> <button>Add {i}</button></li>' for i in range(750))
    search = ('<form action="/results" method="get"><input name="q" placeholder="Search">'
              '<button type="submit">Search</button></form>') if form else ""
    return f"""<!doctype html><html><head><title>{title}</title></head><body>
<h1>{title}</h1>{search}<a id="next" href="{next_path}">Continue to the next page</a>
<img src="/slow.png?{title}" width="300" height="200" alt="banner">
<ul>{links}</ul></body></html>""".encode()


class _HeavyHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        if self.path.startswith("/slow.png"):
            time.sleep(3.0)
            body, ctype = b"\x89PNG\r\n\x1a\n", "image/png"
        elif self.path.startswith("/results"):
            body, ctype = _heavy_page("Results", "/", False), "text/html"
        elif self.path.startswith("/two"):
            body, ctype = _heavy_page("Page two", "/results?q=x", True), "text/html"
        else:
            body, ctype = _heavy_page("Page one", "/two", False), "text/html"
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class HeavyPlanner:
    """navigate, click through, search, finish."""

    def __init__(self, base: str):
        self.base = base
        self.calls = 0

    async def decide_next_action(self, goal, page_state, history, steps_left, extracted_count=0):
        self.calls += 1
        els = elements(page_state)
        n = len(history)
        if n == 0:
            return act("navigate", url=self.base + "/")
        if n == 1:
            nxt = next(e["id"] for e in els if e["name"].startswith("Continue"))
            return act("click", element_id=nxt)
        if n == 2:
            box = next(e["id"] for e in els if e["tag"] == "input")
            return act("type", element_id=box, text="shoes", submit=True)
        return act("finish", result="done", success=True)


async def run_heavy(base: str) -> dict:
    from app.services.agent.loop import AgentLoop

    agent = AgentLoop(task_id=str(uuid.uuid4()), goal="browse the heavy site")
    planner = HeavyPlanner(base)
    agent.planner = planner
    t0 = time.perf_counter()
    result = await agent.run()
    return {"wall_s": round(time.perf_counter() - t0, 2), "status": result["status"],
            "llm_calls": planner.calls, "timing": result["timing"],
            "per_step": [{k: (round(v, 3) if isinstance(v, float) else v) for k, v in t.items()}
                         for t in agent.timings]}


async def main_async(args) -> dict:
    from bench.miniwob import run_episode, serve

    report: dict = {"browser": os.environ.get("BROWSER_CDP_URL") or "chromium", "miniwob": [], "heavy": []}
    if args.miniwob_dir:
        base_url, server = serve(args.miniwob_dir)
        for task in MINIWOB_TASKS:
            for seed in range(args.repeats):
                planner = OraclePlanner(batch=args.batch)
                row = await run_episode(base_url, task, seed, planner=planner)
                row["llm_calls"] = planner.calls
                report["miniwob"].append(row)
                print(f"{task} seed={seed} success={row['success']} steps={row['steps']} "
                      f"llm_calls={planner.calls} wall={row['wall_s']}s", flush=True)
        server.shutdown()

    heavy = ThreadingHTTPServer(("127.0.0.1", 0), _HeavyHandler)
    threading.Thread(target=heavy.serve_forever, daemon=True).start()
    for _ in range(args.repeats):
        row = await run_heavy(f"http://127.0.0.1:{heavy.server_address[1]}")
        report["heavy"].append(row)
        print(f"heavy wall={row['wall_s']}s status={row['status']} {row['timing']}", flush=True)
    heavy.shutdown()

    def agg(rows, key):
        vals = [r[key] for r in rows]
        return round(statistics.mean(vals), 3) if vals else None

    report["summary"] = {
        "miniwob_mean_wall_s": agg(report["miniwob"], "wall_s"),
        "miniwob_success": sum(r["success"] for r in report["miniwob"]),
        "miniwob_episodes": len(report["miniwob"]),
        "miniwob_mean_llm_calls": agg(report["miniwob"], "llm_calls"),
        "miniwob_mean_browser_s": round(statistics.mean(
            [r["timing"].get("observe_s", 0) + r["timing"].get("act_s", 0) for r in report["miniwob"]]), 3)
        if report["miniwob"] else None,
        "heavy_mean_wall_s": agg(report["heavy"], "wall_s"),
    }
    print(json.dumps(report["summary"], indent=2))
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--miniwob-dir", default=None)
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--batch", action="store_true", help="oracle answers with batched actions")
    parser.add_argument("--out", default=None)
    args = parser.parse_args()
    os.environ.setdefault("SCREENCAST_ENABLED", "false")
    report = asyncio.run(main_async(args))
    if args.out:
        Path(args.out).write_text(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
