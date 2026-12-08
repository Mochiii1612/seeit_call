-- The Callvilo database's roles, and who may connect to it. Run as a superuser inside the
-- callvilo database (on the server by deploy/dashboard_setup.sh, on a laptop by the Postgres
-- container's first start, dev/compose.yaml). Safe to run again.
--
--   callvilo_owner      owns every table; no login. Migrations run as it (dashboard/migrate.py).
--   callvilo_dashboard  the customer dashboard (app.callvilo.tech). Row-level security applies.
--   callvilo_agent      the phone agent (from Phase 2: routing and call records).
--
-- No passwords here. The server's setup script sets them and keeps them in root-only files;
-- the laptop's container trusts connections from this machine and nothing else.

DO $$
BEGIN
  IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'callvilo_owner') THEN
    CREATE ROLE callvilo_owner NOLOGIN;
  END IF;
  IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'callvilo_dashboard') THEN
    CREATE ROLE callvilo_dashboard LOGIN;
  END IF;
  IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'callvilo_agent') THEN
    CREATE ROLE callvilo_agent LOGIN;
  END IF;
  -- Neither login role may skip row-level security, own tables, or make roles or databases.
  ALTER ROLE callvilo_dashboard NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS NOINHERIT;
  ALTER ROLE callvilo_agent NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS NOINHERIT;

  EXECUTE format('ALTER DATABASE %I OWNER TO callvilo_owner', current_database());
  EXECUTE format('REVOKE ALL ON DATABASE %I FROM PUBLIC', current_database());
  EXECUTE format('GRANT CONNECT ON DATABASE %I TO callvilo_dashboard, callvilo_agent', current_database());
END $$;

ALTER SCHEMA public OWNER TO callvilo_owner;
REVOKE ALL ON SCHEMA public FROM PUBLIC;
GRANT USAGE ON SCHEMA public TO callvilo_dashboard, callvilo_agent;
