-- The Pipeline's WhatsApp messages, edited by the business (28 Dec 2026, the owner: "edit and publish whenever they
-- want"). Meta lets an approved message be edited once a day and 10 times a month, so an edit is never an edit at
-- Meta: each Publish is a new message under a name of its own, reviewed by Meta; until it is approved the version
-- before it keeps going out (dashboard/pipeline_whatsapp.py).
--
--   pipeline_templates   base: which of ours it is a version of (its name for the first, Callvilo's wording);
--                        version: 1 for that first one, then 2, 3, ...; params: the order the values go in when the
--                        business moved them ({{1}} is the first placeholder in its text: '{business,name}').

ALTER TABLE pipeline_templates ADD COLUMN base text NOT NULL DEFAULT '' CHECK (base ~ '^[a-z0-9_]{0,100}$');
ALTER TABLE pipeline_templates ADD COLUMN version integer NOT NULL DEFAULT 1 CHECK (version BETWEEN 1 AND 10000);
ALTER TABLE pipeline_templates ADD COLUMN params text[] NOT NULL DEFAULT '{}' CHECK (cardinality(params) <= 10);
UPDATE pipeline_templates SET base = name WHERE base = '';
CREATE INDEX pipeline_templates_versions ON pipeline_templates (number_id, base, language, version);
