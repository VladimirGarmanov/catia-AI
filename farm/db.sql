CREATE TABLE IF NOT EXISTS settings(id int PRIMARY KEY CHECK(id=1), paused boolean NOT NULL DEFAULT false);
INSERT INTO settings(id) VALUES(1) ON CONFLICT DO NOTHING;
CREATE TABLE IF NOT EXISTS workers(
 name text PRIMARY KEY, paused boolean NOT NULL DEFAULT false, seen timestamptz,
 telemetry jsonb NOT NULL DEFAULT '{}');
CREATE TABLE IF NOT EXISTS slots(
 token uuid PRIMARY KEY, worker text NOT NULL REFERENCES workers(name), lane int NOT NULL,
 last_seen timestamptz NOT NULL DEFAULT now(), UNIQUE(worker,lane));
CREATE TABLE IF NOT EXISTS jobs(
 id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY, dataset text NOT NULL, item text NOT NULL,
 source text NOT NULL, license text NOT NULL, split text NOT NULL, input_hash text NOT NULL,
 ref_hash text, plan_hash text, canonical_id bigint REFERENCES jobs(id), status text NOT NULL
 CHECK(status IN ('pending','leased','done','failed','skipped')),
 worker text REFERENCES workers(name), slot uuid, epoch int NOT NULL DEFAULT 0, deadline timestamptz,
 attempts int NOT NULL DEFAULT 0, started timestamptz, finished timestamptz, seconds double precision,
 reason text, detail text, result_hash text, publication jsonb, pilot text,
 UNIQUE(dataset,item));
ALTER TABLE jobs ADD COLUMN IF NOT EXISTS geometry_hash text;
ALTER TABLE jobs ADD COLUMN IF NOT EXISTS part_kind text;
CREATE INDEX IF NOT EXISTS jobs_geom ON jobs(geometry_hash);
CREATE INDEX IF NOT EXISTS jobs_ready ON jobs(status,id);
CREATE INDEX IF NOT EXISTS jobs_plan ON jobs(plan_hash) WHERE canonical_id IS NULL;
CREATE INDEX IF NOT EXISTS jobs_ref ON jobs(ref_hash) WHERE canonical_id IS NULL;
CREATE TABLE IF NOT EXISTS events(id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
 job bigint REFERENCES jobs(id), ts timestamptz NOT NULL DEFAULT now(), epoch int,
 worker text, code text NOT NULL, detail text);
CREATE TABLE IF NOT EXISTS pilot_members(pilot text NOT NULL, job bigint REFERENCES jobs(id),
 PRIMARY KEY(pilot,job));
CREATE TABLE IF NOT EXISTS pilot_population(pilot text NOT NULL,dataset text NOT NULL,total bigint NOT NULL,
 PRIMARY KEY(pilot,dataset));
ALTER TABLE jobs ADD COLUMN IF NOT EXISTS reference_origin text;
ALTER TABLE jobs ADD COLUMN IF NOT EXISTS source_provenance jsonb NOT NULL DEFAULT '{}';
ALTER TABLE settings ADD COLUMN IF NOT EXISTS native_contract jsonb;
CREATE INDEX IF NOT EXISTS events_attempt ON events(job,epoch);
ALTER TABLE slots ADD COLUMN IF NOT EXISTS profile_ok boolean NOT NULL DEFAULT false;
