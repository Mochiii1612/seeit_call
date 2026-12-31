-- Call deletion, Phase 2 (backend): one authoritative way to delete ONE call (inbound or outbound) and everything that belongs to that call
-- alone: delete_call(). It adds no screen. Nothing runs until a later phase calls it; the function, the tombstone and the cleanup outbox
-- are inert while no one calls them, except the two guards below (a tombstone check on calls, and the provenance note on leads).
--
-- What it does, in ONE transaction (so a failure anywhere leaves nothing half-deleted):
--   deletes   the call, its transcript (turns), its usage rows and tool-use rows (the existing ON DELETE CASCADE), the questions it could not
--             answer, its Pipeline timeline entry and Pipeline call outcome (summary, intent, notes: they are only that call's)
--   redacts   what the outbound queue row (the work item) kept of the call: result text, hangup cause, provider call id, answered time, and
--             the consent conversation text. The queue row itself, its lead, its campaign contact and the booking it holds stay.
--   keeps     the lead (its number, owner, done state), any independently maintained details and booking, the person and tasks in the Pipeline
--             (shared state, never reversed), the money (credit_ledger, call_finance: the link to the call is cut, nothing else changes), and
--             the do-not-call list and the opt-out / consent evidence (compliance records are never removed because a call is)
--   anonymises the task_runs rows of the dialler's attempts at that call (the identifier goes; the status, timing and category stay)
--   writes    a TOMBSTONE (provider, provider call id) so the phone agent can never write the same call again, and a CLEANUP row (the outbox)
--             for what a database transaction cannot reach: the recording's files and the agent's own copy of the call. Those are done by the
--             processes that own them, with retries, and the deletion is reported as fully done only when every step has said so.
--
-- The lead. A lead's details have no per-field source today, so this migration starts recording one without changing any behaviour: a
-- trigger notes which keys, and whether the outcome or call-back time, were changed by a person in the dashboard (team_fields,
-- outcome_by_team, callback_by_team). Whatever a call put there and no one has since changed is call-derived and goes with the call; what a
-- person (or a WhatsApp chat) set is independent and stays. A lead made before this migration whose details were edited by a person is not
-- recognised as edited (nothing recorded it): its details are treated as the call's.
--
-- Security. delete_call() and its helpers are SECURITY DEFINER (they run as callvilo_owner, which has the row-level-security policies the
-- tables need), with a pinned search_path and every object schema-named. They may be run by the dashboard role only (the agent role runs the
-- cleanup helper for its own step and nothing else). delete_call() works on the session's workspace alone (app_workspace(), set by the
-- dashboard from the signed-in session, never by the caller) and refuses anyone who is not an owner or manager of it in memberships: a call of
-- another workspace is simply "not found". The new tables are closed: forced row-level security, a policy for the owner role alone, no
-- grant to anyone.
--
-- Additive only. Hand-run rollback: docs/CALL_DELETION_ROLLBACK.sql.

-- ------------------------------------------------------------------ where a lead's details came from

ALTER TABLE leads
    ADD COLUMN team_fields       text[]  NOT NULL DEFAULT '{}',   -- detail keys changed by a person (or a WhatsApp chat) after the call
    ADD COLUMN outcome_by_team   boolean NOT NULL DEFAULT false,  -- the outcome was set by a person
    ADD COLUMN callback_by_team  boolean NOT NULL DEFAULT false;  -- the call-back time was set by a person

CREATE FUNCTION leads_note_provenance() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    changed text[];
BEGIN
    -- Only the dashboard's own role writes a lead after the call; the phone agent only inserts, and the deletion function (the owner) is
    -- not "a person". current_user is the role running this statement, not whoever called it.
    IF current_user <> 'callvilo_dashboard' THEN
        RETURN NEW;
    END IF;
    IF NEW.fields IS DISTINCT FROM OLD.fields THEN
        SELECT coalesce(array_agg(k.key), '{}') INTO changed FROM (
            SELECT key FROM jsonb_object_keys(CASE WHEN jsonb_typeof(NEW.fields) = 'object' THEN NEW.fields ELSE '{}'::jsonb END) AS key
            UNION
            SELECT key FROM jsonb_object_keys(CASE WHEN jsonb_typeof(OLD.fields) = 'object' THEN OLD.fields ELSE '{}'::jsonb END) AS key
        ) k WHERE (NEW.fields -> k.key) IS DISTINCT FROM (OLD.fields -> k.key);
        NEW.team_fields := ARRAY(SELECT DISTINCT x FROM unnest(NEW.team_fields || changed) AS x);
    END IF;
    IF NEW.outcome IS DISTINCT FROM OLD.outcome THEN
        NEW.outcome_by_team := true;
    END IF;
    IF NEW.callback_at IS DISTINCT FROM OLD.callback_at THEN
        NEW.callback_by_team := true;
    END IF;
    RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION leads_note_provenance() FROM PUBLIC;
CREATE TRIGGER leads_provenance BEFORE UPDATE ON leads FOR EACH ROW EXECUTE FUNCTION leads_note_provenance();

-- ------------------------------------------------------------------ the tombstone

-- A deleted call's carrier identity, so that a late write of the same call (the agent writes a call a moment after it ends, and retries) is
-- refused. No number, no words: an identifier the carrier gave the call, and when it was deleted.
CREATE TABLE call_tombstones (
    provider          text NOT NULL CHECK (length(provider) BETWEEN 1 AND 40),
    provider_call_id  text NOT NULL CHECK (length(provider_call_id) BETWEEN 1 AND 200),
    workspace_id      uuid NOT NULL REFERENCES workspaces ON DELETE CASCADE,
    deleted_at        timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (provider, provider_call_id)
);
ALTER TABLE call_tombstones ENABLE ROW LEVEL SECURITY;
ALTER TABLE call_tombstones FORCE ROW LEVEL SECURITY;
CREATE POLICY call_tombstones_owner ON call_tombstones FOR ALL TO callvilo_owner USING (true) WITH CHECK (true);

-- The phone agent writes a call with INSERT ... ON CONFLICT (provider, provider_call_id) DO NOTHING RETURNING id and, if it gets no row,
-- writes nothing else ("already written"). A tombstoned call is skipped the same way: no row, so no turns, no lead, no charge.
CREATE FUNCTION calls_refuse_tombstoned() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
BEGIN
    IF EXISTS (SELECT 1 FROM public.call_tombstones t WHERE t.provider = NEW.provider AND t.provider_call_id = NEW.provider_call_id) THEN
        RETURN NULL;
    END IF;
    RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION calls_refuse_tombstoned() FROM PUBLIC;
CREATE TRIGGER calls_no_resurrection BEFORE INSERT ON calls FOR EACH ROW EXECUTE FUNCTION calls_refuse_tombstoned();

-- ------------------------------------------------------------------ the cleanup outbox

-- What a database transaction cannot undo: the recording's files (on the agent's machine, in Supabase Storage, in the dashboard's cache) and
-- the agent's own copy of the call (data/calls.db). One row per deleted call, written in the same transaction as the deletion; each step is
-- done by the process that owns it, which claims it, does it and reports. Honest states, from the steps:
--   db_deleted  the database part is done, nothing else has been started
--   cleaning    a step is under way, is done while another is not, or is waiting to be tried again
--   done        every step is done (or was not needed): only now is the call fully deleted
--   failed      a step gave up after its tries: `call_deletion_retry` puts it back
-- The identifiers it needs are cleared when it is done. A Google Calendar event made from the call's lead is a step (calendar) that is
-- recorded here as pending and has no worker yet: until one exists the deletion is not reported as complete.
CREATE TABLE call_cleanups (
    id                  uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    workspace_id        uuid NOT NULL REFERENCES workspaces ON DELETE CASCADE,
    call_ref            uuid NOT NULL,                          -- the deleted call's id (no foreign key: the call is gone)
    requested_by        uuid REFERENCES users ON DELETE SET NULL,
    requested_at        timestamptz NOT NULL DEFAULT now(),
    direction           text NOT NULL CHECK (direction IN ('inbound', 'outbound')),
    provider            text NOT NULL,
    provider_call_id    text,                                   -- cleared when done
    recording_stem      text,                                   -- cleared when done; '' when the call had no recording
    storage_state       text NOT NULL CHECK (storage_state IN ('pending', 'working', 'done', 'failed', 'not_required')),
    agent_state         text NOT NULL CHECK (agent_state IN ('pending', 'working', 'done', 'failed', 'not_required')),
    calendar_state      text NOT NULL DEFAULT 'not_required' CHECK (calendar_state IN ('pending', 'working', 'done', 'failed', 'not_required')),
    calendar_lead_id    uuid,
    calendar_event_id   text,
    storage_attempts    integer NOT NULL DEFAULT 0 CHECK (storage_attempts >= 0),
    agent_attempts      integer NOT NULL DEFAULT 0 CHECK (agent_attempts >= 0),
    storage_next_at     timestamptz NOT NULL DEFAULT now(),
    agent_next_at       timestamptz NOT NULL DEFAULT now(),
    storage_lease_until timestamptz,
    agent_lease_until   timestamptz,
    last_error          text NOT NULL DEFAULT '' CHECK (last_error ~ '^([A-Za-z][A-Za-z0-9_]{0,39})?$'),   -- a class name, never a message
    state               text NOT NULL CHECK (state IN ('db_deleted', 'cleaning', 'done', 'failed')),
    done_at             timestamptz,
    updated_at          timestamptz NOT NULL DEFAULT now(),
    UNIQUE (workspace_id, call_ref)
);
CREATE INDEX call_cleanups_open ON call_cleanups (requested_at) WHERE state <> 'done';
ALTER TABLE call_cleanups ENABLE ROW LEVEL SECURITY;
ALTER TABLE call_cleanups FORCE ROW LEVEL SECURITY;
CREATE POLICY call_cleanups_owner ON call_cleanups FOR ALL TO callvilo_owner USING (true) WITH CHECK (true);

-- The state is a pure function of the steps.
CREATE FUNCTION call_cleanup_rollup(p_storage text, p_agent text, p_calendar text, p_tries integer)
RETURNS text
LANGUAGE sql IMMUTABLE SET search_path = pg_catalog, pg_temp AS $$
    SELECT CASE
        WHEN 'failed' IN (p_storage, p_agent, p_calendar) THEN 'failed'
        WHEN p_storage IN ('done', 'not_required') AND p_agent IN ('done', 'not_required') AND p_calendar IN ('done', 'not_required') THEN 'done'
        WHEN 'working' IN (p_storage, p_agent, p_calendar) OR 'done' IN (p_storage, p_agent, p_calendar) OR p_tries > 0 THEN 'cleaning'
        ELSE 'db_deleted'
    END
$$;
REVOKE ALL ON FUNCTION call_cleanup_rollup(text, text, text, integer) FROM PUBLIC;

-- ------------------------------------------------------------------ the dashboard's task_runs rows of that call

-- The dialler's attempts at a call are anonymised (the row, its status, category, timing and duration stay as generic history; the
-- identifier and the key that holds it go). The owner may do that and nothing else to a row: this guard refuses any other change.
CREATE POLICY task_runs_owner_anonymise ON task_runs FOR UPDATE TO callvilo_owner USING (true) WITH CHECK (true);
CREATE FUNCTION task_runs_limit_update() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
BEGIN
    IF NEW.id <> OLD.id
       OR ROW(NEW.workspace_id, NEW.capability_id, NEW.subject_kind, NEW.attempt_no, NEW.scheduled_for, NEW.started_at, NEW.finished_at,
              NEW.duration_ms, NEW.status, NEW.error_category, NEW.result_summary, NEW.error_detail, NEW.created_at)
          IS DISTINCT FROM
          ROW(OLD.workspace_id, OLD.capability_id, OLD.subject_kind, OLD.attempt_no, OLD.scheduled_for, OLD.started_at, OLD.finished_at,
              OLD.duration_ms, OLD.status, OLD.error_category, OLD.result_summary, OLD.error_detail, OLD.created_at)
       OR NEW.subject_id IS NOT NULL
       OR NEW.dedupe_key !~ '^deleted:[0-9a-f-]{36}$' THEN
        RAISE EXCEPTION 'task_runs rows may only be anonymised' USING ERRCODE = '42501';
    END IF;
    RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION task_runs_limit_update() FROM PUBLIC;
CREATE TRIGGER task_runs_anonymise_only BEFORE UPDATE ON task_runs FOR EACH ROW EXECUTE FUNCTION task_runs_limit_update();

-- The Pipeline's timeline entries of a deleted call are deleted by the same function.
CREATE POLICY owner_call_deletion ON pipeline_events FOR ALL TO callvilo_owner USING (true) WITH CHECK (true);

-- ------------------------------------------------------------------ the deletion

CREATE FUNCTION delete_call(p_call_id uuid)
RETURNS TABLE (deletion_id uuid, outcome text, state text, storage_state text, agent_state text, calendar_state text, recording_stem text)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    ws    uuid := public.app_workspace();
    usr   uuid := public.app_user();
    c     public.calls%ROWTYPE;
    l     public.leads%ROWTYPE;
    cl    public.call_cleanups%ROWTYPE;
    outs  uuid[];
    keep  jsonb;
    stem  text;
    cal   text := 'not_required';
    new_id uuid;
    left_over bigint;
BEGIN
    IF ws IS NULL OR usr IS NULL OR NOT EXISTS (
            SELECT 1 FROM public.memberships m WHERE m.workspace_id = ws AND m.user_id = usr AND m.role IN ('owner', 'manager')) THEN
        RAISE EXCEPTION 'only an owner or a manager may delete a call' USING ERRCODE = '42501';
    END IF;

    -- The call of THIS workspace, locked: a second request waits here and then finds it gone (idempotent, no half-states).
    SELECT * INTO c FROM public.calls x WHERE x.id = p_call_id AND x.workspace_id = ws FOR UPDATE;
    IF NOT FOUND THEN
        SELECT * INTO cl FROM public.call_cleanups k WHERE k.workspace_id = ws AND k.call_ref = p_call_id;
        IF FOUND THEN
            RETURN QUERY SELECT cl.id, 'already_deleted'::text, cl.state, cl.storage_state, cl.agent_state, cl.calendar_state, ''::text;
        ELSE
            RETURN QUERY SELECT NULL::uuid, 'not_found'::text, NULL::text, NULL::text, NULL::text, NULL::text, NULL::text;
        END IF;
        RETURN;
    END IF;

    stem := c.recording_path;
    outs := ARRAY(SELECT o.id FROM public.outbound_calls o WHERE o.workspace_id = ws AND o.result_call_id = c.id);

    -- The lead made from this call: keep it, keep what a person set, drop what only the call put there.
    SELECT * INTO l FROM public.leads x WHERE x.workspace_id = ws AND x.call_id = c.id FOR UPDATE;
    IF FOUND THEN
        IF l.wa_chat_id IS NOT NULL THEN
            NULL;                                        -- a WhatsApp chat's lead: its details are the chat's, not the call's
        ELSE
            SELECT coalesce(jsonb_object_agg(e.key, e.value), '{}'::jsonb) INTO keep
              FROM jsonb_each(CASE WHEN jsonb_typeof(l.fields) = 'object' THEN l.fields ELSE '{}'::jsonb END) e
             WHERE e.key = ANY(l.team_fields);
            UPDATE public.leads SET
                   fields = keep,
                   field_checks = coalesce((SELECT jsonb_object_agg(e.key, e.value) FROM jsonb_each(l.field_checks) e WHERE e.key = ANY(l.team_fields)), '{}'::jsonb),
                   outcome = CASE WHEN l.outcome_by_team THEN l.outcome ELSE '' END,
                   callback_at = CASE WHEN l.callback_by_team THEN l.callback_at ELSE NULL END,
                   call_id = NULL
             WHERE id = l.id;
        END IF;
        IF l.wa_chat_id IS NOT NULL THEN
            UPDATE public.leads SET call_id = NULL WHERE id = l.id;
        END IF;
        IF l.calendar_event_id <> '' THEN               -- an event in Google Calendar was made from this lead: its description holds the call's
            cal := 'pending';
        END IF;
    END IF;

    -- What belongs to this call alone.
    DELETE FROM public.unanswered_questions WHERE workspace_id = ws AND call_id = c.id;
    DELETE FROM public.pipeline_events WHERE workspace_id = ws AND call_id = c.id;
    DELETE FROM public.pipeline_call_outcomes WHERE workspace_id = ws AND (call_id = c.id OR outbound_id = ANY(outs));
    UPDATE public.outbound_calls SET result = '', hangup_cause = '', provider_call_id = '', answered_at = NULL, result_call_id = NULL
     WHERE workspace_id = ws AND result_call_id = c.id;
    UPDATE public.outbound_calls SET consent_said = '', consent_call_id = NULL WHERE workspace_id = ws AND consent_call_id = c.id;
    UPDATE public.task_runs SET subject_id = NULL, dedupe_key = 'deleted:' || public.task_runs.id::text
     WHERE workspace_id = ws AND subject_kind = 'outbound_call' AND subject_id = ANY(outs);
    -- (the do-not-call rows, the ledger and call_finance keep their rows; the foreign keys cut their link to the call)

    -- The tombstone and the outbox, then the call itself (its turns, usage and tool-use rows go with it: ON DELETE CASCADE).
    INSERT INTO public.call_tombstones (provider, provider_call_id, workspace_id) VALUES (c.provider, c.provider_call_id, ws)
        ON CONFLICT (provider, provider_call_id) DO NOTHING;
    INSERT INTO public.call_cleanups (workspace_id, call_ref, requested_by, direction, provider, provider_call_id, recording_stem,
                                      storage_state, agent_state, calendar_state, calendar_lead_id, calendar_event_id, state)
        VALUES (ws, c.id, usr, c.direction, c.provider, c.provider_call_id, stem,
                CASE WHEN stem = '' THEN 'not_required' ELSE 'pending' END, 'pending', cal,
                CASE WHEN cal = 'pending' THEN l.id END, CASE WHEN cal = 'pending' THEN l.calendar_event_id END, 'db_deleted')
        RETURNING public.call_cleanups.id INTO new_id;
    DELETE FROM public.calls WHERE id = c.id AND workspace_id = ws;

    -- Every dependency, checked before the transaction may commit: one left behind undoes everything.
    SELECT (SELECT count(*) FROM public.calls WHERE id = c.id)
         + (SELECT count(*) FROM public.transcript_turns WHERE call_id = c.id)
         + (SELECT count(*) FROM public.unanswered_questions WHERE call_id = c.id)
         + (SELECT count(*) FROM public.pipeline_events WHERE call_id = c.id)
         + (SELECT count(*) FROM public.pipeline_call_outcomes WHERE call_id = c.id)
         + (SELECT count(*) FROM public.leads WHERE call_id = c.id)
         + (SELECT count(*) FROM public.outbound_calls WHERE result_call_id = c.id OR consent_call_id = c.id)
         + (SELECT count(*) FROM public.usage_log WHERE call_id = c.id)
         + (SELECT count(*) FROM public.credit_ledger WHERE call_id = c.id)
         + (SELECT count(*) FROM public.call_finance WHERE call_id = c.id)
         + (SELECT count(*) FROM public.do_not_call WHERE call_id = c.id)
      INTO left_over;
    IF left_over <> 0 THEN
        RAISE EXCEPTION 'call deletion left % reference(s) behind', left_over USING ERRCODE = 'P0001';
    END IF;

    RETURN QUERY SELECT k.id, 'deleted'::text, k.state, k.storage_state, k.agent_state, k.calendar_state, coalesce(k.recording_stem, '')
                   FROM public.call_cleanups k WHERE k.id = new_id;
END $$;

-- What became of a deleted call's cleanup (owner or manager of the workspace; another workspace's call is not found).
CREATE FUNCTION call_deletion_status(p_call_id uuid)
RETURNS TABLE (deletion_id uuid, state text, storage_state text, agent_state text, calendar_state text, last_error text)
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    ws  uuid := public.app_workspace();
    usr uuid := public.app_user();
BEGIN
    IF ws IS NULL OR usr IS NULL OR NOT EXISTS (
            SELECT 1 FROM public.memberships m WHERE m.workspace_id = ws AND m.user_id = usr AND m.role IN ('owner', 'manager')) THEN
        RAISE EXCEPTION 'only an owner or a manager may see a call deletion' USING ERRCODE = '42501';
    END IF;
    RETURN QUERY SELECT k.id, k.state, k.storage_state, k.agent_state, k.calendar_state, k.last_error
                   FROM public.call_cleanups k WHERE k.workspace_id = ws AND k.call_ref = p_call_id;
END $$;

-- A step that gave up is put back, for the person who asked to look at it again.
CREATE FUNCTION call_deletion_retry(p_call_id uuid)
RETURNS text
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    ws  uuid := public.app_workspace();
    usr uuid := public.app_user();
    k   public.call_cleanups%ROWTYPE;
BEGIN
    IF ws IS NULL OR usr IS NULL OR NOT EXISTS (
            SELECT 1 FROM public.memberships m WHERE m.workspace_id = ws AND m.user_id = usr AND m.role IN ('owner', 'manager')) THEN
        RAISE EXCEPTION 'only an owner or a manager may retry a call deletion' USING ERRCODE = '42501';
    END IF;
    SELECT * INTO k FROM public.call_cleanups x WHERE x.workspace_id = ws AND x.call_ref = p_call_id FOR UPDATE;
    IF NOT FOUND THEN
        RETURN NULL;
    END IF;
    UPDATE public.call_cleanups SET
           storage_state = CASE WHEN storage_state = 'failed' THEN 'pending' ELSE storage_state END,
           agent_state = CASE WHEN agent_state = 'failed' THEN 'pending' ELSE agent_state END,
           calendar_state = CASE WHEN calendar_state = 'failed' THEN 'pending' ELSE calendar_state END,
           storage_attempts = CASE WHEN storage_state = 'failed' THEN 0 ELSE storage_attempts END,
           agent_attempts = CASE WHEN agent_state = 'failed' THEN 0 ELSE agent_attempts END,
           storage_next_at = now(), agent_next_at = now(), updated_at = now()
     WHERE id = k.id
     RETURNING public.call_cleanups.storage_state, public.call_cleanups.agent_state, public.call_cleanups.calendar_state INTO k.storage_state, k.agent_state, k.calendar_state;
    UPDATE public.call_cleanups SET state = public.call_cleanup_rollup(storage_state, agent_state, calendar_state, storage_attempts + agent_attempts)
     WHERE id = k.id RETURNING public.call_cleanups.state INTO k.state;
    RETURN k.state;
END $$;

-- ------------------------------------------------------------------ the workers' side

-- A worker claims the steps that are due: the dashboard its 'storage' step (the Supabase copy and its own cache), the phone agent its 'agent'
-- step (the local files, its own call history and, last, the Supabase copy again, so its uploader cannot put one back). The role decides
-- which: the caller cannot claim the other's. A claim is a lease of five minutes; a worker that dies leaves it to run out.
CREATE FUNCTION call_cleanup_claim(p_step text, p_limit integer DEFAULT 10)
RETURNS TABLE (id uuid, provider text, provider_call_id text, recording_stem text, attempts integer)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
BEGIN
    IF (p_step = 'storage' AND session_user = 'callvilo_dashboard') OR (p_step = 'agent' AND session_user = 'callvilo_agent') THEN
        NULL;
    ELSE
        RAISE EXCEPTION 'this role may not claim that step' USING ERRCODE = '42501';
    END IF;
    IF p_limit IS NULL OR p_limit < 1 OR p_limit > 100 THEN
        p_limit := 10;
    END IF;
    IF p_step = 'storage' THEN
        RETURN QUERY WITH due AS (
            SELECT k.id FROM public.call_cleanups k
             WHERE (k.storage_state = 'pending' OR (k.storage_state = 'working' AND k.storage_lease_until < now())) AND k.storage_next_at <= now()
             ORDER BY k.requested_at LIMIT p_limit FOR UPDATE SKIP LOCKED),
        upd AS (
            UPDATE public.call_cleanups k SET storage_state = 'working', storage_lease_until = now() + interval '5 minutes',
                   state = 'cleaning', updated_at = now()
             FROM due WHERE k.id = due.id
            RETURNING k.id, k.provider, k.provider_call_id, k.recording_stem, k.storage_attempts)
        SELECT upd.id, upd.provider, upd.provider_call_id, upd.recording_stem, upd.storage_attempts FROM upd;
    ELSE
        RETURN QUERY WITH due AS (
            SELECT k.id FROM public.call_cleanups k
             WHERE (k.agent_state = 'pending' OR (k.agent_state = 'working' AND k.agent_lease_until < now())) AND k.agent_next_at <= now()
             ORDER BY k.requested_at LIMIT p_limit FOR UPDATE SKIP LOCKED),
        upd AS (
            UPDATE public.call_cleanups k SET agent_state = 'working', agent_lease_until = now() + interval '5 minutes',
                   state = 'cleaning', updated_at = now()
             FROM due WHERE k.id = due.id
            RETURNING k.id, k.provider, k.provider_call_id, k.recording_stem, k.agent_attempts)
        SELECT upd.id, upd.provider, upd.provider_call_id, upd.recording_stem, upd.agent_attempts FROM upd;
    END IF;
END $$;

-- A worker says how its step went. A failure is tried again after 30 s, 60 s, 2 min ... and after six tries the step is 'failed' (and the
-- state says so) until someone asks for a retry. Only a class name is kept of an error, never its text.
CREATE FUNCTION call_cleanup_report(p_id uuid, p_step text, p_ok boolean, p_error text DEFAULT '')
RETURNS text
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    k    public.call_cleanups%ROWTYPE;
    tries integer;
    why  text := CASE WHEN p_error ~ '^[A-Za-z][A-Za-z0-9_]{0,39}$' THEN p_error ELSE 'Error' END;
BEGIN
    IF (p_step = 'storage' AND session_user = 'callvilo_dashboard') OR (p_step = 'agent' AND session_user = 'callvilo_agent') THEN
        NULL;
    ELSE
        RAISE EXCEPTION 'this role may not report that step' USING ERRCODE = '42501';
    END IF;
    SELECT * INTO k FROM public.call_cleanups x WHERE x.id = p_id FOR UPDATE;
    IF NOT FOUND THEN
        RETURN NULL;
    END IF;
    IF p_step = 'storage' THEN
        IF k.storage_state <> 'working' THEN RETURN k.state; END IF;
        IF p_ok THEN
            k.storage_state := 'done';
        ELSE
            tries := k.storage_attempts + 1;
            k.storage_attempts := tries;
            k.storage_state := CASE WHEN tries >= 6 THEN 'failed' ELSE 'pending' END;
            k.storage_next_at := now() + make_interval(secs => 30 * power(2, tries - 1)::double precision);
        END IF;
    ELSE
        IF k.agent_state <> 'working' THEN RETURN k.state; END IF;
        IF p_ok THEN
            k.agent_state := 'done';
        ELSE
            tries := k.agent_attempts + 1;
            k.agent_attempts := tries;
            k.agent_state := CASE WHEN tries >= 6 THEN 'failed' ELSE 'pending' END;
            k.agent_next_at := now() + make_interval(secs => 30 * power(2, tries - 1)::double precision);
        END IF;
    END IF;
    k.state := public.call_cleanup_rollup(k.storage_state, k.agent_state, k.calendar_state, k.storage_attempts + k.agent_attempts);
    UPDATE public.call_cleanups SET
           storage_state = k.storage_state, agent_state = k.agent_state, storage_attempts = k.storage_attempts, agent_attempts = k.agent_attempts,
           storage_next_at = k.storage_next_at, agent_next_at = k.agent_next_at, state = k.state,
           last_error = CASE WHEN p_ok THEN last_error ELSE why END,
           done_at = CASE WHEN k.state = 'done' THEN now() END,
           provider_call_id = CASE WHEN k.state = 'done' THEN NULL ELSE provider_call_id END,
           recording_stem = CASE WHEN k.state = 'done' THEN NULL ELSE recording_stem END,
           updated_at = now()
     WHERE id = k.id;
    RETURN k.state;
END $$;

REVOKE ALL ON FUNCTION delete_call(uuid), call_deletion_status(uuid), call_deletion_retry(uuid),
                       call_cleanup_claim(text, integer), call_cleanup_report(uuid, text, boolean, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION delete_call(uuid), call_deletion_status(uuid), call_deletion_retry(uuid) TO callvilo_dashboard;
GRANT EXECUTE ON FUNCTION call_cleanup_claim(text, integer), call_cleanup_report(uuid, text, boolean, text) TO callvilo_dashboard, callvilo_agent;
