-- Documents you approve (30 Dec 2026, AI Employee 2.0 phase 5; dashboard/knowledge_health.py).
--   knowledge_sources.approved_at / approved_by   when, and by whom, an uploaded document (kind 'file') was approved:
--                                                 the facts read from a document not approved stay off calls. Every
--                                                 document already here is approved, so no employee changes; a new
--                                                 one is approved by its owner on the Knowledge tab, or at the
--                                                 employee's first go-live (its facts were reviewed while hiring)
ALTER TABLE knowledge_sources ADD COLUMN approved_at timestamptz;
ALTER TABLE knowledge_sources ADD COLUMN approved_by uuid REFERENCES users ON DELETE SET NULL;
UPDATE knowledge_sources SET approved_at = coalesce(fetched_at, created_at) WHERE kind = 'file';
