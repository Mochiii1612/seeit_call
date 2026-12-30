# AI Employee 2.0: QA and production check (Phase 5, 30 Dec 2026)

This doc maps each of the 17 acceptance criteria to where the dashboard shows it and the test that proves it. The tests run on the throwaway Postgres; `deploy.sh` runs them on every push. The end-to-end test is
`test_ai_employee_2.py`. It sets up two businesses: Example Solar has Asha on the solar job and Ravi on the clinic job, and Bright Minds has Maya on coaching. It then drives the dashboard and the phone agent's loader against the same database.

## Acceptance criteria

| # | Criterion | Where it shows | Proved by |
|---|---|---|---|
| 1 | Every employee has visible instructions | Employee → Instructions tab, every workspace | test_instructions, test_ai_employee_2 (every section listed for all 3 employees) |
| 2 | The effective runtime prompt can be inspected | Instructions tab, "In calls (vN)" view + sample inbound/outbound notes from `voice_agent/effective_prompt.py`, the same code the agent runs | test_instructions, test_ai_employee_2 (agent routing loads exactly the prompt the tab shows) |
| 3 | Editing and publishing changes the runtime | Publish → `employee_versions` → agent `routing.Router.pick` | test_ai_employee_2 (edit → publish → the agent's `system_prompt` holds the new text; `loaded_at` stamped) |
| 4 | Version history works | Overview → Versions panel, Instructions tab version diff | test_instructions, test_ai_employee_2 |
| 5 | Previous versions can be restored | Versions panel → "Go back to this version" (puts that version into the draft; publishing makes it live, never silently) | test_ai_employee_2 (go back to v1 → draft matches v1 → publish → agent uses it) |
| 6 | Business knowledge is visible and editable | Knowledge tab (facts, topics, valid-until, checked), Business profile page (profile, offerings, fields) | test_knowledge, test_business |
| 7 | Documents have processing and approval statuses | Knowledge tab → Documents: Reading / Read / Couldn't be read, plus Approved / Not approved; facts from an unapproved document stay off calls | test_ai_employee_2 (approve, take off calls, the effect on the version's fact_ids), test_hire_doc |
| 8 | Website knowledge has sync status | Knowledge tab website card (status, last read, error); Knowledge health warns on failure or 90+ days old | test_knowledge |
| 9 | Unanswered questions become approved knowledge | Knowledge tab → Questions from calls → answer as FAQ fact or dismiss | test_knowledge |
| 10 | Pricing rules per business and employee | Instructions tab price rule (business default, employee override) → prompt `# Prices` + agent `price_policy` | test_knowledge, test_ai_employee_2 (business rule, employee override, the agent's rule) |
| 11 | Karthik's human-only pricing is enforced | Karthik v23 `price=team`: price facts and price-marked offering details are left out of his prompt; caller price questions are noted for the team | test_knowledge (price facts left out), test_business (price details left out), production check below |
| 12 | Actions show real execution status | Employee → Actions tab: On / Off / Can't run (with why) / Not available yet, last run, last 7 days, failures | test_actions |
| 13 | Multiple industries | Business profile industry templates (13 + general), hire catalogue incl. recruitment and professional services | test_business, test_industry_templates, test_dashboard_hire |
| 14 | Businesses stay isolated | Row-level security on every new table (offerings, knowledge_sources approval) | test_dashboard_db (RLS), test_ai_employee_2 (Bright Minds can't see or change Example Solar's employees, documents or offerings) |
| 15 | Existing employees and calls keep working | Old-format versions (no new sections, no price_policy) still load | test_ai_employee_2 (stripped old version loads), test_routing, test_prompt_cache, full deploy.sh list, production check below |
| 16 | No hidden business prompts contradicting the dashboard | Every prompt section and runtime note is shown in the Instructions tab | Audit: the code's only MayInKrish text is example wording for WhatsApp templates, and no employee's text is hard-coded |
| 17 | Failed updates never silently replace the working config | Publish is one transaction; a refused publish keeps the live version | test_ai_employee_2 (publish refused with steps emptied → the live version and agent are unchanged) |

## Production check (read-only, 30 Dec)

`validate_live.py` was run on the server against a dump of every live version. It wrote nothing, and its files were removed afterwards. All 5 live versions load in the agent's loader:

| Employee | Version | Number | Agent has loaded it | Price rule | Prompt size |
|---|---|---|---|---|---|
| Karthik | v23 | +918064265528 | yes | team (never says prices) | 24,297 chars |
| Swathi | v14 | none | no calls yet | say | 6,793 |
| Nandini | v2 | none | no calls yet | say | 7,079 |
| Sneha | v2 | none | no calls yet | say | 6,260 |
| Divya | v3 (paused) | none | no | say | 4,877 |

Every section in these prompts maps to a known layer. "Not loaded" only means no call has reached that version yet.

## Known limits

- Brochures in the Pipeline (`pipeline_files`) have no approval step of their own. Only the employee documents on the Knowledge tab do. WhatsApp templates already need approval before sending.
- A version snapshot holds the employee's own layers. The business-wide layers are not in the snapshot: business instructions, profile, offerings and price default. Going back to an old version therefore uses today's business layers. Changing a business layer marks every employee it reaches as having changes to publish.
- Documents that existed before migration 0078 count as approved, because they were already on calls. A new upload to an employee that is already live waits for approval. Uploads made before the first publish are approved by that first publish.
