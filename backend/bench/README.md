# Benchmarks

Two tools, both run from `backend/`.

## `bench/miniwob.py`: MiniWoB++ score

[MiniWoB++](https://github.com/Farama-Foundation/miniwob-plusplus) is a public
web-agent benchmark of 125 small web tasks (forms, menus, date pickers, email
inbox, tables, drag and drop...). Each page scores itself, so no judge model is
needed. The harness follows the protocol of ServiceNow's
[BrowserGym](https://github.com/ServiceNow/BrowserGym): seeded episodes, a long
time limit, the goal/timer/reward display removed from the page, and an
episode counts as a success when its raw reward is above 0.

The agent runs exactly as in the app (same perception, planner prompt and
browser actions). Two differences, both only on pages served from 127.0.0.1:
the login hand-over and the approval gate are skipped, because MiniWoB's
"passwords" are fake strings given in the task.

```bash
git clone --depth 1 https://github.com/Farama-Foundation/miniwob-plusplus ../../miniwob-plusplus

# backend/.env, for Gemini through its OpenAI-compatible endpoint:
#   OPENAI_API_KEY=<your Gemini API key>
#   OPENAI_BASE_URL=https://generativelanguage.googleapis.com/v1beta/openai/
#   OPENAI_MODEL=<the Gemini model id you use>
#   LLM_REASONING_EFFORT=low        # optional, less thinking per step

python -m bench.miniwob --miniwob-dir ../../miniwob-plusplus/miniwob/html \
    --rpm 10 --out miniwob_results.json
```

- `--rpm` keeps model calls under a free tier's per-minute limit.
- If a daily limit stops it, run the same command with `--resume`; episodes
  whose model call failed are not saved and run again.
- `--tasks click-button,login-user` runs a subset, `--seeds 5` runs five
  episodes per task (BrowserGym/AgentLab report 5).

The summary at the end (and in `miniwob_results.json`) gives the success rate,
episodes, tasks, mean steps, mean model calls and mean seconds per episode.
Report it with the model and the number of episodes, for example
"MiniWoB++ (125 tasks, 1 episode each, Gemini X): NN.N%".

Some tasks need drawing, dragging or reading a canvas (draw-line, drag-box,
count-shape...). This agent reads the DOM and has no drag or coordinate
actions, so it will fail those; that is part of the honest score.

## `bench/profile.py`: where the time goes

Times the browser side of the loop with a scripted planner standing in for the
model, so no API key is needed and the numbers do not depend on a provider.

```bash
python -m bench.profile --miniwob-dir ../../miniwob-plusplus/miniwob/html --repeats 3
python -m bench.profile --miniwob-dir ../../miniwob-plusplus/miniwob/html --repeats 3 --batch
```

`--batch` makes the scripted planner answer with batched actions, as the
planner now allows. The "heavy" workload is a local three-page site with
1,500 links and buttons and an image that takes 3 s to load on every page.

## Running on Lightpanda

[Lightpanda](https://github.com/lightpanda-io/browser) is a headless browser
built for AI agents and automation. It speaks CDP, so the agent can use it
instead of Chromium:

```bash
LIGHTPANDA_DISABLE_TELEMETRY=true ./lightpanda serve --host 127.0.0.1 --port 9222
BROWSER_CDP_URL=ws://127.0.0.1:9222 SCREENCAST_ENABLED=false python -m bench.profile ...
```

It renders nothing, so the live browser panel and human take-over do not work
on it, and canvas/visual tasks fail. Use it for unattended, text-and-forms runs.
