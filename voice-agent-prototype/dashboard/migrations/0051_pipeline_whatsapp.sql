-- The Pipeline, part 3 (26 Dec 2026, the MayInKrish pilot): WhatsApp. The brochure and "interested?" sent by an
-- approved template after a call, the YES / NO buttons and resumes coming back (dashboard/pipeline_whatsapp.py).
--
--   pipeline_files      a workspace's brochures (students, colleges) and the resumes people send, kept here: the
--                       dashboard writes no files on the server. A brochure has a public token: Meta fetches it,
--                       and the template's "View brochure" button opens it.
--   pipeline_templates  the WhatsApp templates sent to Meta for each connected number, with their review status
--   pipeline_tasks      tries and the last error: a message that fails is tried again later, three times at most
--   pipeline_events     wa_message_id: a WhatsApp message (a button tap, a resume) is handled once
--   whatsapp_messages   filename (a document's), and template (which of ours a sent message was): a YES tap is
--                       matched to the template it answers

CREATE TABLE pipeline_files (
    id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    workspace_id  uuid NOT NULL REFERENCES workspaces ON DELETE CASCADE,
    kind          text NOT NULL CHECK (kind IN ('brochure_students', 'brochure_colleges', 'resume', 'document')),
    person_id     uuid,
    filename      text NOT NULL CHECK (length(filename) BETWEEN 1 AND 200),
    mime          text NOT NULL CHECK (length(mime) BETWEEN 3 AND 100),
    size_bytes    integer NOT NULL CHECK (size_bytes BETWEEN 1 AND 10485760),
    data          bytea NOT NULL,
    token         text UNIQUE CHECK (token ~ '^[A-Za-z0-9_-]{20,64}$'),
    uploaded_by   uuid REFERENCES users ON DELETE SET NULL,
    created_at    timestamptz NOT NULL DEFAULT now(),
    UNIQUE (workspace_id, id),
    FOREIGN KEY (workspace_id, person_id) REFERENCES pipeline_people (workspace_id, id) ON DELETE CASCADE,
    CHECK ((kind LIKE 'brochure_%') = (token IS NOT NULL)),
    CHECK ((kind IN ('resume', 'document')) = (person_id IS NOT NULL))
);
CREATE UNIQUE INDEX pipeline_files_one_brochure ON pipeline_files (workspace_id, kind) WHERE kind LIKE 'brochure_%';
CREATE INDEX pipeline_files_person ON pipeline_files (workspace_id, person_id);

-- The workspace's link for its brochures (/b/<token>/students): fixed once made, so an approved template's button
-- keeps working when a brochure is changed, and a sample brochure is served until one is uploaded.
ALTER TABLE workspaces ADD COLUMN brochure_token text UNIQUE CHECK (brochure_token ~ '^[A-Za-z0-9_-]{20,64}$');

CREATE TABLE pipeline_templates (
    id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    workspace_id  uuid NOT NULL REFERENCES workspaces ON DELETE CASCADE,
    number_id     uuid NOT NULL,
    name          text NOT NULL CHECK (name ~ '^[a-z0-9_]{1,100}$'),
    language      text NOT NULL CHECK (language ~ '^[a-z]{2}(_[A-Z]{2})?$'),
    category      text NOT NULL DEFAULT '' CHECK (length(category) <= 40),
    meta_id       text NOT NULL DEFAULT '' CHECK (length(meta_id) <= 40),
    status        text NOT NULL DEFAULT 'PENDING' CHECK (status ~ '^[A-Z_]{2,30}$'),
    reason        text NOT NULL DEFAULT '' CHECK (length(reason) <= 300),
    body          text NOT NULL DEFAULT '' CHECK (length(body) <= 1024),
    submitted_at  timestamptz NOT NULL DEFAULT now(),
    checked_at    timestamptz,
    UNIQUE (number_id, name, language),
    FOREIGN KEY (workspace_id, number_id) REFERENCES whatsapp_numbers (workspace_id, id) ON DELETE CASCADE
);

ALTER TABLE pipeline_tasks ADD COLUMN tries smallint NOT NULL DEFAULT 0 CHECK (tries BETWEEN 0 AND 20);
ALTER TABLE pipeline_tasks ADD COLUMN last_error text NOT NULL DEFAULT '' CHECK (length(last_error) <= 300);

ALTER TABLE whatsapp_messages ADD CONSTRAINT whatsapp_messages_workspace_id_id_key UNIQUE (workspace_id, id);
ALTER TABLE pipeline_events ADD COLUMN wa_message_id uuid UNIQUE;
ALTER TABLE pipeline_events ADD CONSTRAINT pipeline_events_wa_message FOREIGN KEY (workspace_id, wa_message_id)
    REFERENCES whatsapp_messages (workspace_id, id) ON DELETE SET NULL (wa_message_id);

ALTER TABLE whatsapp_messages ADD COLUMN filename text NOT NULL DEFAULT '' CHECK (length(filename) <= 200);
ALTER TABLE whatsapp_messages ADD COLUMN template text NOT NULL DEFAULT '' CHECK (template ~ '^[a-z0-9_]{0,100}$');

DO $$
DECLARE t text;
BEGIN
    FOREACH t IN ARRAY ARRAY['pipeline_files', 'pipeline_templates'] LOOP
        EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY', t);
        EXECUTE format('ALTER TABLE %I FORCE ROW LEVEL SECURITY', t);
        EXECUTE format('CREATE POLICY workspace_isolation ON %I USING (workspace_id = app_workspace())'
                       ' WITH CHECK (workspace_id = app_workspace())', t);
        EXECUTE format('CREATE POLICY owner_reads ON %I FOR ALL TO callvilo_owner USING (true) WITH CHECK (true)', t);
    END LOOP;
END $$;
GRANT SELECT, INSERT, UPDATE, DELETE ON pipeline_files TO callvilo_dashboard;
GRANT SELECT, INSERT, UPDATE, DELETE ON pipeline_templates TO callvilo_dashboard;

-- A brochure by its workspace's public link, for Meta and for the template's button: no sign-in, so it runs in
-- no workspace. Only brochures (never a resume): the newest of that kind, or no row (the sample is then served).
CREATE FUNCTION pipeline_brochure(p_token text, p_kind text)
RETURNS TABLE (workspace_id uuid, name text, filename text, mime text, data bytea, found boolean)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp
AS $$
    SELECT w.id, w.name, f.filename, f.mime, f.data, f.id IS NOT NULL FROM workspaces w
    LEFT JOIN pipeline_files f ON f.workspace_id = w.id AND f.kind = p_kind
    WHERE w.brochure_token = p_token AND w.pipeline AND w.status = 'active'
      AND p_kind IN ('brochure_students', 'brochure_colleges')
$$;
REVOKE ALL ON FUNCTION pipeline_brochure(text, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION pipeline_brochure(text, text) TO callvilo_dashboard;

-- The AI's WhatsApp to-dos that are due, across the workspaces with the Pipeline on (the worker runs in none).
CREATE FUNCTION pipeline_due_messages(p_now timestamptz, p_limit integer)
RETURNS TABLE (workspace_id uuid, task_id uuid)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp
AS $$
    SELECT t.workspace_id, t.id FROM pipeline_tasks t
    JOIN workspaces w ON w.id = t.workspace_id AND w.pipeline AND w.status = 'active'
    WHERE t.status = 'open' AND t.owner = 'ai'
      AND t.kind IN ('send_brochure', 'ask_resume', 'send_college_brochure')
      AND coalesce(t.due_at, t.created_at) <= p_now
    ORDER BY coalesce(t.due_at, t.created_at)
    LIMIT greatest(1, least(coalesce(p_limit, 10), 100))
$$;
REVOKE ALL ON FUNCTION pipeline_due_messages(timestamptz, integer) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION pipeline_due_messages(timestamptz, integer) TO callvilo_dashboard;

-- WhatsApp messages from people on a Pipeline's lists that it has not handled yet: a button tap, a document or a
-- photo (a resume), since the Pipeline was switched on.
CREATE FUNCTION pipeline_due_replies(p_limit integer)
RETURNS TABLE (workspace_id uuid, message_id uuid)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp
AS $$
    SELECT m.workspace_id, m.id FROM whatsapp_messages m
    JOIN workspaces w ON w.id = m.workspace_id AND w.pipeline AND w.status = 'active'
    JOIN whatsapp_chats c ON c.id = m.chat_id
    WHERE m.direction = 'in' AND NOT m.history AND m.kind IN ('button', 'interactive', 'document', 'image')
      AND m.at >= coalesce(w.pipeline_since, now())
      AND EXISTS (SELECT 1 FROM pipeline_people p WHERE p.workspace_id = m.workspace_id AND p.phone = c.phone)
      AND NOT EXISTS (SELECT 1 FROM pipeline_events e WHERE e.wa_message_id = m.id)
    ORDER BY m.at
    LIMIT greatest(1, least(coalesce(p_limit, 10), 100))
$$;
REVOKE ALL ON FUNCTION pipeline_due_replies(integer) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION pipeline_due_replies(integer) TO callvilo_dashboard;

-- The connected numbers with templates still under review, for the status check (every few minutes).
CREATE FUNCTION pipeline_pending_templates()
RETURNS TABLE (workspace_id uuid, number_id uuid)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp
AS $$
    SELECT DISTINCT t.workspace_id, t.number_id FROM pipeline_templates t
    JOIN whatsapp_numbers n ON n.id = t.number_id AND n.status = 'connected'
    WHERE t.status IN ('PENDING', 'IN_APPEAL')
$$;
REVOKE ALL ON FUNCTION pipeline_pending_templates() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION pipeline_pending_templates() TO callvilo_dashboard;
