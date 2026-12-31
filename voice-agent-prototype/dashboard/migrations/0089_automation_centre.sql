-- Automation Centre, stage S1 (31 Dec 2026): the database foundation of the Pipeline's Automation Centre, and nothing else.
-- Specification: docs/AUTOMATION_CENTRE_PHASE2_FINAL_SPEC.md (canonical; sections 4 and 5). No application code, route, screen, flag or
-- worker uses anything here yet, no workspace is switched on, and the dialer, the Pipeline's rule engine and its WhatsApp sender are
-- untouched: with every workspace in LEGACY mode (workspaces.automations_on = false, the default) behaviour is exactly what 0088 defines.
--
-- An AUTOMATION is one of the Pipeline's eight rules (first_call, short_callback, interest_followup, resume_chase, batch_reminder,
-- feedback, meeting_reminder, agreed_callback). Four new tables hold what the Automation Centre will show and control:
--   pipeline_automations         one row per workspace and rule: its CURRENT state (running, paused, stopped) and its live run
--   pipeline_automation_runs     one row per time an automation was started: a RUN (running, paused, stopped, completed)
--   pipeline_automation_members  one row per person in a run, per EPISODE: whether they are still being worked, done, exhausted,
--                                removed or stopped. A person who is removed or finished and later re-enrolled gets a NEW episode;
--                                the earlier one is never changed back, so history is preserved
--   pipeline_automation_events   what was done to an automation, a run or a participant: append-only, ids, closed words and counts only
-- plus member_id on the to-dos (pipeline_tasks), the queue (outbound_calls) and the call outcomes (pipeline_call_outcomes), so a later
-- stage can tie each to the person's membership, pipeline_runs.automation_run_id (a Live calling run's umbrella, first calls only),
-- and workspaces.automations_on, the per-workspace switch between LEGACY and MANAGED mode.
--
-- Counts are never stored (spec R7): every figure is derived from members, outcomes, to-dos and events.
--
-- Security (as 0085-0088):
--   * the four tables: row-level security ENABLED and FORCED; the dashboard role may SELECT its own workspace's rows and nothing else
--     (no INSERT, UPDATE, DELETE, TRUNCATE); the agent role has no grant; the owner role has one policy because the functions below
--     run as the owner. Every foreign key between them and the Pipeline's tables names workspace_id, so a row can never point at
--     another workspace's row
--   * every state change goes through a SECURITY DEFINER function with a pinned search_path (pg_catalog, pg_temp) and every object
--     schema-named. The actor functions work on the session's workspace alone (app_workspace(), set by the dashboard from the signed-in
--     session, never by the caller) and refuse anyone who is not an owner or manager of it in memberships (SQLSTATE 42501); a record of
--     another workspace is "not found" (P0002), indistinguishable from one that does not exist
--   * workspaces.automations_on can be changed by neither the dashboard nor the agent role (a guard trigger, judged on session_user,
--     refuses with 42501) and cannot be set unless the workspace has all eight automation rows (so MANAGED mode never starts with a
--     record missing). Nothing in this migration changes it for any workspace
--   * no function here is executable by PUBLIC or the agent role; the dashboard role may run the actor functions and the two reads
--
-- Not in this migration (later stages, see the specification section 15): the enrolment trigger and the writers' pre-check (S2),
-- the hold functions, claim and queue changes (S3a, S3b), WhatsApp (S4), completion capture (S5), screens (S6, S7), call-deletion
-- integration (S8) and the operator enable / backfill / disable commands (S9). Two known issues are NOT touched here and stay on the
-- risk register: queue_for's 30-slot window can be filled by switched-off to-dos so that a later first call is not queued (its fix is
-- S3a), and the dialer's claim costs about 91 ms with a 1,800-row queue where a set-based claim measured about 40 ms (S3a).
--
-- Additive only. Hand-run rollback: docs/AUTOMATION_CENTRE_ROLLBACK.sql.

-- ------------------------------------------------------------------ the switch (legacy / managed)

ALTER TABLE workspaces ADD COLUMN automations_on boolean NOT NULL DEFAULT false;

-- ------------------------------------------------------------------ the tables

CREATE TABLE pipeline_automations (
    workspace_id  uuid NOT NULL REFERENCES workspaces ON DELETE CASCADE,
    key           text NOT NULL CONSTRAINT pipeline_automations_key CHECK (key IN (
                      'first_call', 'short_callback', 'interest_followup', 'resume_chase', 'batch_reminder', 'feedback',
                      'meeting_reminder', 'agreed_callback')),
    state         text NOT NULL DEFAULT 'stopped' CHECK (state IN ('running', 'paused', 'stopped')),
    run_id        uuid,                                            -- its live run; see the foreign key below
    display_name  text NOT NULL DEFAULT '' CHECK (length(display_name) <= 80),
    description   text NOT NULL DEFAULT '' CHECK (length(description) <= 400),
    created_at    timestamptz NOT NULL DEFAULT now(),
    updated_at    timestamptz NOT NULL DEFAULT now(),
    updated_by    uuid REFERENCES users ON DELETE SET NULL,
    PRIMARY KEY (workspace_id, key),
    CONSTRAINT pipeline_automations_run_iff_live CHECK ((state = 'stopped') = (run_id IS NULL))
);

CREATE TABLE pipeline_automation_runs (
    id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    workspace_id     uuid NOT NULL,
    automation_key   text NOT NULL,
    run_no           integer NOT NULL CHECK (run_no >= 1),
    state            text NOT NULL DEFAULT 'running' CHECK (state IN ('running', 'paused', 'stopped', 'completed')),
    started_at       timestamptz NOT NULL DEFAULT now(),
    started_by       uuid REFERENCES users ON DELETE SET NULL,
    started_by_name  text NOT NULL DEFAULT '' CHECK (length(started_by_name) <= 120),   -- as shown then; kept if the user goes
    started_how      text NOT NULL DEFAULT 'team' CHECK (started_how IN ('team', 'enable', 'operator')),
    paused_at        timestamptz,
    ended_at         timestamptz,
    ended_by         uuid REFERENCES users ON DELETE SET NULL,
    ended_by_name    text NOT NULL DEFAULT '' CHECK (length(ended_by_name) <= 120),
    end_reason       text NOT NULL DEFAULT '' CHECK (end_reason IN ('', 'stopped_by_team', 'finished_by_team', 'closed_by_operator')),
    is_legacy        boolean NOT NULL DEFAULT false,               -- the run made for what existed before automations were tracked
    FOREIGN KEY (workspace_id, automation_key) REFERENCES pipeline_automations (workspace_id, key) ON DELETE CASCADE,
    UNIQUE (workspace_id, automation_key, run_no),
    UNIQUE (workspace_id, id),
    UNIQUE (workspace_id, id, automation_key),
    CONSTRAINT pipeline_automation_runs_paused_iff CHECK ((state = 'paused') = (paused_at IS NOT NULL)),
    CONSTRAINT pipeline_automation_runs_ended_iff CHECK ((state IN ('stopped', 'completed')) = (ended_at IS NOT NULL)),
    CONSTRAINT pipeline_automation_runs_reason_iff CHECK ((state IN ('stopped', 'completed')) = (end_reason <> ''))
);
-- One live run per automation.
CREATE UNIQUE INDEX pipeline_automation_runs_one_live ON pipeline_automation_runs (workspace_id, automation_key)
    WHERE state IN ('running', 'paused');
CREATE INDEX pipeline_automation_runs_recent ON pipeline_automation_runs (workspace_id, automation_key, started_at DESC);

-- The automation's live run is a run of the same automation (the third column), checked at commit so that a run and the automation
-- pointing at it can be written in either order. NO ACTION, not SET NULL: a live automation with no run is invalid (the CHECK above),
-- so deleting the live run alone must fail; a workspace deleted whole removes both and passes.
ALTER TABLE pipeline_automations ADD CONSTRAINT pipeline_automations_run_fk
    FOREIGN KEY (workspace_id, run_id, key) REFERENCES pipeline_automation_runs (workspace_id, id, automation_key)
    DEFERRABLE INITIALLY DEFERRED;

CREATE TABLE pipeline_automation_members (
    id                uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    workspace_id      uuid NOT NULL,
    run_id            uuid NOT NULL,
    automation_key    text NOT NULL,
    person_id         uuid NOT NULL,
    episode           smallint NOT NULL DEFAULT 1 CHECK (episode BETWEEN 1 AND 20),
    reopened_from     uuid,                                        -- the earlier episode this one re-enrolled
    status            text NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'completed', 'exhausted', 'removed', 'stopped')),
    purpose           text NOT NULL DEFAULT 'unknown' CHECK (purpose IN (
                          'unknown', 'achieved', 'needs_verification', 'verified_yes', 'verified_no')),
    enrolled_at       timestamptz NOT NULL DEFAULT now(),
    enrolled_how      text NOT NULL CHECK (enrolled_how IN ('rule', 'upload', 'team', 'call_now', 'follow_on', 'legacy', 'reenrol')),
    first_task_id     uuid REFERENCES pipeline_tasks ON DELETE SET NULL,   -- for display only
    completed_at      timestamptz,
    completed_how     text NOT NULL DEFAULT '' CHECK (completed_how IN ('', 'auto', 'manual')),
    evidence_kind     text NOT NULL DEFAULT '' CHECK (evidence_kind IN (
                          '', 'call_talked', 'resume_file', 'moved_list', 'said_no', 'manual')),
    evidence_ref      uuid,                                        -- an outcome or file id; NO foreign key, so a deleted call never blocks
    verified_at       timestamptz,
    verified_by       uuid REFERENCES users ON DELETE SET NULL,
    verified_by_name  text NOT NULL DEFAULT '' CHECK (length(verified_by_name) <= 120),
    verify_note       text NOT NULL DEFAULT '' CHECK (length(verify_note) <= 300),
    removed_at        timestamptz,
    removed_by        uuid REFERENCES users ON DELETE SET NULL,
    removed_by_name   text NOT NULL DEFAULT '' CHECK (length(removed_by_name) <= 120),
    removed_reason    text NOT NULL DEFAULT '' CHECK (length(removed_reason) <= 200),
    stopped_at        timestamptz,
    created_at        timestamptz NOT NULL DEFAULT now(),
    updated_at        timestamptz NOT NULL DEFAULT now(),
    FOREIGN KEY (workspace_id, run_id, automation_key)
        REFERENCES pipeline_automation_runs (workspace_id, id, automation_key) ON DELETE CASCADE,
    FOREIGN KEY (workspace_id, person_id) REFERENCES pipeline_people (workspace_id, id) ON DELETE CASCADE,
    UNIQUE (workspace_id, id),
    UNIQUE (run_id, person_id, episode),
    CONSTRAINT pipeline_automation_members_removed_iff CHECK ((status = 'removed') = (removed_at IS NOT NULL)),
    CONSTRAINT pipeline_automation_members_stopped_iff CHECK ((status = 'stopped') = (stopped_at IS NOT NULL)),
    CONSTRAINT pipeline_automation_members_completed_iff CHECK (
        (status = 'completed') = (completed_at IS NOT NULL) AND (status = 'completed') = (completed_how <> '')),
    CONSTRAINT pipeline_automation_members_completed_purpose CHECK (
        status <> 'completed' OR purpose IN ('achieved', 'verified_yes')),
    -- Only an explicit re-enrolment opens a later episode (the specification's R4): a rule never does.
    CONSTRAINT pipeline_automation_members_later_episode_is_reenrol CHECK (episode = 1 OR enrolled_how = 'reenrol')
);
ALTER TABLE pipeline_automation_members ADD CONSTRAINT pipeline_automation_members_reopened_fk
    FOREIGN KEY (workspace_id, reopened_from) REFERENCES pipeline_automation_members (workspace_id, id) ON DELETE SET NULL (reopened_from);
-- One ACTIVE episode per person per run: a completed, exhausted or removed one never blocks the next, and never comes back.
CREATE UNIQUE INDEX pipeline_automation_members_one_active ON pipeline_automation_members (run_id, person_id) WHERE status = 'active';
CREATE INDEX pipeline_automation_members_by_status ON pipeline_automation_members (workspace_id, run_id, status);
CREATE INDEX pipeline_automation_members_by_enrolment ON pipeline_automation_members (run_id, enrolled_at, id);
CREATE INDEX pipeline_automation_members_by_person ON pipeline_automation_members (workspace_id, person_id);
-- For the foreign keys' own SET NULL when a to-do or an earlier episode goes.
CREATE INDEX pipeline_automation_members_by_task ON pipeline_automation_members (first_task_id) WHERE first_task_id IS NOT NULL;
CREATE INDEX pipeline_automation_members_by_reopened ON pipeline_automation_members (workspace_id, reopened_from) WHERE reopened_from IS NOT NULL;

CREATE TABLE pipeline_automation_events (
    id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    workspace_id    uuid NOT NULL REFERENCES workspaces ON DELETE CASCADE,
    automation_key  text NOT NULL,
    run_id          uuid,
    member_id       uuid,
    person_id       uuid,
    kind            text NOT NULL CHECK (kind IN (
                        'automation_enabled', 'automation_disabled', 'automation_started', 'automation_paused', 'automation_resumed',
                        'automation_stopped', 'automation_restarted', 'automation_finished', 'settings_changed',
                        'member_added', 'member_removed', 'member_reenrolled', 'member_completed', 'member_needs_verification',
                        'member_verified', 'member_exhausted', 'calls_cancelled', 'whatsapp_held', 'whatsapp_cancelled')),
    from_state      text CHECK (length(from_state) <= 20),
    to_state        text CHECK (length(to_state) <= 20),
    count           integer CHECK (count >= 0),
    outbound_id     uuid,                                          -- ids only, no foreign key: the row may be pruned or deleted
    task_id         uuid,
    actor_user_id   uuid REFERENCES users ON DELETE SET NULL,
    actor_name      text NOT NULL CHECK (length(actor_name) BETWEEN 1 AND 120),    -- 'System' or 'Operator' when not a person
    note            text NOT NULL DEFAULT '' CHECK (length(note) <= 300
                                                    AND note !~ '[0-9]{7,}' AND note !~ '@' AND note !~ '://'),
    at              timestamptz NOT NULL DEFAULT now(),
    FOREIGN KEY (workspace_id, automation_key) REFERENCES pipeline_automations (workspace_id, key) ON DELETE CASCADE,
    FOREIGN KEY (workspace_id, run_id) REFERENCES pipeline_automation_runs (workspace_id, id) ON DELETE CASCADE,
    FOREIGN KEY (workspace_id, member_id) REFERENCES pipeline_automation_members (workspace_id, id) ON DELETE SET NULL (member_id),
    FOREIGN KEY (workspace_id, person_id) REFERENCES pipeline_people (workspace_id, id) ON DELETE SET NULL (person_id)
);
CREATE INDEX pipeline_automation_events_by_run ON pipeline_automation_events (workspace_id, run_id, at DESC);
CREATE INDEX pipeline_automation_events_by_member ON pipeline_automation_events (workspace_id, member_id, at DESC) WHERE member_id IS NOT NULL;
CREATE INDEX pipeline_automation_events_by_time ON pipeline_automation_events (workspace_id, at DESC);
CREATE INDEX pipeline_automation_events_by_person ON pipeline_automation_events (workspace_id, person_id) WHERE person_id IS NOT NULL;

-- Nobody edits or erases history: no role may change an event (not even the owner or a superuser), except that a reference to a person,
-- a participant or a user may be cleared when that row goes (the foreign keys' own SET NULL), so an event outlives what it was about.
-- An individual event cannot be deleted by any role either; events go only with their workspace (the retention rule of the specification:
-- they are kept for the life of the workspace). The three triggers below enforce it, in the table itself, for every role:
--   * UPDATE   refused (pipeline_automation_events_frozen), save for clearing a reference
--   * DELETE   refused unless the event's workspace no longer exists (pipeline_automation_events_no_delete, below)
--   * TRUNCATE refused (pipeline_automation_events_no_truncate): this also stops TRUNCATE ... CASCADE reaching the table from workspaces
-- and each is ENABLE ALWAYS, so they also fire under session_replication_role = replica (which only a superuser can set).
-- What they cannot stop, and nothing in a database can: DDL by the table's owner or a superuser (DROP TABLE, ALTER TABLE ... DISABLE
-- TRIGGER, DROP TRIGGER). Those are schema changes, not row deletions, and are outside what a trigger can promise.
CREATE FUNCTION pipeline_automation_events_frozen() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
BEGIN
    IF ROW(NEW.id, NEW.workspace_id, NEW.automation_key, NEW.run_id, NEW.kind, NEW.from_state, NEW.to_state, NEW.count, NEW.outbound_id,
           NEW.task_id, NEW.actor_name, NEW.note, NEW.at)
       IS DISTINCT FROM
       ROW(OLD.id, OLD.workspace_id, OLD.automation_key, OLD.run_id, OLD.kind, OLD.from_state, OLD.to_state, OLD.count, OLD.outbound_id,
           OLD.task_id, OLD.actor_name, OLD.note, OLD.at)
       OR (NEW.member_id IS NOT NULL AND NEW.member_id IS DISTINCT FROM OLD.member_id)
       OR (NEW.person_id IS NOT NULL AND NEW.person_id IS DISTINCT FROM OLD.person_id)
       OR (NEW.actor_user_id IS NOT NULL AND NEW.actor_user_id IS DISTINCT FROM OLD.actor_user_id) THEN
        RAISE EXCEPTION 'automation events are append-only' USING ERRCODE = '42501';
    END IF;
    RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION pipeline_automation_events_frozen() FROM PUBLIC;
CREATE TRIGGER pipeline_automation_events_no_update BEFORE UPDATE ON pipeline_automation_events
    FOR EACH ROW EXECUTE FUNCTION pipeline_automation_events_frozen();

-- A workspace's deletion is the one thing that removes events, and it removes them through the foreign key's cascade, which deletes the
-- events AFTER the workspace row itself has been deleted by the same statement (the cascade is an AFTER trigger on workspaces and sees
-- that deletion). So a delete is allowed exactly when the event's workspace row is no longer there. That is decided from the data, not
-- from who the caller is or from any setting the caller could set: while the workspace exists, no role, owner or superuser, can delete an
-- event, and a deletion that is rolled back (a savepoint, an error) brings the workspace back and the guard with it. A cascade reaching
-- an event from a run or an automation being deleted (they are cascade parents too) finds its workspace still there and is refused, so
-- a run or an automation with events cannot be deleted by itself either. The function is SECURITY DEFINER so that row-level security
-- can never hide the workspace row from the check (which would read as "gone"); it reads one row and changes nothing.
CREATE FUNCTION pipeline_automation_events_no_delete() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
BEGIN
    IF EXISTS (SELECT 1 FROM public.workspaces w WHERE w.id = OLD.workspace_id) THEN
        RAISE EXCEPTION 'automation events are append-only: an event goes only with its workspace' USING ERRCODE = '42501';
    END IF;
    RETURN OLD;
END $$;
REVOKE ALL ON FUNCTION pipeline_automation_events_no_delete() FROM PUBLIC;
CREATE TRIGGER pipeline_automation_events_no_delete BEFORE DELETE ON pipeline_automation_events
    FOR EACH ROW EXECUTE FUNCTION pipeline_automation_events_no_delete();

CREATE FUNCTION pipeline_automation_events_no_truncate() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
BEGIN
    RAISE EXCEPTION 'automation events are append-only: the table cannot be truncated' USING ERRCODE = '42501';
END $$;
REVOKE ALL ON FUNCTION pipeline_automation_events_no_truncate() FROM PUBLIC;
CREATE TRIGGER pipeline_automation_events_no_truncate BEFORE TRUNCATE ON pipeline_automation_events
    FOR EACH STATEMENT EXECUTE FUNCTION pipeline_automation_events_no_truncate();

ALTER TABLE pipeline_automation_events ENABLE ALWAYS TRIGGER pipeline_automation_events_no_update;
ALTER TABLE pipeline_automation_events ENABLE ALWAYS TRIGGER pipeline_automation_events_no_delete;
ALTER TABLE pipeline_automation_events ENABLE ALWAYS TRIGGER pipeline_automation_events_no_truncate;

CREATE TRIGGER pipeline_automations_touch BEFORE UPDATE ON pipeline_automations FOR EACH ROW EXECUTE FUNCTION touch_updated_at();
CREATE TRIGGER pipeline_automation_members_touch BEFORE UPDATE ON pipeline_automation_members FOR EACH ROW EXECUTE FUNCTION touch_updated_at();

-- ------------------------------------------------------------------ row-level security and grants

DO $$
DECLARE t text;
BEGIN
    FOREACH t IN ARRAY ARRAY['pipeline_automations', 'pipeline_automation_runs', 'pipeline_automation_members',
                             'pipeline_automation_events'] LOOP
        EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY', t);
        EXECUTE format('ALTER TABLE %I FORCE ROW LEVEL SECURITY', t);
        EXECUTE format('CREATE POLICY workspace_isolation ON %I FOR SELECT USING (workspace_id = app_workspace())', t);
        -- The owner role runs the SECURITY DEFINER functions below; row-level security is forced on it too. The functions scope
        -- every statement to the session's workspace themselves.
        EXECUTE format('CREATE POLICY owner_reads ON %I FOR ALL TO callvilo_owner USING (true) WITH CHECK (true)', t);
        EXECUTE format('GRANT SELECT ON %I TO callvilo_dashboard', t);
    END LOOP;
END $$;

-- ------------------------------------------------------------------ where a to-do, a queued call and an outcome came from

-- Added NOT VALID and validated at once: every existing row is NULL, so nothing is scanned for a match. The keys name workspace_id, so
-- a row can only point at a participant of its own workspace. SET NULL clears only member_id, never the workspace.
ALTER TABLE pipeline_tasks ADD COLUMN member_id uuid;
ALTER TABLE pipeline_tasks ADD CONSTRAINT pipeline_tasks_member_fk FOREIGN KEY (workspace_id, member_id)
    REFERENCES pipeline_automation_members (workspace_id, id) ON DELETE SET NULL (member_id) NOT VALID;
ALTER TABLE pipeline_tasks VALIDATE CONSTRAINT pipeline_tasks_member_fk;
CREATE INDEX pipeline_tasks_member ON pipeline_tasks (member_id) WHERE member_id IS NOT NULL;

ALTER TABLE outbound_calls ADD COLUMN member_id uuid;
ALTER TABLE outbound_calls ADD CONSTRAINT outbound_calls_member_fk FOREIGN KEY (workspace_id, member_id)
    REFERENCES pipeline_automation_members (workspace_id, id) ON DELETE SET NULL (member_id) NOT VALID;
ALTER TABLE outbound_calls VALIDATE CONSTRAINT outbound_calls_member_fk;
CREATE INDEX outbound_calls_member ON outbound_calls (member_id) WHERE member_id IS NOT NULL;

ALTER TABLE pipeline_call_outcomes ADD COLUMN member_id uuid;
ALTER TABLE pipeline_call_outcomes ADD CONSTRAINT pipeline_call_outcomes_member_fk FOREIGN KEY (workspace_id, member_id)
    REFERENCES pipeline_automation_members (workspace_id, id) ON DELETE SET NULL (member_id) NOT VALID;
ALTER TABLE pipeline_call_outcomes VALIDATE CONSTRAINT pipeline_call_outcomes_member_fk;
CREATE INDEX pipeline_call_outcomes_member ON pipeline_call_outcomes (member_id) WHERE member_id IS NOT NULL;

-- A Live calling run (per list) belongs to the first-call automation's umbrella run.
ALTER TABLE pipeline_runs ADD COLUMN automation_run_id uuid;
ALTER TABLE pipeline_runs ADD CONSTRAINT pipeline_runs_automation_run_fk FOREIGN KEY (workspace_id, automation_run_id)
    REFERENCES pipeline_automation_runs (workspace_id, id) ON DELETE SET NULL (automation_run_id) NOT VALID;
ALTER TABLE pipeline_runs VALIDATE CONSTRAINT pipeline_runs_automation_run_fk;
CREATE INDEX pipeline_runs_automation ON pipeline_runs (automation_run_id) WHERE automation_run_id IS NOT NULL;

-- ------------------------------------------------------------------ the guard on the switch

CREATE FUNCTION workspaces_guard_automations() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    have integer;
BEGIN
    -- Only a change of the switch is judged: the dashboard makes workspaces (onboarding) and changes their other settings as before.
    IF TG_OP = 'INSERT' THEN
        IF NOT NEW.automations_on THEN
            RETURN NEW;
        END IF;
    ELSIF NEW.automations_on IS NOT DISTINCT FROM OLD.automations_on THEN
        RETURN NEW;
    END IF;
    -- Judged on the login role: current_user inside a SECURITY DEFINER function is the owner, session_user is who connected.
    IF session_user IN ('callvilo_dashboard', 'callvilo_agent') THEN
        RAISE EXCEPTION 'automations_on is switched by the operator only' USING ERRCODE = '42501';
    END IF;
    IF NEW.automations_on THEN
        SELECT count(*) INTO have FROM public.pipeline_automations a WHERE a.workspace_id = NEW.id;
        IF have <> 8 THEN
            RAISE EXCEPTION 'a workspace needs all eight automation records before it is managed (it has %)', have USING ERRCODE = '23514';
        END IF;
    END IF;
    RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION workspaces_guard_automations() FROM PUBLIC;
CREATE TRIGGER workspaces_automations_guard BEFORE INSERT OR UPDATE OF automations_on ON workspaces
    FOR EACH ROW EXECUTE FUNCTION workspaces_guard_automations();

-- ------------------------------------------------------------------ helpers (not granted to anyone: the functions below run them as the owner)

CREATE FUNCTION pipeline_automation_keys() RETURNS text[]
LANGUAGE sql IMMUTABLE SET search_path = pg_catalog, pg_temp AS $$
    SELECT ARRAY['first_call', 'short_callback', 'interest_followup', 'resume_chase', 'batch_reminder', 'feedback', 'meeting_reminder',
                 'agreed_callback']
$$;
REVOKE ALL ON FUNCTION pipeline_automation_keys() FROM PUBLIC;

-- Who is acting: the session's workspace and user, who must be an owner or manager of that workspace. Otherwise 42501.
CREATE FUNCTION pipeline_automation_actor(OUT ws uuid, OUT usr uuid, OUT who text)
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
BEGIN
    ws := public.app_workspace();
    usr := public.app_user();
    IF ws IS NULL OR usr IS NULL OR NOT EXISTS (
            SELECT 1 FROM public.memberships m WHERE m.workspace_id = ws AND m.user_id = usr AND m.role IN ('owner', 'manager')) THEN
        RAISE EXCEPTION 'only an owner or a manager may change automations' USING ERRCODE = '42501';
    END IF;
    SELECT left(coalesce(nullif(btrim(u.name), ''), 'The team'), 120) INTO who FROM public.users u WHERE u.id = usr;
    who := coalesce(who, 'The team');
END $$;
REVOKE ALL ON FUNCTION pipeline_automation_actor() FROM PUBLIC;

-- One line of an automation's history. The note is built by the caller from fixed words; the table's CHECKs refuse a number, an address
-- or a link as a second wall.
CREATE FUNCTION pipeline_automation_log(p_ws uuid, p_key text, p_run uuid, p_member uuid, p_person uuid, p_kind text, p_from text,
                                        p_to text, p_count integer, p_user uuid, p_who text, p_note text) RETURNS void
LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
    INSERT INTO public.pipeline_automation_events (workspace_id, automation_key, run_id, member_id, person_id, kind, from_state, to_state,
                                                   count, actor_user_id, actor_name, note)
    VALUES (p_ws, p_key, p_run, p_member, p_person, p_kind, p_from, p_to, p_count, p_user, coalesce(nullif(p_who, ''), 'System'),
            coalesce(p_note, ''))
$$;
REVOKE ALL ON FUNCTION pipeline_automation_log(uuid, text, uuid, uuid, uuid, text, text, text, integer, uuid, text, text) FROM PUBLIC;

-- The first thing every state change does, in this order (the one lock order of the specification, section 12): the actor is checked,
-- the key is checked, the Pipeline's one control lock is taken (the same lock a claim, Pause, Stop and the rule switches take, so a
-- committed change is seen by every later claim), the workspace's mode is read, and the automation's row is locked. managed = false
-- means LEGACY mode: the caller changes nothing. A MANAGED workspace whose record is missing raises (fail closed): it is a fault, not a state.
CREATE FUNCTION pipeline_automation_enter(p_key text, OUT ws uuid, OUT usr uuid, OUT who text, OUT managed boolean, OUT cur_state text,
                                          OUT cur_run uuid)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
BEGIN
    SELECT a.ws, a.usr, a.who INTO ws, usr, who FROM public.pipeline_automation_actor() a;
    IF p_key IS NULL OR NOT (p_key = ANY (public.pipeline_automation_keys())) THEN
        RAISE EXCEPTION 'unknown automation' USING ERRCODE = 'P0002';
    END IF;
    -- A legacy workspace takes no lock (nothing will change); a managed one is read again once the lock is held, so a switch made
    -- meanwhile is seen.
    SELECT w.automations_on INTO managed FROM public.workspaces w WHERE w.id = ws;
    IF NOT coalesce(managed, false) THEN
        managed := false;
        RETURN;
    END IF;
    PERFORM public.pipeline_control_lock();
    SELECT w.automations_on INTO managed FROM public.workspaces w WHERE w.id = ws;
    IF NOT coalesce(managed, false) THEN
        managed := false;
        RETURN;
    END IF;
    SELECT x.state, x.run_id INTO cur_state, cur_run FROM public.pipeline_automations x
     WHERE x.workspace_id = ws AND x.key = p_key FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'the automation record is missing' USING ERRCODE = 'P0002';
    END IF;
END $$;
REVOKE ALL ON FUNCTION pipeline_automation_enter(text) FROM PUBLIC;

-- The same for one participant: its automation is found first and locked (control lock, automation row, then the participant row).
CREATE FUNCTION pipeline_member_enter(p_member uuid, OUT ws uuid, OUT usr uuid, OUT who text, OUT managed boolean, OUT akey text,
                                      OUT arun uuid, OUT astate text)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
BEGIN
    SELECT a.ws, a.usr, a.who INTO ws, usr, who FROM public.pipeline_automation_actor() a;
    SELECT m.automation_key INTO akey FROM public.pipeline_automation_members m WHERE m.id = p_member AND m.workspace_id = ws;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'participant not found' USING ERRCODE = 'P0002';
    END IF;
    SELECT w.automations_on INTO managed FROM public.workspaces w WHERE w.id = ws;
    IF NOT coalesce(managed, false) THEN
        managed := false;
        RETURN;
    END IF;
    PERFORM public.pipeline_control_lock();
    SELECT w.automations_on INTO managed FROM public.workspaces w WHERE w.id = ws;
    IF NOT coalesce(managed, false) THEN
        managed := false;
        RETURN;
    END IF;
    SELECT x.state, x.run_id INTO astate, arun FROM public.pipeline_automations x
     WHERE x.workspace_id = ws AND x.key = akey FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'the automation record is missing' USING ERRCODE = 'P0002';
    END IF;
    PERFORM 1 FROM public.pipeline_automation_members m WHERE m.id = p_member AND m.workspace_id = ws FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'participant not found' USING ERRCODE = 'P0002';
    END IF;
END $$;
REVOKE ALL ON FUNCTION pipeline_member_enter(uuid) FROM PUBLIC;

-- What still has work in a run: the participants being worked (those awaiting verification are among them), their open AI to-dos, and
-- their queued or ringing calls. Finish needs all of them to be zero.
CREATE FUNCTION pipeline_automation_drain(p_ws uuid, p_run uuid, OUT active_members integer, OUT needs_verification integer,
                                          OUT open_todos integer, OUT live_calls integer)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
    SELECT (SELECT count(*)::integer FROM public.pipeline_automation_members m
             WHERE m.workspace_id = p_ws AND m.run_id = p_run AND m.status = 'active'),
           (SELECT count(*)::integer FROM public.pipeline_automation_members m
             WHERE m.workspace_id = p_ws AND m.run_id = p_run AND m.status = 'active' AND m.purpose = 'needs_verification'),
           (SELECT count(*)::integer FROM public.pipeline_tasks k
             WHERE k.workspace_id = p_ws AND k.status = 'open' AND k.owner = 'ai'
               AND k.member_id IN (SELECT m.id FROM public.pipeline_automation_members m WHERE m.workspace_id = p_ws AND m.run_id = p_run)),
           (SELECT count(*)::integer FROM public.outbound_calls o
             WHERE o.workspace_id = p_ws AND o.status IN ('queued', 'calling')
               AND o.member_id IN (SELECT m.id FROM public.pipeline_automation_members m WHERE m.workspace_id = p_ws AND m.run_id = p_run))
$$;
REVOKE ALL ON FUNCTION pipeline_automation_drain(uuid, uuid) FROM PUBLIC;

-- Opens a run of an automation that has none live, and points the automation at it. The caller holds the automation's row lock.
CREATE FUNCTION pipeline_automation_open_run(p_ws uuid, p_key text, p_usr uuid, p_who text, p_kind text) RETURNS uuid
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    run_number integer;
    rid uuid;
BEGIN
    SELECT coalesce(max(r.run_no), 0) + 1 INTO run_number FROM public.pipeline_automation_runs r
     WHERE r.workspace_id = p_ws AND r.automation_key = p_key;
    INSERT INTO public.pipeline_automation_runs (workspace_id, automation_key, run_no, state, started_by, started_by_name, started_how)
        VALUES (p_ws, p_key, run_number, 'running', p_usr, p_who, 'team') RETURNING id INTO rid;
    UPDATE public.pipeline_automations SET state = 'running', run_id = rid, updated_by = p_usr
     WHERE workspace_id = p_ws AND key = p_key;
    PERFORM public.pipeline_automation_log(p_ws, p_key, rid, NULL, NULL, p_kind, 'stopped', 'running', NULL, p_usr, p_who,
                                           'Run ' || run_number || ' started');
    RETURN rid;
END $$;
REVOKE ALL ON FUNCTION pipeline_automation_open_run(uuid, text, uuid, text, text) FROM PUBLIC;

-- ------------------------------------------------------------------ the automation's own state changes (owner or manager)
-- Every one returns (result, state, run_id, n): result is 'changed', 'already' (it was already so: nothing was done a second time),
-- 'state_changed' (p_expect was given and the automation was in another state: nothing was done), 'not_active' (not possible in the
-- state it is in), 'not_drained' (Finish with work left; n says how much), 'use_start_again' (Start on an automation that has run
-- before), or 'not_managed' (the workspace is in LEGACY mode: nothing was done). Unknown key or participant: P0002. Not an owner or
-- manager: 42501. p_expect is the state the caller's page showed, so a stale page cannot act on what changed since.

CREATE FUNCTION pipeline_automation_start(p_key text, p_expect text DEFAULT NULL)
RETURNS TABLE (result text, state text, run_id uuid, n integer)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
#variable_conflict use_column
DECLARE
    e record;
    rid uuid;
BEGIN
    SELECT * INTO e FROM public.pipeline_automation_enter(p_key);
    IF NOT e.managed THEN
        RETURN QUERY SELECT 'not_managed'::text, NULL::text, NULL::uuid, 0;
        RETURN;
    END IF;
    IF p_expect IS NOT NULL AND p_expect <> e.cur_state THEN
        RETURN QUERY SELECT 'state_changed'::text, e.cur_state, e.cur_run, 0;
        RETURN;
    END IF;
    IF e.cur_state <> 'stopped' THEN
        RETURN QUERY SELECT 'already'::text, e.cur_state, e.cur_run, 0;
        RETURN;
    END IF;
    IF EXISTS (SELECT 1 FROM public.pipeline_automation_runs r WHERE r.workspace_id = e.ws AND r.automation_key = p_key) THEN
        RETURN QUERY SELECT 'use_start_again'::text, e.cur_state, e.cur_run, 0;
        RETURN;
    END IF;
    rid := public.pipeline_automation_open_run(e.ws, p_key, e.usr, e.who, 'automation_started');
    RETURN QUERY SELECT 'changed'::text, 'running'::text, rid, 0;
END $$;

-- Start again after a Stop or a Finish: a NEW run (the old one is never revived; its participants and history stay). Needs p_confirm.
CREATE FUNCTION pipeline_automation_start_again(p_key text, p_confirm boolean, p_expect text DEFAULT NULL)
RETURNS TABLE (result text, state text, run_id uuid, n integer)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
#variable_conflict use_column
DECLARE
    e record;
    rid uuid;
BEGIN
    IF p_confirm IS NOT TRUE THEN
        RAISE EXCEPTION 'starting again needs confirmation' USING ERRCODE = '22023';
    END IF;
    SELECT * INTO e FROM public.pipeline_automation_enter(p_key);
    IF NOT e.managed THEN
        RETURN QUERY SELECT 'not_managed'::text, NULL::text, NULL::uuid, 0;
        RETURN;
    END IF;
    IF p_expect IS NOT NULL AND p_expect <> e.cur_state THEN
        RETURN QUERY SELECT 'state_changed'::text, e.cur_state, e.cur_run, 0;
        RETURN;
    END IF;
    IF e.cur_state <> 'stopped' THEN
        RETURN QUERY SELECT 'already'::text, e.cur_state, e.cur_run, 0;
        RETURN;
    END IF;
    rid := public.pipeline_automation_open_run(e.ws, p_key, e.usr, e.who, 'automation_restarted');
    RETURN QUERY SELECT 'changed'::text, 'running'::text, rid, 0;
END $$;

-- Pause: nothing new proceeds; nothing is cancelled and no due time is moved (the gate of a later stage holds the work). n is how many
-- queued calls of the run are waiting.
CREATE FUNCTION pipeline_automation_pause(p_key text, p_expect text DEFAULT NULL)
RETURNS TABLE (result text, state text, run_id uuid, n integer)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
#variable_conflict use_column
DECLARE
    e record;
    waiting integer;
BEGIN
    SELECT * INTO e FROM public.pipeline_automation_enter(p_key);
    IF NOT e.managed THEN
        RETURN QUERY SELECT 'not_managed'::text, NULL::text, NULL::uuid, 0;
        RETURN;
    END IF;
    IF p_expect IS NOT NULL AND p_expect <> e.cur_state THEN
        RETURN QUERY SELECT 'state_changed'::text, e.cur_state, e.cur_run, 0;
        RETURN;
    END IF;
    IF e.cur_state = 'paused' THEN
        RETURN QUERY SELECT 'already'::text, e.cur_state, e.cur_run, 0;
        RETURN;
    ELSIF e.cur_state <> 'running' THEN
        RETURN QUERY SELECT 'not_active'::text, e.cur_state, e.cur_run, 0;
        RETURN;
    END IF;
    UPDATE public.pipeline_automation_runs r SET state = 'paused', paused_at = now() WHERE r.id = e.cur_run AND r.workspace_id = e.ws;
    UPDATE public.pipeline_automations a SET state = 'paused', updated_by = e.usr WHERE a.workspace_id = e.ws AND a.key = p_key;
    SELECT count(*)::integer INTO waiting FROM public.outbound_calls o
     WHERE o.workspace_id = e.ws AND o.status = 'queued'
       AND o.member_id IN (SELECT m.id FROM public.pipeline_automation_members m WHERE m.workspace_id = e.ws AND m.run_id = e.cur_run);
    PERFORM public.pipeline_automation_log(e.ws, p_key, e.cur_run, NULL, NULL, 'automation_paused', 'running', 'paused', waiting, e.usr,
                                           e.who, 'Paused: nothing new proceeds until it is resumed');
    RETURN QUERY SELECT 'changed'::text, 'paused'::text, e.cur_run, waiting;
END $$;

CREATE FUNCTION pipeline_automation_resume(p_key text, p_expect text DEFAULT NULL)
RETURNS TABLE (result text, state text, run_id uuid, n integer)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
#variable_conflict use_column
DECLARE
    e record;
BEGIN
    SELECT * INTO e FROM public.pipeline_automation_enter(p_key);
    IF NOT e.managed THEN
        RETURN QUERY SELECT 'not_managed'::text, NULL::text, NULL::uuid, 0;
        RETURN;
    END IF;
    IF p_expect IS NOT NULL AND p_expect <> e.cur_state THEN
        RETURN QUERY SELECT 'state_changed'::text, e.cur_state, e.cur_run, 0;
        RETURN;
    END IF;
    IF e.cur_state = 'running' THEN
        RETURN QUERY SELECT 'already'::text, e.cur_state, e.cur_run, 0;
        RETURN;
    ELSIF e.cur_state <> 'paused' THEN
        RETURN QUERY SELECT 'not_active'::text, e.cur_state, e.cur_run, 0;
        RETURN;
    END IF;
    UPDATE public.pipeline_automation_runs r SET state = 'running', paused_at = NULL WHERE r.id = e.cur_run AND r.workspace_id = e.ws;
    UPDATE public.pipeline_automations a SET state = 'running', updated_by = e.usr WHERE a.workspace_id = e.ws AND a.key = p_key;
    PERFORM public.pipeline_automation_log(e.ws, p_key, e.cur_run, NULL, NULL, 'automation_resumed', 'paused', 'running', NULL, e.usr,
                                           e.who, 'Resumed');
    RETURN QUERY SELECT 'changed'::text, 'running'::text, e.cur_run, 0;
END $$;

-- Stop: the run ends. Its participants still being worked are stopped; their open AI to-dos and WhatsApps not yet sent, and their
-- queued calls, are cancelled in the same transaction. A call already ringing finishes (it is left alone). The first-call umbrella also
-- stops its Live calling runs, and the people they uploaded wait for Start calling: both belong to the stage that wires the umbrella (S7).
-- n is how many to-dos were cancelled.
CREATE FUNCTION pipeline_automation_stop(p_key text, p_expect text DEFAULT NULL)
RETURNS TABLE (result text, state text, run_id uuid, n integer)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
#variable_conflict use_column
DECLARE
    e record;
    ids uuid[];
    cancelled integer := 0;
    calls_gone integer := 0;
    messages integer := 0;
    stopped integer := 0;
    prior text;
BEGIN
    SELECT * INTO e FROM public.pipeline_automation_enter(p_key);
    IF NOT e.managed THEN
        RETURN QUERY SELECT 'not_managed'::text, NULL::text, NULL::uuid, 0;
        RETURN;
    END IF;
    IF p_expect IS NOT NULL AND p_expect <> e.cur_state THEN
        RETURN QUERY SELECT 'state_changed'::text, e.cur_state, e.cur_run, 0;
        RETURN;
    END IF;
    IF e.cur_state = 'stopped' THEN
        RETURN QUERY SELECT 'already'::text, e.cur_state, e.cur_run, 0;
        RETURN;
    END IF;
    prior := e.cur_state;

    WITH c AS (
        UPDATE public.pipeline_tasks k SET status = 'cancelled', done_at = now(),
               result = left('Stopped by ' || e.who || ' on Automations: not done', 400)
         WHERE k.workspace_id = e.ws AND k.status = 'open' AND k.owner = 'ai'
           AND k.member_id IN (SELECT m.id FROM public.pipeline_automation_members m WHERE m.workspace_id = e.ws AND m.run_id = e.cur_run)
           AND NOT EXISTS (SELECT 1 FROM public.outbound_calls o
                            WHERE o.workspace_id = e.ws AND o.pipeline_task_id = k.id AND o.status = 'calling')
        RETURNING k.id, k.kind)
    SELECT coalesce(array_agg(c.id), '{}'), count(*)::integer,
           (count(*) FILTER (WHERE NOT c.kind = ANY (public.pipeline_automation_keys())))::integer
      INTO ids, cancelled, messages FROM c;
    UPDATE public.outbound_calls o SET status = 'cancelled', closed_at = now(), result = 'Stopped'
     WHERE o.workspace_id = e.ws AND o.status = 'queued'
       AND (o.pipeline_task_id = ANY (ids)
            OR o.member_id IN (SELECT m.id FROM public.pipeline_automation_members m WHERE m.workspace_id = e.ws AND m.run_id = e.cur_run));
    GET DIAGNOSTICS calls_gone = ROW_COUNT;
    UPDATE public.pipeline_automation_members m SET status = 'stopped', stopped_at = now()
     WHERE m.workspace_id = e.ws AND m.run_id = e.cur_run AND m.status = 'active';
    GET DIAGNOSTICS stopped = ROW_COUNT;
    UPDATE public.pipeline_automation_runs r SET state = 'stopped', paused_at = NULL, ended_at = now(), ended_by = e.usr,
           ended_by_name = e.who, end_reason = 'stopped_by_team'
     WHERE r.id = e.cur_run AND r.workspace_id = e.ws;
    UPDATE public.pipeline_automations a SET state = 'stopped', run_id = NULL, updated_by = e.usr
     WHERE a.workspace_id = e.ws AND a.key = p_key;

    PERFORM public.pipeline_automation_log(e.ws, p_key, e.cur_run, NULL, NULL, 'automation_stopped', prior, 'stopped', stopped, e.usr,
                                           e.who, 'Stopped: the run has ended');
    IF calls_gone > 0 THEN
        PERFORM public.pipeline_automation_log(e.ws, p_key, e.cur_run, NULL, NULL, 'calls_cancelled', NULL, NULL, calls_gone, e.usr,
                                               e.who, 'Queued calls cancelled by Stop');
    END IF;
    IF messages > 0 THEN
        PERFORM public.pipeline_automation_log(e.ws, p_key, e.cur_run, NULL, NULL, 'whatsapp_cancelled', NULL, NULL, messages, e.usr,
                                               e.who, 'WhatsApps not yet sent cancelled by Stop');
    END IF;
    RETURN QUERY SELECT 'changed'::text, 'stopped'::text, e.cur_run, cancelled;
END $$;

-- Finish: only when nothing is left to do (no participant being worked or awaiting verification, no open to-do, no queued or ringing
-- call). Never automatic. The run is completed and the automation is stopped until it is started again.
CREATE FUNCTION pipeline_automation_finish(p_key text, p_expect text DEFAULT NULL)
RETURNS TABLE (result text, state text, run_id uuid, n integer)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
#variable_conflict use_column
DECLARE
    e record;
    d record;
BEGIN
    SELECT * INTO e FROM public.pipeline_automation_enter(p_key);
    IF NOT e.managed THEN
        RETURN QUERY SELECT 'not_managed'::text, NULL::text, NULL::uuid, 0;
        RETURN;
    END IF;
    IF p_expect IS NOT NULL AND p_expect <> e.cur_state THEN
        RETURN QUERY SELECT 'state_changed'::text, e.cur_state, e.cur_run, 0;
        RETURN;
    END IF;
    IF e.cur_state = 'stopped' THEN
        RETURN QUERY SELECT 'not_active'::text, e.cur_state, e.cur_run, 0;
        RETURN;
    END IF;
    SELECT * INTO d FROM public.pipeline_automation_drain(e.ws, e.cur_run);
    IF d.active_members + d.needs_verification + d.open_todos + d.live_calls > 0 THEN
        RETURN QUERY SELECT 'not_drained'::text, e.cur_state, e.cur_run, d.active_members + d.open_todos + d.live_calls;
        RETURN;
    END IF;
    UPDATE public.pipeline_automation_runs r SET state = 'completed', paused_at = NULL, ended_at = now(), ended_by = e.usr,
           ended_by_name = e.who, end_reason = 'finished_by_team'
     WHERE r.id = e.cur_run AND r.workspace_id = e.ws;
    UPDATE public.pipeline_automations a SET state = 'stopped', run_id = NULL, updated_by = e.usr
     WHERE a.workspace_id = e.ws AND a.key = p_key;
    PERFORM public.pipeline_automation_log(e.ws, p_key, e.cur_run, NULL, NULL, 'automation_finished', e.cur_state, 'stopped', NULL,
                                           e.usr, e.who, 'Finished: nobody was left to work');
    RETURN QUERY SELECT 'changed'::text, 'stopped'::text, e.cur_run, 0;
END $$;

-- The name and description the team gave an automation (display only).
CREATE FUNCTION pipeline_automation_rename(p_key text, p_name text, p_description text)
RETURNS TABLE (result text, state text, run_id uuid, n integer)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
#variable_conflict use_column
DECLARE
    e record;
    nm text := btrim(coalesce(p_name, ''));
    ds text := btrim(coalesce(p_description, ''));
BEGIN
    IF length(nm) > 80 OR length(ds) > 400 THEN
        RAISE EXCEPTION 'the name or description is too long' USING ERRCODE = '22001';
    END IF;
    SELECT * INTO e FROM public.pipeline_automation_enter(p_key);
    IF NOT e.managed THEN
        RETURN QUERY SELECT 'not_managed'::text, NULL::text, NULL::uuid, 0;
        RETURN;
    END IF;
    IF EXISTS (SELECT 1 FROM public.pipeline_automations a WHERE a.workspace_id = e.ws AND a.key = p_key
                  AND a.display_name = nm AND a.description = ds) THEN
        RETURN QUERY SELECT 'already'::text, e.cur_state, e.cur_run, 0;
        RETURN;
    END IF;
    UPDATE public.pipeline_automations a SET display_name = nm, description = ds, updated_by = e.usr
     WHERE a.workspace_id = e.ws AND a.key = p_key;
    PERFORM public.pipeline_automation_log(e.ws, p_key, e.cur_run, NULL, NULL, 'settings_changed', NULL, NULL, NULL, e.usr, e.who,
                                           'Name or description changed');
    RETURN QUERY SELECT 'changed'::text, e.cur_state, e.cur_run, 0;
END $$;

-- ------------------------------------------------------------------ one participant's changes (owner or manager)
-- Each returns (result, member_id, status, n): 'changed', 'already', 'not_active' (the participant is not in a state this can happen
-- to), 'refused' (re-enrolment past the episode limit), or 'not_managed'. An earlier episode is never rewritten into an active one.

-- Remove from this automation: its open AI to-dos and WhatsApps not yet sent and its queued call are cancelled (a ringing call
-- finishes). Nothing of the person's record, their other automations or their history is touched. A first-call participant who was
-- waiting for Start calling no longer is.
CREATE FUNCTION pipeline_member_remove(p_member uuid, p_reason text DEFAULT '')
RETURNS TABLE (result text, member_id uuid, status text, n integer)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
#variable_conflict use_column
DECLARE
    e record;
    m public.pipeline_automation_members%ROWTYPE;
    cancelled integer := 0;
BEGIN
    SELECT * INTO e FROM public.pipeline_member_enter(p_member);
    IF NOT e.managed THEN
        RETURN QUERY SELECT 'not_managed'::text, p_member, NULL::text, 0;
        RETURN;
    END IF;
    SELECT * INTO m FROM public.pipeline_automation_members x WHERE x.id = p_member AND x.workspace_id = e.ws;
    IF m.status = 'removed' THEN
        RETURN QUERY SELECT 'already'::text, m.id, m.status, 0;
        RETURN;
    ELSIF m.status <> 'active' THEN
        RETURN QUERY SELECT 'not_active'::text, m.id, m.status, 0;
        RETURN;
    END IF;
    UPDATE public.pipeline_automation_members x SET status = 'removed', removed_at = now(), removed_by = e.usr,
           removed_by_name = e.who, removed_reason = left(btrim(coalesce(p_reason, '')), 200)
     WHERE x.id = m.id;
    WITH c AS (
        UPDATE public.pipeline_tasks k SET status = 'cancelled', done_at = now(),
               result = left('Removed from this automation by ' || e.who || ': not done', 400)
         WHERE k.workspace_id = e.ws AND k.member_id = m.id AND k.status = 'open' AND k.owner = 'ai'
           AND NOT EXISTS (SELECT 1 FROM public.outbound_calls o
                            WHERE o.workspace_id = e.ws AND o.pipeline_task_id = k.id AND o.status = 'calling')
        RETURNING k.id)
    SELECT count(*)::integer INTO cancelled FROM c;
    UPDATE public.outbound_calls o SET status = 'cancelled', closed_at = now(), result = 'Removed from this automation'
     WHERE o.workspace_id = e.ws AND o.member_id = m.id AND o.status = 'queued';
    IF m.automation_key = 'first_call' THEN
        UPDATE public.pipeline_people p SET ready_to_call = false, updated_at = now()
         WHERE p.workspace_id = e.ws AND p.id = m.person_id AND p.ready_to_call;
    END IF;
    PERFORM public.pipeline_automation_log(e.ws, m.automation_key, m.run_id, m.id, m.person_id, 'member_removed', 'active', 'removed',
                                           cancelled, e.usr, e.who, 'Removed from this automation');
    RETURN QUERY SELECT 'changed'::text, m.id, 'removed'::text, cancelled;
END $$;

-- Re-enrol: only an explicit act, only while the run is live, and only for someone completed, exhausted or removed. It opens a NEW
-- episode (the earlier row is left exactly as it was) and returns the new participant. Opening their to-do is the writers' job (S2).
CREATE FUNCTION pipeline_member_reenrol(p_member uuid)
RETURNS TABLE (result text, member_id uuid, status text, n integer)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
#variable_conflict use_column
DECLARE
    e record;
    m public.pipeline_automation_members%ROWTYPE;
    live uuid;
    nxt integer;
    nid uuid;
BEGIN
    SELECT * INTO e FROM public.pipeline_member_enter(p_member);
    IF NOT e.managed THEN
        RETURN QUERY SELECT 'not_managed'::text, p_member, NULL::text, 0;
        RETURN;
    END IF;
    SELECT * INTO m FROM public.pipeline_automation_members x WHERE x.id = p_member AND x.workspace_id = e.ws;
    IF m.run_id IS DISTINCT FROM e.arun OR e.astate = 'stopped' THEN
        RETURN QUERY SELECT 'not_active'::text, m.id, m.status, 0;               -- its run has ended: a new run enrols afresh
        RETURN;
    END IF;
    SELECT x.id INTO live FROM public.pipeline_automation_members x
     WHERE x.workspace_id = e.ws AND x.run_id = m.run_id AND x.person_id = m.person_id AND x.status = 'active';
    IF FOUND THEN
        RETURN QUERY SELECT 'already'::text, live, 'active'::text, 0;            -- already back (a second press, or a rule got there first)
        RETURN;
    END IF;
    IF m.status NOT IN ('completed', 'exhausted', 'removed') THEN
        RETURN QUERY SELECT 'not_active'::text, m.id, m.status, 0;
        RETURN;
    END IF;
    SELECT coalesce(max(x.episode), 0) + 1 INTO nxt FROM public.pipeline_automation_members x
     WHERE x.workspace_id = e.ws AND x.run_id = m.run_id AND x.person_id = m.person_id;
    IF nxt > 20 THEN
        RETURN QUERY SELECT 'refused'::text, m.id, m.status, 0;
        RETURN;
    END IF;
    INSERT INTO public.pipeline_automation_members (workspace_id, run_id, automation_key, person_id, episode, reopened_from, status,
                                                    enrolled_how)
        VALUES (e.ws, m.run_id, m.automation_key, m.person_id, nxt, (SELECT x.id FROM public.pipeline_automation_members x
                                                                      WHERE x.workspace_id = e.ws AND x.run_id = m.run_id
                                                                        AND x.person_id = m.person_id AND x.episode = nxt - 1),
                'active', 'reenrol')
        RETURNING id INTO nid;
    PERFORM public.pipeline_automation_log(e.ws, m.automation_key, m.run_id, nid, m.person_id, 'member_reenrolled', m.status, 'active',
                                           nxt, e.usr, e.who, 'Re-enrolled by the team as a new episode');
    RETURN QUERY SELECT 'changed'::text, nid, 'active'::text, nxt;
END $$;

-- The team's answer on someone awaiting verification (a resume file arrived, a reminder call was answered): yes completes them, no ends
-- them as exhausted. The earlier answer stands: a second press with the same answer is 'already'.
CREATE FUNCTION pipeline_member_verify(p_member uuid, p_yes boolean, p_note text DEFAULT '')
RETURNS TABLE (result text, member_id uuid, status text, n integer)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
#variable_conflict use_column
DECLARE
    e record;
    m public.pipeline_automation_members%ROWTYPE;
BEGIN
    IF p_yes IS NULL THEN
        RAISE EXCEPTION 'verification needs a yes or a no' USING ERRCODE = '22023';
    END IF;
    SELECT * INTO e FROM public.pipeline_member_enter(p_member);
    IF NOT e.managed THEN
        RETURN QUERY SELECT 'not_managed'::text, p_member, NULL::text, 0;
        RETURN;
    END IF;
    SELECT * INTO m FROM public.pipeline_automation_members x WHERE x.id = p_member AND x.workspace_id = e.ws;
    IF (m.purpose = 'verified_yes' AND p_yes) OR (m.purpose = 'verified_no' AND NOT p_yes) THEN
        RETURN QUERY SELECT 'already'::text, m.id, m.status, 0;
        RETURN;
    ELSIF m.status <> 'active' OR m.purpose <> 'needs_verification' THEN
        RETURN QUERY SELECT 'not_active'::text, m.id, m.status, 0;
        RETURN;
    END IF;
    IF p_yes THEN
        UPDATE public.pipeline_automation_members x SET status = 'completed', purpose = 'verified_yes', completed_at = now(),
               completed_how = 'manual', verified_at = now(), verified_by = e.usr, verified_by_name = e.who,
               verify_note = left(btrim(coalesce(p_note, '')), 300)
         WHERE x.id = m.id;
    ELSE
        UPDATE public.pipeline_automation_members x SET status = 'exhausted', purpose = 'verified_no', verified_at = now(),
               verified_by = e.usr, verified_by_name = e.who, verify_note = left(btrim(coalesce(p_note, '')), 300)
         WHERE x.id = m.id;
    END IF;
    PERFORM public.pipeline_automation_log(e.ws, m.automation_key, m.run_id, m.id, m.person_id, 'member_verified', 'active',
                                           CASE WHEN p_yes THEN 'completed' ELSE 'exhausted' END, NULL, e.usr, e.who,
                                           CASE WHEN p_yes THEN 'Verified by the team: done' ELSE 'Verified by the team: not done' END);
    RETURN QUERY SELECT 'changed'::text, m.id, CASE WHEN p_yes THEN 'completed' ELSE 'exhausted' END::text, 0;
END $$;

-- The team marks someone done by hand.
CREATE FUNCTION pipeline_member_complete(p_member uuid, p_note text DEFAULT '')
RETURNS TABLE (result text, member_id uuid, status text, n integer)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
#variable_conflict use_column
DECLARE
    e record;
    m public.pipeline_automation_members%ROWTYPE;
BEGIN
    SELECT * INTO e FROM public.pipeline_member_enter(p_member);
    IF NOT e.managed THEN
        RETURN QUERY SELECT 'not_managed'::text, p_member, NULL::text, 0;
        RETURN;
    END IF;
    SELECT * INTO m FROM public.pipeline_automation_members x WHERE x.id = p_member AND x.workspace_id = e.ws;
    IF m.status = 'completed' THEN
        RETURN QUERY SELECT 'already'::text, m.id, m.status, 0;
        RETURN;
    ELSIF m.status <> 'active' THEN
        RETURN QUERY SELECT 'not_active'::text, m.id, m.status, 0;
        RETURN;
    END IF;
    UPDATE public.pipeline_automation_members x SET status = 'completed', purpose = 'verified_yes', completed_at = now(),
           completed_how = 'manual', evidence_kind = 'manual', verified_at = now(), verified_by = e.usr, verified_by_name = e.who,
           verify_note = left(btrim(coalesce(p_note, '')), 300)
     WHERE x.id = m.id;
    PERFORM public.pipeline_automation_log(e.ws, m.automation_key, m.run_id, m.id, m.person_id, 'member_completed', 'active', 'completed',
                                           NULL, e.usr, e.who, 'Marked done by the team');
    RETURN QUERY SELECT 'changed'::text, m.id, 'completed'::text, 0;
END $$;

-- ------------------------------------------------------------------ reads (any member of the workspace)

-- What still has work in the automation's live run: the same figures Finish checks, for the screen that shows "all participants finished".
CREATE FUNCTION pipeline_automation_blockers(p_key text)
RETURNS TABLE (run_id uuid, active_members integer, needs_verification integer, open_todos integer, live_calls integer)
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
#variable_conflict use_column
DECLARE
    ws uuid := public.app_workspace();
    usr uuid := public.app_user();
    rid uuid;
BEGIN
    IF ws IS NULL OR usr IS NULL OR NOT EXISTS (SELECT 1 FROM public.memberships m WHERE m.workspace_id = ws AND m.user_id = usr) THEN
        RAISE EXCEPTION 'not a member of this workspace' USING ERRCODE = '42501';
    END IF;
    IF p_key IS NULL OR NOT (p_key = ANY (public.pipeline_automation_keys())) THEN
        RAISE EXCEPTION 'unknown automation' USING ERRCODE = 'P0002';
    END IF;
    SELECT a.run_id INTO rid FROM public.pipeline_automations a WHERE a.workspace_id = ws AND a.key = p_key;
    IF rid IS NULL THEN
        RETURN QUERY SELECT NULL::uuid, 0, 0, 0, 0;
        RETURN;
    END IF;
    RETURN QUERY SELECT rid, d.active_members, d.needs_verification, d.open_todos, d.live_calls
                   FROM public.pipeline_automation_drain(ws, rid) d;
END $$;

-- The health check: what is missing or out of step in a workspace, as (check, n) rows that are all 0 when the workspace is sound. It
-- is what lets MANAGED mode stay fail-closed visibly: a record that is missing is counted here, never ignored. The dashboard role may
-- ask about its own workspace only (and only as a member of it); an operator (a superuser or the owner role, no session) about any.
CREATE FUNCTION pipeline_automations_health(p_ws uuid)
RETURNS TABLE (check_name text, n bigint)
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    keys text[] := public.pipeline_automation_keys();
BEGIN
    IF session_user IN ('callvilo_dashboard', 'callvilo_agent') THEN
        IF public.app_workspace() IS DISTINCT FROM p_ws OR public.app_user() IS NULL OR NOT EXISTS (
                SELECT 1 FROM public.memberships m WHERE m.workspace_id = p_ws AND m.user_id = public.app_user()) THEN
            RAISE EXCEPTION 'not a member of this workspace' USING ERRCODE = '42501';
        END IF;
    ELSIF public.app_workspace() IS NOT NULL AND public.app_workspace() IS DISTINCT FROM p_ws THEN
        RAISE EXCEPTION 'the health check needs its own workspace' USING ERRCODE = '42501';
    END IF;
    RETURN QUERY
    SELECT v.check_name, v.n FROM (VALUES
        (1, 'missing_automation_records',
            (SELECT (8 - count(*))::bigint FROM public.pipeline_automations a WHERE a.workspace_id = p_ws)),
        (2, 'automations_out_of_step',
            (SELECT count(*) FROM public.pipeline_automations a
              WHERE a.workspace_id = p_ws
                AND ((a.state <> 'stopped' AND NOT EXISTS (SELECT 1 FROM public.pipeline_automation_runs r
                                                            WHERE r.workspace_id = p_ws AND r.id = a.run_id AND r.state = a.state))
                     OR (a.state = 'stopped' AND EXISTS (SELECT 1 FROM public.pipeline_automation_runs r
                                                          WHERE r.workspace_id = p_ws AND r.automation_key = a.key
                                                            AND r.state IN ('running', 'paused')))))),
        (3, 'active_members_in_an_ended_run',
            (SELECT count(*) FROM public.pipeline_automation_members m JOIN public.pipeline_automation_runs r ON r.id = m.run_id
              WHERE m.workspace_id = p_ws AND m.status = 'active' AND r.state NOT IN ('running', 'paused'))),
        (4, 'open_todos_without_a_participant',
            (SELECT count(*) FROM public.pipeline_tasks k
              WHERE k.workspace_id = p_ws AND k.status = 'open' AND k.owner = 'ai' AND k.member_id IS NULL
                AND k.kind = ANY (keys || ARRAY['wa_batch_reminder', 'wa_meeting_reminder']))),
        (5, 'queued_calls_without_a_participant',
            (SELECT count(*) FROM public.outbound_calls o
              WHERE o.workspace_id = p_ws AND o.purpose = 'pipeline' AND o.status IN ('queued', 'calling') AND o.member_id IS NULL))
    ) AS v(ord, check_name, n) ORDER BY v.ord;
END $$;

-- ------------------------------------------------------------------ who may run what

-- Everything above is closed to PUBLIC and the agent role. The dashboard role runs the actor functions (they re-check the role
-- themselves) and the two reads; the helpers, the guard and the frozen-events trigger function are the owner's alone.
REVOKE ALL ON FUNCTION pipeline_automation_start(text, text), pipeline_automation_start_again(text, boolean, text),
    pipeline_automation_pause(text, text), pipeline_automation_resume(text, text), pipeline_automation_stop(text, text),
    pipeline_automation_finish(text, text), pipeline_automation_rename(text, text, text),
    pipeline_member_remove(uuid, text), pipeline_member_reenrol(uuid), pipeline_member_verify(uuid, boolean, text),
    pipeline_member_complete(uuid, text), pipeline_automation_blockers(text), pipeline_automations_health(uuid) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION pipeline_automation_start(text, text), pipeline_automation_start_again(text, boolean, text),
    pipeline_automation_pause(text, text), pipeline_automation_resume(text, text), pipeline_automation_stop(text, text),
    pipeline_automation_finish(text, text), pipeline_automation_rename(text, text, text),
    pipeline_member_remove(uuid, text), pipeline_member_reenrol(uuid), pipeline_member_verify(uuid, boolean, text),
    pipeline_member_complete(uuid, text), pipeline_automation_blockers(text), pipeline_automations_health(uuid)
    TO callvilo_dashboard;
