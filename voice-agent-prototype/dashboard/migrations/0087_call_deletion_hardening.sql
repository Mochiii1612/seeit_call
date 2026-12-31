-- Call deletion, hardening (on top of 0086; nothing of 0086 has been applied anywhere but throwaway test databases, but this is a new migration
-- all the same: a migration that has been applied is never edited).
--
-- 1. A LEAD'S DETAILS ARE PROTECTED UNLESS THE CALL IS KNOWN TO HAVE MADE THEM. 0086 treated every detail nobody had changed since 0086 as the
--    call's. A lead made before 0086 may have been edited by a person (nothing recorded it), so that was unsafe. Now a lead is "call-derived"
--    only if the phone agent inserted it AFTER this migration (a trigger notes it, the same way 0086 notes what a person changed): the agent
--    is the only thing that writes a lead from a call. Every other lead (older than this migration, made by hand, from a WhatsApp chat, or by
--    anything but the agent) is PROTECTED: on deletion it is only unlinked from the call and nothing else of it is touched. A call-derived
--    lead still keeps what a person has since changed (team_fields, outcome_by_team, callback_by_team).
--
-- 2. THE CLEANUP STEPS FOR WHAT SITS OUTSIDE OUR DATABASE, now all done by workers: `calendar` (the Google Calendar event made from the lead:
--    deleted if the booking was the call's alone, else its title and description rewritten without the call's information) and `sheet` (the
--    Pipeline's Google Sheet, rewritten from the database and read back to check). Each has its own tries, lease and backoff like `storage`
--    and `agent`. The deletion is 'done' only when every step that applies is done.
--
-- 3. The claim / report / retry helpers are rewritten around one list of steps; the status and the deletion report the new step.

-- ------------------------------------------------------------------ 1. which leads the call made

ALTER TABLE leads ADD COLUMN call_derived boolean NOT NULL DEFAULT false;   -- false for every lead that exists now: unknown, so protected

CREATE FUNCTION leads_note_call_derived() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
BEGIN
    -- Only the phone agent writes a lead from a call (voice_agent/call_records.py), as its own role. Anything else is not "made by the call".
    IF current_user = 'callvilo_agent' THEN
        NEW.call_derived := true;
    ELSE
        NEW.call_derived := false;
    END IF;
    RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION leads_note_call_derived() FROM PUBLIC;
CREATE TRIGGER leads_call_derived BEFORE INSERT ON leads FOR EACH ROW EXECUTE FUNCTION leads_note_call_derived();

-- ------------------------------------------------------------------ 2. more steps in the outbox

ALTER TABLE call_cleanups
    ADD COLUMN sheet_state          text NOT NULL DEFAULT 'not_required' CHECK (sheet_state IN ('pending', 'working', 'done', 'failed', 'not_required')),
    ADD COLUMN calendar_action      text NOT NULL DEFAULT 'none' CHECK (calendar_action IN ('none', 'redact', 'delete')),
    ADD COLUMN calendar_attempts    integer NOT NULL DEFAULT 0 CHECK (calendar_attempts >= 0),
    ADD COLUMN sheet_attempts       integer NOT NULL DEFAULT 0 CHECK (sheet_attempts >= 0),
    ADD COLUMN calendar_next_at     timestamptz NOT NULL DEFAULT now(),
    ADD COLUMN sheet_next_at        timestamptz NOT NULL DEFAULT now(),
    ADD COLUMN calendar_lease_until timestamptz,
    ADD COLUMN sheet_lease_until    timestamptz;

DROP FUNCTION call_cleanup_rollup(text, text, text, integer);
CREATE FUNCTION call_cleanup_rollup(p_storage text, p_agent text, p_calendar text, p_sheet text, p_tries integer)
RETURNS text
LANGUAGE sql IMMUTABLE SET search_path = pg_catalog, pg_temp AS $$
    SELECT CASE
        WHEN 'failed' IN (p_storage, p_agent, p_calendar, p_sheet) THEN 'failed'
        WHEN p_storage IN ('done', 'not_required') AND p_agent IN ('done', 'not_required') AND p_calendar IN ('done', 'not_required')
             AND p_sheet IN ('done', 'not_required') THEN 'done'
        WHEN 'working' IN (p_storage, p_agent, p_calendar, p_sheet) OR 'done' IN (p_storage, p_agent, p_calendar, p_sheet) OR p_tries > 0 THEN 'cleaning'
        ELSE 'db_deleted'
    END
$$;
REVOKE ALL ON FUNCTION call_cleanup_rollup(text, text, text, text, integer) FROM PUBLIC;

-- ------------------------------------------------------------------ the deletion, again, with the protected leads and the two steps

DROP FUNCTION delete_call(uuid);
CREATE FUNCTION delete_call(p_call_id uuid)
RETURNS TABLE (deletion_id uuid, outcome text, state text, storage_state text, agent_state text, calendar_state text, sheet_state text, recording_stem text)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    ws     uuid := public.app_workspace();
    usr    uuid := public.app_user();
    c      public.calls%ROWTYPE;
    l      public.leads%ROWTYPE;
    cl     public.call_cleanups%ROWTYPE;
    outs   uuid[];
    keep   jsonb;
    stem   text;
    cal    text := 'not_required';
    cal_do text := 'none';
    sheet  text := 'not_required';
    seen   bigint;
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
            RETURN QUERY SELECT cl.id, 'already_deleted'::text, cl.state, cl.storage_state, cl.agent_state, cl.calendar_state, cl.sheet_state, ''::text;
        ELSE
            RETURN QUERY SELECT NULL::uuid, 'not_found'::text, NULL::text, NULL::text, NULL::text, NULL::text, NULL::text, NULL::text;
        END IF;
        RETURN;
    END IF;

    stem := c.recording_path;
    outs := ARRAY(SELECT o.id FROM public.outbound_calls o WHERE o.workspace_id = ws AND o.result_call_id = c.id);

    -- The lead made from this call stays. Only a lead KNOWN to be the call's (the phone agent made it, after 0086's successor) loses what the
    -- call alone put there; any other lead (older, by hand, from WhatsApp) is only unlinked, and nothing in it is touched.
    SELECT * INTO l FROM public.leads x WHERE x.workspace_id = ws AND x.call_id = c.id FOR UPDATE;
    IF FOUND THEN
        IF l.call_derived AND l.wa_chat_id IS NULL THEN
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
        ELSE
            UPDATE public.leads SET call_id = NULL WHERE id = l.id;
        END IF;
        IF l.calendar_state = 'added' AND l.calendar_event_id <> '' THEN
            cal := 'pending';
            -- The booking was the call's alone (the call-back time is gone from the lead): its event goes. Otherwise the booking stands
            -- and only the call's information is taken out of the event.
            cal_do := CASE WHEN l.call_derived AND l.wa_chat_id IS NULL AND NOT l.callback_by_team THEN 'delete' ELSE 'redact' END;
        END IF;
    END IF;

    -- What belongs to this call alone.
    DELETE FROM public.unanswered_questions WHERE workspace_id = ws AND call_id = c.id;
    SELECT count(*) INTO seen FROM public.pipeline_events WHERE workspace_id = ws AND call_id = c.id;
    DELETE FROM public.pipeline_events WHERE workspace_id = ws AND call_id = c.id;
    DELETE FROM public.pipeline_call_outcomes WHERE workspace_id = ws AND (call_id = c.id OR outbound_id = ANY(outs));
    IF seen > 0 AND EXISTS (SELECT 1 FROM public.pipeline_sheets s WHERE s.workspace_id = ws AND s.spreadsheet_id <> '') THEN
        sheet := 'pending';          -- the Pipeline's Google Sheet listed that call under "All calls"
    END IF;
    UPDATE public.outbound_calls SET result = '', hangup_cause = '', provider_call_id = '', answered_at = NULL, result_call_id = NULL
     WHERE workspace_id = ws AND result_call_id = c.id;
    UPDATE public.outbound_calls SET consent_said = '', consent_call_id = NULL WHERE workspace_id = ws AND consent_call_id = c.id;
    UPDATE public.task_runs SET subject_id = NULL, dedupe_key = 'deleted:' || public.task_runs.id::text
     WHERE workspace_id = ws AND subject_kind = 'outbound_call' AND subject_id = ANY(outs);

    INSERT INTO public.call_tombstones (provider, provider_call_id, workspace_id) VALUES (c.provider, c.provider_call_id, ws)
        ON CONFLICT (provider, provider_call_id) DO NOTHING;
    INSERT INTO public.call_cleanups (workspace_id, call_ref, requested_by, direction, provider, provider_call_id, recording_stem,
                                      storage_state, agent_state, calendar_state, calendar_action, calendar_lead_id, calendar_event_id, sheet_state, state)
        VALUES (ws, c.id, usr, c.direction, c.provider, c.provider_call_id, stem,
                CASE WHEN stem = '' THEN 'not_required' ELSE 'pending' END, 'pending', cal, cal_do,
                CASE WHEN cal = 'pending' THEN l.id END, CASE WHEN cal = 'pending' THEN l.calendar_event_id END, sheet, 'db_deleted')
        RETURNING public.call_cleanups.id INTO new_id;
    DELETE FROM public.calls WHERE id = c.id AND workspace_id = ws;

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

    RETURN QUERY SELECT k.id, 'deleted'::text, k.state, k.storage_state, k.agent_state, k.calendar_state, k.sheet_state, coalesce(k.recording_stem, '')
                   FROM public.call_cleanups k WHERE k.id = new_id;
END $$;

DROP FUNCTION call_deletion_status(uuid);
CREATE FUNCTION call_deletion_status(p_call_id uuid)
RETURNS TABLE (deletion_id uuid, state text, storage_state text, agent_state text, calendar_state text, sheet_state text, last_error text)
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    ws  uuid := public.app_workspace();
    usr uuid := public.app_user();
BEGIN
    IF ws IS NULL OR usr IS NULL OR NOT EXISTS (
            SELECT 1 FROM public.memberships m WHERE m.workspace_id = ws AND m.user_id = usr AND m.role IN ('owner', 'manager')) THEN
        RAISE EXCEPTION 'only an owner or a manager may see a call deletion' USING ERRCODE = '42501';
    END IF;
    RETURN QUERY SELECT k.id, k.state, k.storage_state, k.agent_state, k.calendar_state, k.sheet_state, k.last_error
                   FROM public.call_cleanups k WHERE k.workspace_id = ws AND k.call_ref = p_call_id;
END $$;

-- ------------------------------------------------------------------ the workers' side, around one list of steps

-- Steps and who may do them (by the role the connection logged in as: inside a SECURITY DEFINER function current_user is the owner):
--   the dashboard: storage, calendar, sheet     the phone agent: agent
DROP FUNCTION call_cleanup_claim(text, integer);
CREATE FUNCTION call_cleanup_claim(p_step text, p_limit integer DEFAULT 10)
RETURNS TABLE (id uuid, workspace_id uuid, provider text, provider_call_id text, recording_stem text, attempts integer,
               calendar_lead_id uuid, calendar_event_id text, calendar_action text)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
BEGIN
    IF NOT ((p_step IN ('storage', 'calendar', 'sheet') AND session_user = 'callvilo_dashboard') OR (p_step = 'agent' AND session_user = 'callvilo_agent')) THEN
        RAISE EXCEPTION 'this role may not claim that step' USING ERRCODE = '42501';
    END IF;
    IF p_limit IS NULL OR p_limit < 1 OR p_limit > 100 THEN
        p_limit := 10;
    END IF;
    -- p_step is one of five fixed words (checked above), so the column names built from it are fixed too.
    RETURN QUERY EXECUTE format($q$
        WITH due AS (
            SELECT k.id FROM public.call_cleanups k
             WHERE (k.%1$I = 'pending' OR (k.%1$I = 'working' AND k.%2$I < now())) AND k.%3$I <= now()
             ORDER BY k.requested_at LIMIT $1 FOR UPDATE SKIP LOCKED),
        upd AS (
            UPDATE public.call_cleanups k SET %1$I = 'working', %2$I = now() + interval '5 minutes', state = 'cleaning', updated_at = now()
              FROM due WHERE k.id = due.id
            RETURNING k.id, k.workspace_id, k.provider, k.provider_call_id, k.recording_stem, k.%4$I AS attempts,
                      k.calendar_lead_id, k.calendar_event_id, k.calendar_action)
        SELECT upd.id, upd.workspace_id, upd.provider, upd.provider_call_id, upd.recording_stem, upd.attempts,
               upd.calendar_lead_id, upd.calendar_event_id, upd.calendar_action FROM upd$q$,
        p_step || '_state', p_step || '_lease_until', p_step || '_next_at', p_step || '_attempts') USING p_limit;
END $$;

-- A failure is tried again after 30 s, 60 s, 2 min ...; after six tries the step is 'failed' (and the state says so) until a retry is asked
-- for. Only a class name is kept of an error, never its text. A step reported twice, or when it is not 'working', changes nothing.
DROP FUNCTION call_cleanup_report(uuid, text, boolean, text);
CREATE FUNCTION call_cleanup_report(p_id uuid, p_step text, p_ok boolean, p_error text DEFAULT '')
RETURNS text
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    k     public.call_cleanups%ROWTYPE;
    cur   text;
    tries integer;
    nxt   text;
    nxt_tries integer;
    why   text := CASE WHEN p_error ~ '^[A-Za-z][A-Za-z0-9_]{0,39}$' THEN p_error ELSE 'Error' END;
    roll  text;
BEGIN
    IF NOT ((p_step IN ('storage', 'calendar', 'sheet') AND session_user = 'callvilo_dashboard') OR (p_step = 'agent' AND session_user = 'callvilo_agent')) THEN
        RAISE EXCEPTION 'this role may not report that step' USING ERRCODE = '42501';
    END IF;
    SELECT * INTO k FROM public.call_cleanups x WHERE x.id = p_id FOR UPDATE;
    IF NOT FOUND THEN
        RETURN NULL;
    END IF;
    cur := to_jsonb(k) ->> (p_step || '_state');
    tries := (to_jsonb(k) ->> (p_step || '_attempts'))::integer;
    IF cur <> 'working' THEN
        RETURN k.state;
    END IF;
    IF p_ok THEN
        nxt := 'done';
        nxt_tries := tries;
    ELSE
        nxt_tries := tries + 1;
        nxt := CASE WHEN nxt_tries >= 6 THEN 'failed' ELSE 'pending' END;
    END IF;
    EXECUTE format('UPDATE public.call_cleanups SET %I = $1, %I = $2, %I = CASE WHEN $3 THEN %I ELSE now() + make_interval(secs => 30 * power(2, $2 - 1)::double precision) END WHERE id = $4',
                   p_step || '_state', p_step || '_attempts', p_step || '_next_at', p_step || '_next_at')
        USING nxt, nxt_tries, p_ok, p_id;
    SELECT * INTO k FROM public.call_cleanups x WHERE x.id = p_id;
    roll := public.call_cleanup_rollup(k.storage_state, k.agent_state, k.calendar_state, k.sheet_state,
                                       k.storage_attempts + k.agent_attempts + k.calendar_attempts + k.sheet_attempts);
    IF p_ok AND p_step = 'calendar' AND k.calendar_action = 'delete' THEN
        -- The event is gone, so the lead must not say there is one (and a call-back time set again later is added afresh).
        UPDATE public.leads SET calendar_state = '', calendar_event_id = ''
         WHERE id = k.calendar_lead_id AND calendar_event_id = k.calendar_event_id;
    END IF;
    UPDATE public.call_cleanups SET state = roll,
           last_error = CASE WHEN p_ok THEN last_error ELSE why END,
           done_at = CASE WHEN roll = 'done' THEN now() END,
           provider_call_id = CASE WHEN roll = 'done' THEN NULL ELSE provider_call_id END,
           recording_stem = CASE WHEN roll = 'done' THEN NULL ELSE recording_stem END,
           calendar_event_id = CASE WHEN roll = 'done' THEN NULL ELSE calendar_event_id END,
           calendar_lead_id = CASE WHEN roll = 'done' THEN NULL ELSE calendar_lead_id END,
           updated_at = now()
     WHERE id = p_id;
    RETURN roll;
END $$;

DROP FUNCTION call_deletion_retry(uuid);
CREATE FUNCTION call_deletion_retry(p_call_id uuid)
RETURNS text
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    ws  uuid := public.app_workspace();
    usr uuid := public.app_user();
    k   public.call_cleanups%ROWTYPE;
    roll text;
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
           storage_attempts = CASE WHEN storage_state = 'failed' THEN 0 ELSE storage_attempts END,
           agent_attempts = CASE WHEN agent_state = 'failed' THEN 0 ELSE agent_attempts END,
           calendar_attempts = CASE WHEN calendar_state = 'failed' THEN 0 ELSE calendar_attempts END,
           sheet_attempts = CASE WHEN sheet_state = 'failed' THEN 0 ELSE sheet_attempts END,
           storage_next_at = CASE WHEN storage_state = 'failed' THEN now() ELSE storage_next_at END,
           agent_next_at = CASE WHEN agent_state = 'failed' THEN now() ELSE agent_next_at END,
           calendar_next_at = CASE WHEN calendar_state = 'failed' THEN now() ELSE calendar_next_at END,
           sheet_next_at = CASE WHEN sheet_state = 'failed' THEN now() ELSE sheet_next_at END,
           storage_state = CASE WHEN storage_state = 'failed' THEN 'pending' ELSE storage_state END,
           agent_state = CASE WHEN agent_state = 'failed' THEN 'pending' ELSE agent_state END,
           calendar_state = CASE WHEN calendar_state = 'failed' THEN 'pending' ELSE calendar_state END,
           sheet_state = CASE WHEN sheet_state = 'failed' THEN 'pending' ELSE sheet_state END,
           updated_at = now()
     WHERE id = k.id;
    SELECT * INTO k FROM public.call_cleanups x WHERE x.id = k.id;
    roll := public.call_cleanup_rollup(k.storage_state, k.agent_state, k.calendar_state, k.sheet_state,
                                       k.storage_attempts + k.agent_attempts + k.calendar_attempts + k.sheet_attempts);
    UPDATE public.call_cleanups SET state = roll WHERE id = k.id;
    RETURN roll;
END $$;

REVOKE ALL ON FUNCTION delete_call(uuid), call_deletion_status(uuid), call_deletion_retry(uuid),
                       call_cleanup_claim(text, integer), call_cleanup_report(uuid, text, boolean, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION delete_call(uuid), call_deletion_status(uuid), call_deletion_retry(uuid) TO callvilo_dashboard;
GRANT EXECUTE ON FUNCTION call_cleanup_claim(text, integer), call_cleanup_report(uuid, text, boolean, text) TO callvilo_dashboard, callvilo_agent;
