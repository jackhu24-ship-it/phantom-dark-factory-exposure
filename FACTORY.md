# FACTORY.md :: PHANToM GRID Autonomous Dark Factory

## 1. Seat Topology & Ownership
Our factory runs 3 specialized coding-agent seats in a BAND room (`f9898209-dc33-4cd8-8ffc-791c33327e80`) using open-weight models (`openai/gpt-oss-120b`):
1. **PHANToM Seat 1 - Architect** (`mandates/phantom-seat-1-architect.md`): Reads stage specifications, locks data invariants, designs persistence & concurrency contracts, and dispatches implementation specs to Seat 2.
2. **PHANToM Seat 2 - Core Builder** (`mandates/phantom-seat-2-core-builder.md`): Implements each self-contained `stage-N/` service (`Dockerfile`, `RUN.md`, HTTP handlers, SQLite WAL persistence, and browser UI when required) and commits atomic stage milestones.
3. **PHANToM Seat 3 - Chaos Auditor** (`mandates/phantom-seat-3-chaos-auditor.md`): Builds isolated Docker containers (`--mode isolated`, no outbound network), runs verification suites, audits for secret leakage, and either rejects with concrete failure logs or signs off back to Seat 1.

## 2. Design Choices & Reasoning
- **SQLite WAL + Immediate Atomic Persistence**: Guarantees state survives abrupt container restarts (`SIGKILL`) without losing acknowledged responses.
- **Deterministic Validation Order**: Enforces auth -> role -> path lookup -> schema validation -> idempotency -> logical clock -> state checks consistently across all endpoints.
- **Zero-Network Isolated Builds**: All dependencies are installed during `docker build`; runtime runs with `--network none`.

## 3. Failure Detection & Recovery
When Seat 3 detects a Docker build error, isolated harness failure, latency > 1s, or state mismatch after restart, it rejects the build in the BAND room with exact logs and `@PHANToM Seat 2 - Core Builder` must patch and re-commit before Seat 3 re-verifies.
