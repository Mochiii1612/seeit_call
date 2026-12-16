-- WhatsApp AI chat (W2, 15 Dec 2026): a business's WhatsApp number answered by its AI employee, through
-- Meta's own WhatsApp Cloud API (dashboard/whatsapp*.py). Nothing here sends a message.
--
--   whatsapp_numbers   a WhatsApp business number connected to a workspace: Meta's ids for it (the phone
--                      number id the webhooks name, its WhatsApp Business Account), the employee that
--                      answers on it, whether the AI replies (off until the owner turns it on), and our
--                      access token for it, sealed with AES-GCM under CALLVILO_SECRET and bound to the
--                      workspace (dashboard/whatsapp_api.py). connected_via: 'signup' (the owner's own
--                      Embedded Signup) or 'admin' (./deploy.sh whatsapp-connect, by us). coexistence: the
--                      number stays in the owner's WhatsApp Business app too, and what they send from it
--                      comes to us as echoes.
--   whatsapp_chats     one customer on one number. Keyed by Meta's business-scoped user id (BSUID,
--                      user_id), which every webhook carries; their phone number is kept when Meta gives
--                      it (a customer with a username may hide it). last_in_at: their last message, which
--                      opens WhatsApp's 24-hour window for free-form replies. ai_paused_until: the AI does
--                      not reply in this chat before then ('infinity': until someone hands it back);
--                      paused_why says who paused it. reply_due_at / lead_due_at: when the worker is to
--                      reply / note the lead; claimed_at: a worker has it (released after 2 minutes).
--   whatsapp_messages  every message in and out, once (wamid UNIQUE: Meta sends a webhook again until we
--                      answer 200). author: customer, ai, team (sent from the dashboard), business_app
--                      (an echo of a message the owner sent from their WhatsApp Business app). status
--                      follows Meta's statuses webhook (sent, delivered, read, failed) and keeps the
--                      pricing category Meta gives each message, for the pricing still to be settled.
--   leads.wa_chat_id   a lead noted from a chat, as call_id is for a call. call_id stays NULL, so the
--                      callback queue (queue_callback) never dials from a chat.
--
-- The webhook and the worker don't know the workspace until they ask, so two functions run as their
-- owner (the dialler's pattern, migrations/0025):
--   whatsapp_route(phone_number_id, waba_id)   the numbers a webhook is about
--   whatsapp_claim(now, kind, n)               the chats due a reply ('reply') or a lead note ('lead')
-- Everything else is done inside the workspace's own transaction, under row-level security.
--
-- Only adds.

CREATE TABLE whatsapp_numbers (
    id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    workspace_id     uuid NOT NULL REFERENCES workspaces ON DELETE CASCADE,
    phone_number_id  text NOT NULL UNIQUE CHECK (phone_number_id ~ '^[0-9]{5,30}$'),
    waba_id          text NOT NULL CHECK (waba_id ~ '^[0-9]{5,30}$'),
    display_number   text NOT NULL DEFAULT '' CHECK (length(display_number) <= 30),
    verified_name    text NOT NULL DEFAULT '' CHECK (length(verified_name) <= 200),
    employee_id      uuid,
    ai_on            boolean NOT NULL DEFAULT false,
    token            bytea NOT NULL,
    pin              bytea,
    coexistence      boolean NOT NULL DEFAULT false,
    status           text NOT NULL DEFAULT 'connected' CHECK (status IN ('connected', 'disconnected')),
    status_note      text NOT NULL DEFAULT '' CHECK (length(status_note) <= 300),
    connected_via    text NOT NULL CHECK (connected_via IN ('signup', 'admin')),
    connected_by     uuid REFERENCES users ON DELETE SET NULL,
    synced_at        timestamptz,
    created_at       timestamptz NOT NULL DEFAULT now(),
    updated_at       timestamptz NOT NULL DEFAULT now(),
    UNIQUE (workspace_id, id),
    FOREIGN KEY (workspace_id, employee_id) REFERENCES employees (workspace_id, id) ON DELETE SET NULL (employee_id)
);
CREATE INDEX whatsapp_numbers_waba ON whatsapp_numbers (waba_id);
CREATE TRIGGER whatsapp_numbers_touch BEFORE UPDATE ON whatsapp_numbers
    FOR EACH ROW EXECUTE FUNCTION touch_updated_at();

CREATE TABLE whatsapp_chats (
    id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    workspace_id     uuid NOT NULL,
    number_id        uuid NOT NULL,
    user_id          text NOT NULL CHECK (length(user_id) BETWEEN 1 AND 100),
    phone            text NOT NULL DEFAULT '' CHECK (phone = '' OR phone ~ '^\+[1-9][0-9]{6,14}$'),
    name             text NOT NULL DEFAULT '' CHECK (length(name) <= 100),
    username         text NOT NULL DEFAULT '' CHECK (length(username) <= 100),
    last_in_at       timestamptz,
    last_at          timestamptz NOT NULL DEFAULT now(),
    last_text        text NOT NULL DEFAULT '' CHECK (length(last_text) <= 200),
    unread           integer NOT NULL DEFAULT 0 CHECK (unread >= 0),
    ai_paused_until  timestamptz,
    paused_why       text NOT NULL DEFAULT '' CHECK (paused_why IN ('', 'team', 'business_app', 'handoff', 'limit')),
    opted_out_at     timestamptz,
    reply_due_at     timestamptz,
    lead_due_at      timestamptz,
    claimed_at       timestamptz,
    summary          text NOT NULL DEFAULT '' CHECK (length(summary) <= 300),
    created_at       timestamptz NOT NULL DEFAULT now(),
    UNIQUE (number_id, user_id),
    UNIQUE (workspace_id, id),
    FOREIGN KEY (workspace_id, number_id) REFERENCES whatsapp_numbers (workspace_id, id) ON DELETE CASCADE
);
CREATE INDEX whatsapp_chats_list ON whatsapp_chats (workspace_id, last_at DESC);
CREATE INDEX whatsapp_chats_reply_due ON whatsapp_chats (reply_due_at) WHERE reply_due_at IS NOT NULL;
CREATE INDEX whatsapp_chats_lead_due ON whatsapp_chats (lead_due_at) WHERE lead_due_at IS NOT NULL;

CREATE TABLE whatsapp_messages (
    id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    workspace_id uuid NOT NULL,
    chat_id      uuid NOT NULL,
    wamid        text UNIQUE CHECK (length(wamid) <= 200),
    direction    text NOT NULL CHECK (direction IN ('in', 'out')),
    author       text NOT NULL CHECK (author IN ('customer', 'ai', 'team', 'business_app')),
    kind         text NOT NULL DEFAULT 'text' CHECK (kind ~ '^[a-z_]{1,30}$'),
    body         text NOT NULL DEFAULT '' CHECK (length(body) <= 4096),
    media_id     text NOT NULL DEFAULT '' CHECK (length(media_id) <= 100),
    mime         text NOT NULL DEFAULT '' CHECK (length(mime) <= 100),
    transcript   text CHECK (length(transcript) <= 4096),
    history      boolean NOT NULL DEFAULT false,
    status       text NOT NULL CHECK (status IN ('received', 'sending', 'sent', 'delivered', 'read', 'failed')),
    error        text NOT NULL DEFAULT '' CHECK (length(error) <= 300),
    category     text NOT NULL DEFAULT '' CHECK (length(category) <= 40),
    billable     boolean,
    sent_by      uuid REFERENCES users ON DELETE SET NULL,
    at           timestamptz NOT NULL DEFAULT now(),
    created_at   timestamptz NOT NULL DEFAULT now(),
    CHECK ((direction = 'in') = (author = 'customer')),
    FOREIGN KEY (workspace_id, chat_id) REFERENCES whatsapp_chats (workspace_id, id) ON DELETE CASCADE
);
CREATE INDEX whatsapp_messages_chat ON whatsapp_messages (chat_id, at, created_at);

ALTER TABLE leads ADD COLUMN wa_chat_id uuid,
    ADD CONSTRAINT leads_wa_chat FOREIGN KEY (workspace_id, wa_chat_id)
        REFERENCES whatsapp_chats (workspace_id, id) ON DELETE SET NULL (wa_chat_id);
CREATE UNIQUE INDEX leads_one_per_chat ON leads (wa_chat_id) WHERE wa_chat_id IS NOT NULL;
GRANT INSERT ON leads TO callvilo_dashboard;  -- a chat's lead (dashboard/whatsapp_brain.py)

ALTER TABLE whatsapp_numbers ENABLE ROW LEVEL SECURITY;
ALTER TABLE whatsapp_numbers FORCE ROW LEVEL SECURITY;
CREATE POLICY workspace_isolation ON whatsapp_numbers USING (workspace_id = app_workspace())
    WITH CHECK (workspace_id = app_workspace());
CREATE POLICY owner_reads ON whatsapp_numbers FOR ALL TO callvilo_owner USING (true) WITH CHECK (true);
GRANT SELECT, INSERT, UPDATE, DELETE ON whatsapp_numbers TO callvilo_dashboard;

ALTER TABLE whatsapp_chats ENABLE ROW LEVEL SECURITY;
ALTER TABLE whatsapp_chats FORCE ROW LEVEL SECURITY;
CREATE POLICY workspace_isolation ON whatsapp_chats USING (workspace_id = app_workspace())
    WITH CHECK (workspace_id = app_workspace());
CREATE POLICY owner_reads ON whatsapp_chats FOR ALL TO callvilo_owner USING (true) WITH CHECK (true);
GRANT SELECT, INSERT, UPDATE, DELETE ON whatsapp_chats TO callvilo_dashboard;

ALTER TABLE whatsapp_messages ENABLE ROW LEVEL SECURITY;
ALTER TABLE whatsapp_messages FORCE ROW LEVEL SECURITY;
CREATE POLICY workspace_isolation ON whatsapp_messages USING (workspace_id = app_workspace())
    WITH CHECK (workspace_id = app_workspace());
CREATE POLICY owner_reads ON whatsapp_messages FOR ALL TO callvilo_owner USING (true) WITH CHECK (true);
GRANT SELECT, INSERT, UPDATE, DELETE ON whatsapp_messages TO callvilo_dashboard;

CREATE FUNCTION whatsapp_route(p_phone_number_id text, p_waba_id text)
RETURNS TABLE (id uuid, workspace_id uuid, phone_number_id text, status text)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp
AS $$
    SELECT n.id, n.workspace_id, n.phone_number_id, n.status FROM whatsapp_numbers n
    WHERE (p_phone_number_id IS NOT NULL AND n.phone_number_id = p_phone_number_id)
       OR (p_phone_number_id IS NULL AND p_waba_id IS NOT NULL AND n.waba_id = p_waba_id)
$$;
REVOKE ALL ON FUNCTION whatsapp_route(text, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION whatsapp_route(text, text) TO callvilo_dashboard;

CREATE FUNCTION whatsapp_claim(p_now timestamptz, p_kind text, p_limit integer)
RETURNS TABLE (chat_id uuid, workspace_id uuid, due_at timestamptz)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp
AS $$
BEGIN
    IF p_kind NOT IN ('reply', 'lead') OR p_limit IS NULL OR p_limit < 1 THEN
        RAISE EXCEPTION 'whatsapp_claim needs reply or lead, and at least one';
    END IF;
    RETURN QUERY
    WITH due AS (
        SELECT c.id FROM whatsapp_chats c
        JOIN workspaces w ON w.id = c.workspace_id AND w.status = 'active'
        WHERE CASE p_kind WHEN 'reply' THEN c.reply_due_at <= p_now ELSE c.lead_due_at <= p_now END
          AND (c.claimed_at IS NULL OR c.claimed_at < p_now - interval '2 minutes')
        ORDER BY CASE p_kind WHEN 'reply' THEN c.reply_due_at ELSE c.lead_due_at END
        LIMIT p_limit
        FOR UPDATE OF c SKIP LOCKED)
    UPDATE whatsapp_chats c SET claimed_at = p_now FROM due WHERE c.id = due.id
    RETURNING c.id, c.workspace_id, CASE p_kind WHEN 'reply' THEN c.reply_due_at ELSE c.lead_due_at END;
END $$;
REVOKE ALL ON FUNCTION whatsapp_claim(timestamptz, text, integer) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION whatsapp_claim(timestamptz, text, integer) TO callvilo_dashboard;
