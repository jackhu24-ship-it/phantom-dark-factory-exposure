# PHANToM GRID — Dark Factory (`Exposure` Track)

- **Team**: PHANToM-GRID (`jackhu24`)
- **Track**: `exposure` (Stages 1–4)
- **Band Seats**: 3 autonomous seats (`PHANToM Seat 1 - Architect`, `PHANToM Seat 2 - Core Builder`, `PHANToM Seat 3 - Chaos Auditor`)

## Repository Layout
- `FACTORY.md` — Factory topology, design choices, spend/timing, and failure-recovery protocol
- `mandates/` — Generic per-seat mandates (`Harness:` and `Model:` headers, zero track vocabulary)
- `room.json` — Full BAND console session export
- `usage.json` — Harness token usage report
- `stage-1/` .. `stage-4/` — Self-contained Dockerized HTTP services per stage
