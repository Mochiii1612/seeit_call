# Runtime visibility (Phase 1 of the runtime and tools work, 30 Dec 2026)

The employee page's **Runtime** tab says what an AI employee actually runs on, and whether the dashboard and the
phone agent agree. It only reports: nothing on it changes a setting.

| Part | Where | Switch |
|---|---|---|
| The agent reports itself once a minute | `voice_agent/runtime_report.py`, started in `exotel_app.py`'s lifespan | `RUNTIME_REPORT=1` (agent), `./deploy.sh runtime-report on\|off` |
| The agent notes which version it serves | `voice_agent/routing.py` `_note_serving` | the same switch |
| The tab and `/employees/{id}/runtime.json` | `dashboard/runtime.py`, `_employee_runtime.html` | `RUNTIME_TAB=1` (dashboard), `./deploy.sh runtime-tab on\|off` |
| How long without a report is "not reporting" | `RUNTIME_FRESH_S` (dashboard, 90-900, default 180) | |
| The tables and functions | `dashboard/migrations/0080_runtime_visibility.sql` | rollback: `docs/RUNTIME_ROLLBACK.sql` |

What is reported is an allow-list (names, numbers, on/off): never a key, an address or an environment variable. It is
checked by the agent before sending, by the database when it arrives, and again by the dashboard before it is shown.
Host and pid are stored for the operator and cannot be read by the dashboard's database role. A business sees only the
platform's one configuration and the agents that serve its own employee.

Rollout order (each step is the owner's to approve): migrate and deploy the dashboard (the tab says "No agent has
reported yet"), then `./deploy.sh runtime-report on`, then `./deploy.sh runtime-tab on`; compare `./deploy.sh latency`
before and after.
