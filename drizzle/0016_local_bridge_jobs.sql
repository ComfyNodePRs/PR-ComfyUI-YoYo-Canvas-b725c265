CREATE TABLE IF NOT EXISTS local_bridge_jobs (
  job_id TEXT PRIMARY KEY,
  kind TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'queued',
  project_id TEXT,
  node_id TEXT,
  expects_action TEXT,
  dedupe_key TEXT,
  payload TEXT NOT NULL DEFAULT '{}',
  error TEXT,
  created_at INTEGER NOT NULL,
  updated_at INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_bridge_jobs_status ON local_bridge_jobs (status, created_at);
CREATE INDEX IF NOT EXISTS idx_bridge_jobs_dedupe ON local_bridge_jobs (dedupe_key, status);
