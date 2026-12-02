"""SQLite WAL ledger: six tables giving lineage from commit SHA to eval result."""
import hashlib
import sqlite3

SCHEMA = """
CREATE TABLE IF NOT EXISTS repositories (
  id INTEGER PRIMARY KEY, url TEXT, base_commit TEXT NOT NULL, stack TEXT, image_digest TEXT,
  UNIQUE (url, base_commit));
CREATE TABLE IF NOT EXISTS factory_runs (
  id INTEGER PRIMARY KEY, repo_id INTEGER REFERENCES repositories(id), mode TEXT,
  slots INTEGER, accepted INTEGER DEFAULT 0, total_usd REAL DEFAULT 0);
CREATE TABLE IF NOT EXISTS task_candidates (
  id INTEGER PRIMARY KEY, run_id INTEGER REFERENCES factory_runs(id),
  idempotency_key TEXT UNIQUE NOT NULL, category TEXT, difficulty TEXT, ast_fingerprint TEXT,
  status TEXT NOT NULL, rejection_reason TEXT, package_sha256 TEXT);
CREATE TABLE IF NOT EXISTS task_plans (
  candidate_id INTEGER PRIMARY KEY REFERENCES task_candidates(id),
  plan_json TEXT NOT NULL, attempts INTEGER DEFAULT 0, spec_sha256 TEXT, last_error TEXT,
  updated_at TEXT, package_path TEXT, repairs INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS validation_executions (
  id INTEGER PRIMARY KEY, candidate_id INTEGER REFERENCES task_candidates(id),
  phase TEXT NOT NULL, run_index INTEGER, exit_code INTEGER, f2p_passed INTEGER,
  p2p_passed INTEGER, ctrf_path TEXT);
CREATE TABLE IF NOT EXISTS eval_runs (
  id INTEGER PRIMARY KEY, candidate_id INTEGER REFERENCES task_candidates(id),
  model_id TEXT, resolved INTEGER, bloat_ratio REAL, blast_radius INTEGER, atif_path TEXT);
CREATE TABLE IF NOT EXISTS jobs (
  id INTEGER PRIMARY KEY, repo TEXT NOT NULL, commit_sha TEXT, slots INTEGER NOT NULL,
  max_budget_usd REAL NOT NULL, status TEXT NOT NULL, run_id INTEGER, exit_code INTEGER,
  log_tail TEXT, created_at TEXT, started_at TEXT, finished_at TEXT, created_by TEXT);
CREATE TABLE IF NOT EXISTS portal_users (
  id INTEGER PRIMARY KEY, name TEXT UNIQUE NOT NULL,
  role TEXT NOT NULL CHECK (role IN ('admin','user')), token_sha256 TEXT UNIQUE NOT NULL,
  created_at TEXT, revoked_at TEXT);
CREATE TABLE IF NOT EXISTS portal_sessions (
  token_sha256 TEXT PRIMARY KEY NOT NULL, name TEXT NOT NULL,
  role TEXT NOT NULL CHECK (role IN ('admin','user')),
  created_at TEXT NOT NULL, expires_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS portal_oidc_attempts (
  state TEXT PRIMARY KEY NOT NULL, nonce TEXT NOT NULL, verifier TEXT NOT NULL,
  expires_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS idx_candidates_run_status ON task_candidates(run_id, status);
CREATE INDEX IF NOT EXISTS idx_val_exec_cand_phase ON validation_executions(candidate_id, phase);
CREATE INDEX IF NOT EXISTS idx_jobs_status_id ON jobs(status, id);
"""


def idempotency_key(repo: str, commit: str, mode: str, slot: int) -> str:
    return hashlib.sha256(f"{repo}|{commit}|{mode}|{slot}".encode()).hexdigest()


def connect(path: str, *, check_same_thread: bool = True) -> sqlite3.Connection:
    con = sqlite3.connect(path, check_same_thread=check_same_thread)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA busy_timeout=5000")
    con.execute("PRAGMA foreign_keys=ON")
    con.executescript(SCHEMA)
    # `connect` is also called on ledgers made before a new column existed.
    have = {row[1] for row in con.execute("PRAGMA table_info(task_plans)")}
    if "package_path" not in have:
        con.execute("ALTER TABLE task_plans ADD COLUMN package_path TEXT")
    if "repairs" not in have:  # execution-guided repairs used so far (bounded per candidate)
        con.execute("ALTER TABLE task_plans ADD COLUMN repairs INTEGER DEFAULT 0")
    if "created_by" not in {row[1] for row in con.execute("PRAGMA table_info(jobs)")}:
        with con:
            con.execute("BEGIN IMMEDIATE")
            if "created_by" not in {row[1] for row in con.execute("PRAGMA table_info(jobs)")}:
                con.execute("ALTER TABLE jobs ADD COLUMN created_by TEXT")
    con.execute("CREATE INDEX IF NOT EXISTS idx_jobs_owner_id ON jobs(created_by, id)")
    return con
