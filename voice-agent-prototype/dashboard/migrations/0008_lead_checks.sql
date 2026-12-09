-- 0008: which of a lead's fields the caller confirmed, for "Check this" on Leads and the
-- Conversation page.
--
--   leads.field_checks   {field key: "confirmed" | "corrected" | "unconfirmed"} for the fields
--                        the agent reads back to the caller (name and locality; see
--                        voice_agent/details.py): "confirmed", the caller said yes when it was
--                        read back; "corrected", they said no, gave it again and said yes to the
--                        new one; "unconfirmed", neither. The dashboard flags the last two. A
--                        field with no entry is not one that is read back.
--
-- The leads written before this had no read-back at all, so their name and locality, where
-- given, are marked "unconfirmed": nobody checked them with the caller.

ALTER TABLE leads ADD COLUMN field_checks jsonb NOT NULL DEFAULT '{}'
    CHECK (jsonb_typeof(field_checks) = 'object');

UPDATE leads SET field_checks = (
    SELECT coalesce(jsonb_object_agg(key, 'unconfirmed'), '{}')
    FROM jsonb_each_text(fields)
    WHERE key IN ('name', 'locality') AND coalesce(value, '') <> '')
WHERE field_checks = '{}' AND fields ?| array['name', 'locality'];
