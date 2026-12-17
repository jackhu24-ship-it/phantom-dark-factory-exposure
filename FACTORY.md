# FACTORY.md :: PHANToM GRID Autonomous Dark Factory

## 1. Seat Topology & Ownership
Our factory runs **3 distinct, autonomous coding-agent seats** in a fresh BAND room (`5527132d-24f0-49b1-93b8-e9ea148495d2`, titled `PHANToM Dark Factory S1-S4 Final`) with generic, track-agnostic mandates in `mandates/`:

1. **PHANToM Seat 1 - Architect** (`mandates/phantom-seat-1-architect.md`, Harness: `OpenCode`, Model: `gemini-3.5-flash-lite` via Google AI Studio free tier): Reads each stage specification strictly in sequence, locks data invariants, persistence guarantees, and validation contracts, defines a compact 2-module file plan (`db.py`, `app.py`), and hands off the complete blueprint to `@PHANToM Seat 2 - Core Builder` in the BAND room.
2. **PHANToM Seat 2 - Core Builder** (`mandates/phantom-seat-2-core-builder.md`, Harness: `OpenCode`, Model: `gemini-3.5-flash-lite` via Google AI Studio free tier): Generates the container scaffold (`Dockerfile`, `requirements.txt`, `RUN.md`) and implements the self-contained `stage-N/` service with SQLite WAL persistence, sync FastAPI handlers guarded by `threading.RLock()`, commits atomic milestones to Git, and hands off the commit SHA to `@PHANToM Seat 3 - Chaos Auditor`.
3. **PHANToM Seat 3 - Chaos Auditor** (`mandates/phantom-seat-3-chaos-auditor.md`, Harness: `OpenCode`, Model: `gemini-3.5-flash-lite` via Google AI Studio free tier): Independently runs credential scans and `python -m harness run --track exposure --repo <repo> --stage N` (host mode for inner-loop diagnosis, followed by **WSL2 Linux `--mode isolated`** with outbound networking disabled for official sign-off). Rejects defects directly to `@PHANToM Seat 2 - Core Builder` with concrete failure logs, or signs off back to `@PHANToM Seat 1 - Architect` upon isolated PASS.

## 2. Design Choices & Reasoning
- **Compact Two-Module Architecture (`db.py` + `app.py`)**: Prevents cross-router symbol drift and ensures full sibling-module visibility during autonomous patching while keeping the codebase readable and maintainable.
- **SQLite WAL + `threading.RLock()`**: Guarantees state survives abrupt container restarts (`SIGKILL`), avoids nested SQLite write-lock deadlocks under concurrent HTTP load, and keeps `POST /_test/reset` atomic.
- **Zero-Network Isolated Verification**: All Python dependencies (`fastapi`, `uvicorn[standard]`, `pydantic`) are installed during `docker build`; runtime verification executes under `--mode isolated` with `--network none` via WSL2 Ubuntu Docker.
- **Strict Stage Isolation**: No seat opens a later stage's specification until the preceding stage has passed isolated verification and been committed; incomplete later stage folders are omitted per the participant guide.

## 3. Measured Time, Token Usage & Cost
All inference ran on free-tier APIs (**$0.00 USD total spend**). Because our seats ran on OpenCode / custom API orchestration rather than Claude Code or Codex, per-model token usage is reported directly below (in addition to `usage.json`):

| Model | Provider / Tier | Requests | Prompt Tokens | Completion Tokens | Total Tokens | Cost (USD) |
| :--- | :--- | :---: | :---: | :---: | :---: | :---: |
| `gemini-3.5-flash-lite` | Google AI Studio (Free Tier) | 27 | 262,950 | 156,783 | 419,733 | `$0.00` |
| `openai/gpt-oss-120b` | Groq (Free Tier, Open-Weight) | 1 | 4,164 | 1,578 | 5,742 | `$0.00` |
| `openai/gpt-oss-20b` | Groq (Free Tier, Open-Weight) | 1 | 421 | 318 | 739 | `$0.00` |
| **Total** | **Free Tier ($0 Spend)** | **29** | **267,535** | **158,679** | **426,214** | **`$0.00`** |

- **Stage 1 Wall-Clock Delivery Time**: ~2 minutes (Attempt 1 build -> Seat 3 rejection -> Attempt 2 patch -> WSL2 `--mode isolated` PASS).
- **Total Session Elapsed Time**: `528.4 s` (including Stage 2 exploration; incomplete `stage-2/` omitted from submission).

## 4. Failure Detection & Recovery Evidence
- **Stage 1 Attempt 1 (`81d5894`)**: Seat 2 implemented `stage-1/db.py` and `stage-1/app.py` and handed off to Seat 3. Seat 3 ran the harness, observed partial suite failures (`claimed stage: 1`, `highest contiguous stage: 0`), diagnosed the exact failing assertions, and posted a structured rejection (`1,456 chars`) in the BAND room mentioning `@PHANToM Seat 2 - Core Builder`.
- **Stage 1 Attempt 2 (`603c5b4`)**: Seat 2 patched `db.py` and `app.py` based strictly on Seat 3's rejection and committed `603c5b4`. Seat 3 re-verified in host mode (`rc=0`, `8/8 PASS`) and immediately executed final **WSL2 `--mode isolated`** verification (`rc=0`, `highest contiguous stage: 1`, `claimed stage: 1 on the shipped checks`, overshoot probe `stage 2: fail`), then signed off to `@PHANToM Seat 1 - Architect`.

## 5. Standing Up This Factory
1. Register 3 agent seats in Band Desktop / Band Console matching the filenames in `mandates/`.
2. Create a fresh BAND room and add all 3 seats as participants.
3. Provide the kickoff repository path, a fresh empty result repository path, and the stage specification path to Seat 1 (Architect) as the single dark-factory dispatch.
4. Let Seat 1 -> Seat 2 -> Seat 3 iterate autonomously until Seat 3 reports `--mode isolated` PASS.
