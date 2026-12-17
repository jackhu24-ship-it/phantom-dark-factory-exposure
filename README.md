# PHANToM GRID — Dark Factory (`Exposure` Track)

- **Team**: PHANToM-GRID (`jackhu24`)
- **Track**: `exposure`
- **Completed & Verified Stage**: `stage-1/` (100% PASS under `--mode isolated`, `highest contiguous stage: 1`, `claimed stage: 1`)
- **BAND Room**: `PHANToM Dark Factory S1-S4 Final` (`5527132d-24f0-49b1-93b8-e9ea148495d2`)
- **Band Seats**:
  1. `PHANToM Seat 1 - Architect` (`mandates/phantom-seat-1-architect.md`)
  2. `PHANToM Seat 2 - Core Builder` (`mandates/phantom-seat-2-core-builder.md`)
  3. `PHANToM Seat 3 - Chaos Auditor` (`mandates/phantom-seat-3-chaos-auditor.md`)

## Repository Layout
- `README.md` — Team, track, and repository overview
- `FACTORY.md` — Factory seat topology, architectural design choices, measured time/tokens/cost (`$0.00`), and failure-recovery trace
- `mandates/` — Generic, track-agnostic per-seat mandates (`Harness:` and `Model:` headers, zero track vocabulary)
- `room.json` — Unmodified BAND full-session transcript export
- `usage.json` — Harness usage report
- `stage-1/` — Self-contained Dockerized HTTP service (`Dockerfile`, `RUN.md`, `requirements.txt`, `db.py`, `app.py`) verified with `--mode isolated`
