# Changelog

All notable changes to the AI Web Automation Agent project will be documented in this file.

## [Unreleased]

### Performance (perf-and-miniwob)
- Page reading is one `page.evaluate` per step instead of four.
- After an action the agent waits for DOMContentLoaded and a short DOM-quiet
  window, not the `load` event: opening a page with a slow 3 s image went from
  3.3 s to 0.2 s. A click that starts a navigation now waits for the new
  document instead of reading the old one.
- On pages with more than 200 clickable elements, form fields and on-screen
  elements are kept first, so a search box below hundreds of links is visible
  to the planner. Page text has its own share of the prompt.
- The planner can return a short batch of same-page actions ("then"), so a
  login form costs one model call instead of three. `MAX_ACTIONS_PER_DECISION=1`
  turns it off.
- New settings: `LLM_REASONING_EFFORT`, `BROWSER_CDP_URL` (e.g. Lightpanda),
  `BROWSER_EXECUTABLE_PATH`, `SCREENCAST_ENABLED`, `DOM_QUIET_MS`,
  `DOM_QUIET_CAP_MS`, `SETTLE_TIMEOUT_MS`.
- Every run result carries per-phase timings.
- `backend/bench/`: MiniWoB++ benchmark harness and a browser-side profiler.

### Added
- **Validation Layer**: Introduced `backend/app/services/agent/validator.py` to parse constraints (GPU model, brand, price limit) from user goals and deterministically validate extracted items, appending a `validation_reason` string.
- **Backend Task Execution Fallback**: Added `_run_agent_background` in `backend/app/api/routes/tasks.py` that bypasses Redis and runs the `AgentLoop` as a FastAPI background task if Redis is unreachable (ideal for local SQLite dev).
- **Frontend UI Redesign**: 
  - `AgentChatPanel.tsx` created to format `ui_event` broadcasts into a chat-like messaging interface.
  - `ActionTimeline.tsx` created to show standard `raw_event` steps.
  - `LiveBrowserPanel.tsx` isolated for displaying real-time Chromium screenshots.
  - `ProductCard.tsx` designed to beautifully render extracted item specs (GPU, RAM, etc.) and validation reasons.
- **Replan Logic**: `AgentLoop` in `backend/app/services/agent/loop.py` automatically replans up to `default_replan_attempts` (2) if zero items match the strict validation criteria.
- **Testing**: Added Pytest config and two integration test scripts for the GPU validation logic and the local fallback route.

### Changed
- **WebSockets / Logging**: The `AgentLoop` method `_broadcast` now sends two simultaneous events per action: `raw_event` (original JSON payload) and `ui_event` (human-readable mapped string).
- **Playwright Stability**: In `backend/app/services/browser/controller.py`, `headless` changed to `False` for visible tracking, `timeout` increased to 30,000ms, wait strategies updated to `networkidle`, and an exponential-backoff retry helper added for all critical DOM interactions.
- **Extraction schemas**: Updated `backend/app/services/browser/extractor.py` to explicitly request specific hardware elements like `gpu`, `cpu`, `ram`, `storage`, and `validation_reason` from the LLM.

### Fixed
- Fixed an issue where tasks would report "Waiting for agent to start..." on single-machine environments without Redis.
- Fixed a bug in `_generate_summary` crashing on string-to-float price comparisons.
