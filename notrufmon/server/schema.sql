-- notrufmon schema (idempotent; applied at every start)
SELECT pg_advisory_xact_lock(911112);

-- a site = one probe (Raspberry Pi + gateway) somewhere in the country
CREATE TABLE IF NOT EXISTS sites (
  id           text PRIMARY KEY,
  name         text NOT NULL,
  region       text NOT NULL DEFAULT '',
  enabled      boolean NOT NULL DEFAULT true,
  token_hash   text UNIQUE,
  testcall_at  timestamptz,
  created_at   timestamptz NOT NULL DEFAULT now(),
  updated_at   timestamptz NOT NULL DEFAULT now()
);

-- a line = one calling number in one network, tested from a site
CREATE TABLE IF NOT EXISTS lines (
  id             serial PRIMARY KEY,
  site_id        text NOT NULL REFERENCES sites(id) ON DELETE CASCADE ON UPDATE CASCADE,
  position       integer NOT NULL DEFAULT 0,
  label          text NOT NULL,
  kind           text NOT NULL DEFAULT 'voip',          -- voip | mobile
  network        text NOT NULL DEFAULT '',              -- POST, Orange, Tango, VoIP provider name
  cli            text NOT NULL,                          -- calling number as it must arrive (E.164)
  target         text NOT NULL DEFAULT '112',
  enabled        boolean NOT NULL DEFAULT true,
  sip_domain     text NOT NULL,
  sip_port       integer NOT NULL DEFAULT 5060,
  sip_proxy      text,
  username       text NOT NULL,
  password       text NOT NULL DEFAULT '',
  auth_username  text,
  register       boolean NOT NULL DEFAULT true,          -- false: gateway / IP trunk without REGISTER
  created_at     timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS lines_site ON lines (site_id, position);

-- one row per test: announced by the probe, evaluated when both sides reported
CREATE TABLE IF NOT EXISTS tests (
  id            uuid PRIMARY KEY,
  time          timestamptz NOT NULL,                    -- announcement
  site_id       text NOT NULL,
  line_id       integer,
  line_label    text,
  kind          text,
  network       text,
  expected_cli  text,
  result        text NOT NULL,                           -- ok | no_audio | wrong_cli | not_delivered | misrouted | probe_error
  reason        text,
  available     boolean NOT NULL,
  counted       boolean NOT NULL,
  sip_code      integer,
  setup_ms      real,
  delivered_cli text,
  audio_up      boolean,
  audio_down    boolean,
  finished_at   timestamptz,
  probe         jsonb,
  call_in       jsonb
);
CREATE INDEX IF NOT EXISTS tests_time ON tests (time DESC);
CREATE INDEX IF NOT EXISTS tests_line_time ON tests (line_id, time DESC);

-- every call that reached the termination, matched or not
CREATE TABLE IF NOT EXISTS calls_in (
  time        timestamptz NOT NULL,
  call_id     text,
  src         text,
  cli         text[],
  dialed      text,
  test_id     uuid,
  answered    boolean,
  duration_s  real,
  audio_ok    boolean,
  raw         jsonb
);
CREATE INDEX IF NOT EXISTS calls_in_time ON calls_in (time DESC);

-- sign of life of the probes (every minute)
CREATE TABLE IF NOT EXISTS probe_health (
  time        timestamptz NOT NULL,
  site_id     text NOT NULL,
  version     text,
  remote_ip   text,
  local_ip    text,
  uptime_s    real,
  outbox      integer,
  lines       jsonb                                       -- per line: registered, error
);
CREATE INDEX IF NOT EXISTS probe_health_site_time ON probe_health (site_id, time DESC);

CREATE TABLE IF NOT EXISTS settings (
  key   text PRIMARY KEY,
  value text NOT NULL
);

-- 0.3: Yeastar gateway per site (TG API for the state of the GSM ports)
ALTER TABLE sites ADD COLUMN IF NOT EXISTS gw_host text;
ALTER TABLE sites ADD COLUMN IF NOT EXISTS gw_api_port integer NOT NULL DEFAULT 5038;
ALTER TABLE sites ADD COLUMN IF NOT EXISTS gw_api_user text;
ALTER TABLE sites ADD COLUMN IF NOT EXISTS gw_api_password text NOT NULL DEFAULT '';
ALTER TABLE lines ADD COLUMN IF NOT EXISTS gsm_port integer;              -- mobile: GSM port of the SIM (1, 2, ...)
ALTER TABLE tests ADD COLUMN IF NOT EXISTS gsm_network text;              -- network the SIM was registered in
ALTER TABLE tests ADD COLUMN IF NOT EXISTS gsm_signal_dbm integer;

-- 0.4: alerting - current state per alert key, history (also the mail outbox), maintenance windows
CREATE TABLE IF NOT EXISTS alert_state (
  key        text PRIMARY KEY,          -- line:<id> | network:<name> | avail:<name> | measure:<id> | probe:<site> | results:<site> | system
  site_id    text,
  network    text,
  title      text NOT NULL DEFAULT '',
  active     boolean NOT NULL,
  since      timestamptz NOT NULL,
  detail     text,
  escalated  boolean NOT NULL DEFAULT false
);
CREATE TABLE IF NOT EXISTS alert_log (
  id         bigserial PRIMARY KEY,
  time       timestamptz NOT NULL DEFAULT now(),
  key        text NOT NULL,
  site_id    text,
  network    text,
  kind       text NOT NULL,             -- alarm | ok | escalation
  text       text NOT NULL,
  mailed     boolean NOT NULL DEFAULT false
);
CREATE INDEX IF NOT EXISTS alert_log_time ON alert_log (time DESC);
CREATE TABLE IF NOT EXISTS maintenance (
  id         serial PRIMARY KEY,
  start_at   timestamptz NOT NULL,
  end_at     timestamptz NOT NULL,
  site_id    text,                      -- NULL = all sites
  network    text,                      -- NULL = all networks
  note       text NOT NULL DEFAULT '',
  created_at timestamptz NOT NULL DEFAULT now()
);

-- 0.6: WireGuard tunnel for remote maintenance (one address per site / probe)
ALTER TABLE sites ADD COLUMN IF NOT EXISTS wg_public_key text UNIQUE;
ALTER TABLE sites ADD COLUMN IF NOT EXISTS wg_address text UNIQUE;
ALTER TABLE sites ADD COLUMN IF NOT EXISTS wg_last_handshake timestamptz;
ALTER TABLE sites ADD COLUMN IF NOT EXISTS wg_endpoint text;

-- 0.9: identity the probe offers to the platform (P-Preferred-Identity): off | e164 | plain | national
ALTER TABLE lines ADD COLUMN IF NOT EXISTS identity text NOT NULL DEFAULT 'e164';

-- 0.11: users of the web UI / Grafana and the audit log of changes
CREATE TABLE IF NOT EXISTS users (
  id             serial PRIMARY KEY,
  username       text UNIQUE NOT NULL,
  password_hash  text NOT NULL,
  role           text NOT NULL DEFAULT 'viewer',      -- admin | operator | viewer
  enabled        boolean NOT NULL DEFAULT true,
  failed         integer NOT NULL DEFAULT 0,
  locked_until   timestamptz,
  last_login     timestamptz,
  created_at     timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS audit_log (
  id        bigserial PRIMARY KEY,
  time      timestamptz NOT NULL DEFAULT now(),
  username  text NOT NULL,
  action    text NOT NULL,
  detail    text NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS audit_log_time ON audit_log (time DESC);

-- 0.13: emergency number of each test (112, 113 or 'test' for any other number, e.g. a lab number);
-- stored with the test so that later changes of the line do not rewrite history
ALTER TABLE tests ADD COLUMN IF NOT EXISTS service text;
UPDATE tests t SET service = CASE regexp_replace(l.target, '\D', '', 'g') WHEN '112' THEN '112' WHEN '113' THEN '113'
                                  ELSE 'test' END
  FROM lines l WHERE t.service IS NULL AND l.id = t.line_id;
UPDATE tests SET service = 'test' WHERE service IS NULL;
CREATE INDEX IF NOT EXISTS tests_service_time ON tests (service, time DESC);
ALTER TABLE tests ALTER COLUMN service SET DEFAULT '112';     -- after the backfill above

-- 0.13.5: no default for the dialled number - a line must never call 112 without it being entered on purpose
ALTER TABLE lines ALTER COLUMN target DROP DEFAULT;
