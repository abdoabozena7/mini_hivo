# Abozena — Tier 1 Quick Change Log (`docs/worklogs/abozena/LOG.md`)

Append **1 row** below for every small **Tier 1** code fix, minor refactor, or typo fix (no separate subfolder or `REPORT.md` needed), then run `python scripts/update_worklog_index.py` so accumulated small fixes stay visible in [`../INDEX.md`](../INDEX.md).

| Date | Area | Tier 1 Change (1 line) | Verification | PR / Commit |
| :--- | :--- | :--- | :--- | :--- |
| 2026-12-04 | `hivo/app_core/`, `hivo/tui/`, `dev_rules/` | Extract surface-agnostic `hivo/app_core/` (redaction, endpoints, paths, sessions, telemetry), wire `hivo/tui/` (`/retry`, auto-titling, mid-run `ask_user`), and add `dev_rules/orchestration_rules.md` §7 + AST parity gate. | `python scripts/check.py` (offline suite + `tests/test_app_core_parity.py`) | `main` |
| 2026-12-13 | README.md | Correct the README branch guide: main already contains the terminal UI and split linker/runner modules. | GitHub main tree path inspection; docs only | Issue #46 |
