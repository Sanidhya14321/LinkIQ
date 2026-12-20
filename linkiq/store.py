"""All LinkIQ state in one SQLite file: people, sessions, workspaces, members, conversations, saved tools, audit.

One process, one file, WAL mode. Every write goes through `tx()`, so a request either fully happens or not at all.
JSON columns hold the flexible parts (a workspace's discovered schema, an answer's rows) so the schema stays small.
"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (id TEXT PRIMARY KEY, email TEXT UNIQUE NOT NULL, name TEXT NOT NULL,
  password TEXT NOT NULL, created REAL NOT NULL);
CREATE TABLE IF NOT EXISTS sessions (hash TEXT PRIMARY KEY, user_id TEXT NOT NULL, kind TEXT NOT NULL,
  label TEXT, created REAL NOT NULL, expires REAL, revoked INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS workspaces (id TEXT PRIMARY KEY, label TEXT NOT NULL, kind TEXT NOT NULL,
  url TEXT, owner TEXT NOT NULL, meta TEXT NOT NULL, created REAL NOT NULL, removed INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS members (workspace TEXT NOT NULL, email TEXT NOT NULL, role TEXT NOT NULL,
  invited_by TEXT, created REAL NOT NULL, PRIMARY KEY (workspace, email));
CREATE TABLE IF NOT EXISTS conversations (id TEXT PRIMARY KEY, user_id TEXT NOT NULL, workspace TEXT NOT NULL,
  title TEXT NOT NULL, pinned INTEGER DEFAULT 0, created REAL NOT NULL, updated REAL NOT NULL);
CREATE TABLE IF NOT EXISTS turns (id TEXT PRIMARY KEY, conversation TEXT NOT NULL, question TEXT NOT NULL,
  response TEXT NOT NULL, created REAL NOT NULL);
CREATE INDEX IF NOT EXISTS turns_by_conv ON turns (conversation, created);
CREATE TABLE IF NOT EXISTS saved_tools (workspace TEXT NOT NULL, slug TEXT NOT NULL, name TEXT NOT NULL,
  question TEXT NOT NULL, plan TEXT NOT NULL, created_by TEXT NOT NULL, created REAL NOT NULL,
  PRIMARY KEY (workspace, slug));
CREATE TABLE IF NOT EXISTS records (kind TEXT NOT NULL, id TEXT NOT NULL, data TEXT NOT NULL, updated REAL NOT NULL,
  PRIMARY KEY (kind, id));
CREATE TABLE IF NOT EXISTS plan_memory (id INTEGER PRIMARY KEY AUTOINCREMENT, ws TEXT NOT NULL, schema_key TEXT NOT NULL,
  question TEXT NOT NULL, signature TEXT NOT NULL, vec BLOB NOT NULL, plan TEXT NOT NULL, verified INTEGER DEFAULT 0,
  source TEXT, uses INTEGER DEFAULT 1, updated REAL NOT NULL);
CREATE INDEX IF NOT EXISTS plan_memory_ws ON plan_memory (ws, schema_key);
CREATE TABLE IF NOT EXISTS vectors (ws TEXT NOT NULL, tbl TEXT NOT NULL, row_key TEXT NOT NULL, text_hash TEXT NOT NULL,
  text TEXT NOT NULL, ref TEXT NOT NULL, dense BLOB NOT NULL, sparse TEXT, model TEXT NOT NULL, PRIMARY KEY (ws, tbl, row_key));
CREATE TABLE IF NOT EXISTS sie_calls (id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT, ms REAL, created REAL);
CREATE TABLE IF NOT EXISTS audit (seq INTEGER PRIMARY KEY AUTOINCREMENT, workspace TEXT, actor TEXT, action TEXT NOT NULL,
  outcome TEXT NOT NULL, detail TEXT, created REAL NOT NULL);
CREATE INDEX IF NOT EXISTS audit_by_ws ON audit (workspace, seq);
"""


# Numbered schema changes, applied once each in order (PRAGMA user_version records how many ran).
MIGRATIONS = [
    # 1: invitations are accepted with a one-time code, not claimed by whoever signs up with the email first.
    #    Rows of people who never signed up become pending (the owner re-sends a link).
    """ALTER TABLE members ADD COLUMN status TEXT NOT NULL DEFAULT 'active';
       ALTER TABLE members ADD COLUMN code TEXT;
       UPDATE members SET status='pending' WHERE email NOT IN (SELECT email FROM users);""",
    # 2: remembered question vectors say which embedding model made them, so switching models (local <-> SIE Cloud)
    #    never compares vectors of two models. Older rows have no model and are re-encoded when next read.
    """ALTER TABLE plan_memory ADD COLUMN model TEXT;""",
    # 3: row rules per member (F20): JSON list of {table, column, values}; NULL means every row.
    """ALTER TABLE members ADD COLUMN scope TEXT;""",
    # 4: alliances (F25). Organizations (companies) with members and org roles; a person is active in one org at most.
    #    An org owns sources (org_sources; workspaces keep their per-person owner too). Alliances are groups of orgs;
    #    another org joins only through a one-time link accepted by its admin's email. A share is a sharing agreement
    #    on one source with the alliance (target_org NULL) or one org in it: rules JSON {tables, columns, rows,
    #    aggregate_only, k}, optional expiry. org_costs: SIE calls and credits per requesting org, feature and source.
    """CREATE TABLE IF NOT EXISTS orgs (id TEXT PRIMARY KEY, name TEXT NOT NULL UNIQUE COLLATE NOCASE, created_by TEXT NOT NULL,
         created REAL NOT NULL);
       CREATE TABLE IF NOT EXISTS org_members (org TEXT NOT NULL, email TEXT NOT NULL, role TEXT NOT NULL,
         status TEXT NOT NULL DEFAULT 'pending', code TEXT, invited_by TEXT, created REAL NOT NULL, PRIMARY KEY (org, email));
       CREATE UNIQUE INDEX IF NOT EXISTS org_members_one_org ON org_members (email) WHERE status='active';
       CREATE TABLE IF NOT EXISTS org_sources (workspace TEXT PRIMARY KEY, org TEXT NOT NULL, added_by TEXT, created REAL NOT NULL);
       CREATE TABLE IF NOT EXISTS alliances (id TEXT PRIMARY KEY, name TEXT NOT NULL, created_by_org TEXT NOT NULL,
         created REAL NOT NULL);
       CREATE TABLE IF NOT EXISTS alliance_orgs (alliance TEXT NOT NULL, org TEXT NOT NULL, joined REAL NOT NULL,
         PRIMARY KEY (alliance, org));
       CREATE TABLE IF NOT EXISTS alliance_invites (alliance TEXT NOT NULL, email TEXT NOT NULL, code TEXT NOT NULL,
         invited_by TEXT, created REAL NOT NULL, PRIMARY KEY (alliance, email));
       CREATE TABLE IF NOT EXISTS shares (id TEXT PRIMARY KEY, workspace TEXT NOT NULL, org TEXT NOT NULL, alliance TEXT NOT NULL,
         target_org TEXT, rules TEXT NOT NULL, expires REAL, created_by TEXT, created REAL NOT NULL, revoked INTEGER DEFAULT 0);
       CREATE INDEX IF NOT EXISTS shares_by_alliance ON shares (alliance, revoked);
       CREATE TABLE IF NOT EXISTS org_costs (org TEXT NOT NULL, workspace TEXT NOT NULL DEFAULT '', feature TEXT NOT NULL,
         calls INTEGER NOT NULL DEFAULT 0, credits REAL NOT NULL DEFAULT 0, PRIMARY KEY (org, workspace, feature));""",
    # 5: LinkIQ adapts to each source (F27). Learned phrasings say who taught them and when they were last reused;
    #    a business glossary per workspace (validated plan fragments); the latest self-test report per workspace.
    """ALTER TABLE plan_memory ADD COLUMN learned_by TEXT;
       ALTER TABLE plan_memory ADD COLUMN reused INTEGER NOT NULL DEFAULT 0;
       ALTER TABLE plan_memory ADD COLUMN last_used REAL;
       CREATE TABLE IF NOT EXISTS glossary (ws TEXT NOT NULL, term TEXT NOT NULL, kind TEXT NOT NULL,
         definition TEXT NOT NULL, aliases TEXT NOT NULL DEFAULT '[]', note TEXT, active INTEGER NOT NULL DEFAULT 1,
         source TEXT NOT NULL, created_by TEXT, updated REAL NOT NULL, PRIMARY KEY (ws, term));
       CREATE TABLE IF NOT EXISTS selftest (ws TEXT PRIMARY KEY, state TEXT NOT NULL, report TEXT NOT NULL,
         updated REAL NOT NULL);""",
    # 6: joining alliances and orgs without email invitations (F25). Join keys: shown once, stored as SHA-256, with an
    #    expiry, a use limit and an optional email domain; revocable; every use in key_uses. org_domains: an org's
    #    verified email domains (registered by an alliance admin, or by the operator) and its join policy (off |
    #    pending: an org admin approves | auto). `managed` marks rows the operator's config file declares (read-only
    #    in the app).
    """ALTER TABLE orgs ADD COLUMN managed INTEGER NOT NULL DEFAULT 0;
       ALTER TABLE org_members ADD COLUMN managed INTEGER NOT NULL DEFAULT 0;
       ALTER TABLE alliances ADD COLUMN managed INTEGER NOT NULL DEFAULT 0;
       ALTER TABLE alliance_orgs ADD COLUMN managed INTEGER NOT NULL DEFAULT 0;
       CREATE TABLE IF NOT EXISTS join_keys (id TEXT PRIMARY KEY, hash TEXT NOT NULL UNIQUE, kind TEXT NOT NULL,
         org TEXT NOT NULL, alliance TEXT, label TEXT, domain TEXT, max_uses INTEGER NOT NULL, uses INTEGER NOT NULL DEFAULT 0,
         expires REAL NOT NULL, revoked INTEGER NOT NULL DEFAULT 0, created_by TEXT, created REAL NOT NULL);
       CREATE TABLE IF NOT EXISTS key_uses (seq INTEGER PRIMARY KEY AUTOINCREMENT, key TEXT NOT NULL, email TEXT NOT NULL,
         org TEXT, outcome TEXT NOT NULL, created REAL NOT NULL);
       CREATE TABLE IF NOT EXISTS org_domains (domain TEXT PRIMARY KEY, org TEXT NOT NULL, alliance TEXT,
         join_policy TEXT NOT NULL DEFAULT 'pending', managed INTEGER NOT NULL DEFAULT 0, added_by TEXT, created REAL NOT NULL);""",
    # 7: corrections (F29). "Wrong, because …" -> a proposed fix (tool/inputs/defaults/fields, or a plan), its tests and
    #    its decision; applied fixes are versions that can be rolled back (`previous` holds what they replaced).
    #    test_cases: calls recorded when a system was connected, plus every applied fix; a new fix must keep passing them.
    """CREATE TABLE IF NOT EXISTS corrections (id TEXT PRIMARY KEY, ws TEXT NOT NULL, kind TEXT NOT NULL, subject TEXT,
         question TEXT, reason TEXT NOT NULL, expected TEXT, before TEXT, proposal TEXT, tests TEXT, status TEXT NOT NULL,
         version INTEGER, previous TEXT, created_by TEXT NOT NULL, created REAL NOT NULL, decided_by TEXT, decided REAL);
       CREATE INDEX IF NOT EXISTS corrections_by_ws ON corrections (ws, created);
       CREATE TABLE IF NOT EXISTS test_cases (id TEXT PRIMARY KEY, ws TEXT NOT NULL, tool TEXT, question TEXT,
         arguments TEXT NOT NULL, expect TEXT NOT NULL, source TEXT NOT NULL, created REAL NOT NULL);
       CREATE INDEX IF NOT EXISTS test_cases_by_ws ON test_cases (ws, tool);""",
    # 8: each distinct text is embedded once (cost and size). Search vectors depend only on the text and the model, so
    #    rows of every workspace with the same text share one row of `embeddings` (the one with sparse vectors first);
    #    `vectors` keeps which rows a workspace has. On the dev store: 566,975 rows held 17,679 distinct texts.
    """CREATE TABLE IF NOT EXISTS embeddings (text_hash TEXT NOT NULL, model TEXT NOT NULL, text TEXT NOT NULL,
         dense BLOB NOT NULL, sparse TEXT, PRIMARY KEY (text_hash, model));
       INSERT OR IGNORE INTO embeddings SELECT text_hash, model, text, dense, sparse FROM vectors ORDER BY sparse IS NULL;
       CREATE TABLE vectors_new (ws TEXT NOT NULL, tbl TEXT NOT NULL, row_key TEXT NOT NULL, text_hash TEXT NOT NULL,
         ref TEXT NOT NULL, model TEXT NOT NULL, PRIMARY KEY (ws, tbl, row_key));
       INSERT INTO vectors_new SELECT ws, tbl, row_key, text_hash, ref, model FROM vectors;
       DROP TABLE vectors;
       ALTER TABLE vectors_new RENAME TO vectors;
       CREATE INDEX IF NOT EXISTS vectors_by_text ON vectors (text_hash, model);""",
    # 9: the shared knowledge base's notes (F30), and findings: the results of a demo or check run, kept in the app so
    #    they can be shown from it (every question, its answer, the SQL or call, the checks and what they cost).
    """CREATE TABLE IF NOT EXISTS knowledge_notes (id TEXT PRIMARY KEY, user_id TEXT NOT NULL, ws TEXT NOT NULL,
         tbl TEXT, col TEXT, text TEXT NOT NULL, created REAL NOT NULL);
       CREATE INDEX IF NOT EXISTS knowledge_notes_ws ON knowledge_notes (ws);
       CREATE TABLE IF NOT EXISTS findings (id TEXT PRIMARY KEY, user_id TEXT NOT NULL, title TEXT NOT NULL,
         created REAL NOT NULL, summary TEXT NOT NULL, items TEXT NOT NULL);""",
    # 10: WhatsApp (F33). A number is bound to one person only after it sends a one-time code that person made in the
    #     app (only the code's SHA-256 is stored, with an expiry). wa_seen: message ids already handled (Meta retries).
    """CREATE TABLE IF NOT EXISTS wa_links (phone TEXT PRIMARY KEY, user_id TEXT NOT NULL, created REAL NOT NULL);
       CREATE TABLE IF NOT EXISTS wa_codes (hash TEXT PRIMARY KEY, user_id TEXT NOT NULL UNIQUE, expires REAL NOT NULL);
       CREATE TABLE IF NOT EXISTS wa_seen (id TEXT PRIMARY KEY, created REAL NOT NULL);""",
    # 11: approval inbox (F35). A data-changing tool call someone can't approve becomes a pending action: the tool and
    #     arguments frozen as they will run, who asked and from where, an expiry; an owner approves (runs it once) or
    #     rejects it. status: pending | approved | rejected | expired | failed.
    """CREATE TABLE IF NOT EXISTS pending_actions (id TEXT PRIMARY KEY, ws TEXT NOT NULL, tool TEXT NOT NULL,
         title TEXT NOT NULL, arguments TEXT NOT NULL, grounded TEXT NOT NULL DEFAULT '[]', question TEXT,
         asked_by TEXT NOT NULL, via TEXT NOT NULL, status TEXT NOT NULL, reason TEXT, result TEXT, error TEXT,
         created REAL NOT NULL, expires REAL NOT NULL, decided_by TEXT, decided REAL);
       CREATE INDEX IF NOT EXISTS pending_actions_by_ws ON pending_actions (ws, status);
       CREATE INDEX IF NOT EXISTS pending_actions_by_asker ON pending_actions (asked_by, created);""",
    # 12: watches (F34). A saved tool (`tool`, its slug, read at run time) or a stored plan, run on a schedule as its
    #     owner's current self; `ref` is JSON {value, digest} at the baseline or last alert, `firing` whether an
    #     above/below condition already alerted. watch_runs: one row per run (ok | alert | paused | error).
    """CREATE TABLE IF NOT EXISTS watches (id TEXT PRIMARY KEY, user_id TEXT NOT NULL, ws TEXT NOT NULL, name TEXT NOT NULL,
         tool TEXT, plan TEXT, schedule TEXT NOT NULL, condition TEXT NOT NULL, threshold REAL, webhook TEXT,
         whatsapp INTEGER NOT NULL DEFAULT 0, active INTEGER NOT NULL DEFAULT 1, reason TEXT, ref TEXT,
         firing INTEGER NOT NULL DEFAULT 0, last_value TEXT, last_run REAL, next_run REAL NOT NULL, created REAL NOT NULL);
       CREATE INDEX IF NOT EXISTS watches_due ON watches (active, next_run);
       CREATE TABLE IF NOT EXISTS watch_runs (seq INTEGER PRIMARY KEY AUTOINCREMENT, watch TEXT NOT NULL, created REAL NOT NULL,
         status TEXT NOT NULL, value TEXT, message TEXT);
       CREATE INDEX IF NOT EXISTS watch_runs_by_watch ON watch_runs (watch, seq);""",
    # 13: Slack (F39), as F33's tables: `user` is "<team id>:<user id>", bound only by a one-time code sent in a DM;
    #     slack_seen: event ids already handled (Slack retries).
    """CREATE TABLE IF NOT EXISTS slack_links (user TEXT PRIMARY KEY, user_id TEXT NOT NULL, created REAL NOT NULL);
       CREATE TABLE IF NOT EXISTS slack_codes (hash TEXT PRIMARY KEY, user_id TEXT NOT NULL UNIQUE, expires REAL NOT NULL);
       CREATE TABLE IF NOT EXISTS slack_seen (id TEXT PRIMARY KEY, created REAL NOT NULL);""",
    # 14: budgets (F37). A daily SIE credit cap per scope (`ws:<id>`, `member:<ws>:<email>`, `org:<id>`); budget_spend:
    #     credits per UTC day and scope, `alerted` the highest alert sent that day (0, 80 or 100).
    """CREATE TABLE IF NOT EXISTS budgets (scope TEXT PRIMARY KEY, cap REAL NOT NULL, set_by TEXT, updated REAL NOT NULL);
       CREATE TABLE IF NOT EXISTS budget_spend (day TEXT NOT NULL, scope TEXT NOT NULL, credits REAL NOT NULL DEFAULT 0,
         alerted INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (day, scope));""",
    # 15: decision records (F38). One per answer, refusal, ask-back, tool call, approval decision and watch alert:
    #     `record` is its canonical JSON (no rows, no personal or masked values), chained per workspace by
    #     hash = SHA-256(prev + record); ws '' holds records that named no single source.
    """CREATE TABLE IF NOT EXISTS decisions (seq INTEGER PRIMARY KEY AUTOINCREMENT, ws TEXT NOT NULL, created REAL NOT NULL,
         record TEXT NOT NULL, prev TEXT NOT NULL, hash TEXT NOT NULL);
       CREATE INDEX IF NOT EXISTS decisions_by_ws ON decisions (ws, seq);""",
    # 16: column labels (F40). One job per (ws, table, column): the label set, threshold, progress and the model used;
    #     rows labelled so far are staged in the datasets database (`_linkiq_labels.job_<id>`), so a job resumes.
    """CREATE TABLE IF NOT EXISTS label_jobs (id TEXT PRIMARY KEY, ws TEXT NOT NULL, tbl TEXT NOT NULL, col TEXT NOT NULL,
         labels TEXT NOT NULL, threshold REAL NOT NULL, state TEXT NOT NULL, done INTEGER NOT NULL DEFAULT 0,
         labelled INTEGER NOT NULL DEFAULT 0, total INTEGER NOT NULL DEFAULT 0, model TEXT, note TEXT, trace TEXT,
         created_by TEXT NOT NULL, created REAL NOT NULL, updated REAL NOT NULL, UNIQUE (ws, tbl, col));""",
    # 17: a chat's open conversation (F47): follow-ups and summaries keep working across restarts until the person ends it
    #     or it has been idle for Channel.IDLE seconds.
    """CREATE TABLE IF NOT EXISTS wa_convs (chat TEXT PRIMARY KEY, conversation TEXT NOT NULL, updated REAL NOT NULL);
       CREATE TABLE IF NOT EXISTS slack_convs (chat TEXT PRIMARY KEY, conversation TEXT NOT NULL, updated REAL NOT NULL);""",
]


class Store:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._local = threading.local()
        self._write_lock = threading.Lock()
        self._conn().executescript(SCHEMA)  # executescript manages its own transaction
        self._migrate()

    def _migrate(self) -> None:
        conn = self._conn()
        done = conn.execute("PRAGMA user_version").fetchone()[0]
        for n, script in enumerate(MIGRATIONS[done:], start=done + 1):
            with self._write_lock:
                try:
                    conn.executescript(f"BEGIN IMMEDIATE; {script} PRAGMA user_version = {n}; COMMIT;")
                except sqlite3.Error:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK")
                    raise

    def _conn(self) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(self.path, timeout=30, isolation_level=None, check_same_thread=False)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA foreign_keys=ON")
            self._local.conn = conn
        return conn

    @contextmanager
    def tx(self):
        """A write transaction. Writers are serialised in-process; readers never block."""
        conn = self._conn()
        with self._write_lock:
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise

    def all(self, sql: str, args=()) -> list[dict]:
        return [dict(r) for r in self._conn().execute(sql, args).fetchall()]

    def one(self, sql: str, args=()) -> dict | None:
        row = self._conn().execute(sql, args).fetchone()
        return dict(row) if row else None

    # Generic JSON records (dataset lineage, build history, ...).
    def put(self, kind: str, id: str, data: dict) -> None:
        with self.tx() as db:
            db.execute("INSERT INTO records VALUES (?,?,?,?) ON CONFLICT(kind,id) DO UPDATE SET data=excluded.data,"
                       " updated=excluded.updated", (kind, id, json.dumps(data, default=str), time.time()))

    def get(self, kind: str, id: str) -> dict | None:
        row = self.one("SELECT data FROM records WHERE kind=? AND id=?", (kind, id))
        return json.loads(row["data"]) if row else None

    def list(self, kind: str) -> list[tuple[str, dict]]:
        return [(r["id"], json.loads(r["data"])) for r in self.all("SELECT id, data FROM records WHERE kind=? ORDER BY updated DESC", (kind,))]

    def audit(self, workspace: str | None, actor: str | None, action: str, outcome: str = "ok", **detail) -> None:
        with self.tx() as db:
            db.execute("INSERT INTO audit (workspace, actor, action, outcome, detail, created) VALUES (?,?,?,?,?,?)",
                       (workspace, actor, action, outcome, json.dumps(detail, default=str)[:4000], time.time()))
