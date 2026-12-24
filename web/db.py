"""
The dashboard's Postgres tables, in their own schema (EVAL_DB_SCHEMA, default
evaluate_pr), created on first use.

Every statement and transaction here is safe to run twice, so a connection that
dropped (a database waking up, a network blip) is retried once on a fresh one.

The database is far away: every trip takes 80 ms. A single statement is one trip,
a transaction is two more than it has statements.
"""
import os
import threading

_pool = None
_ready = False
_lock = threading.Lock()

_DDL = [
    # People who have added a token. Someone signed in without one is only in `sessions`.
    """CREATE TABLE IF NOT EXISTS {s}.people (
         github_id bigint PRIMARY KEY,
         login text NOT NULL, name text NOT NULL, avatar text NOT NULL,
         rights_at timestamptz,
         created_at timestamptz NOT NULL DEFAULT now())""",
    # sealed: see crypto.py. problem: why GitHub no longer takes the token.
    """CREATE TABLE IF NOT EXISTS {s}.tokens (
         github_id bigint PRIMARY KEY REFERENCES {s}.people ON DELETE CASCADE,
         sealed bytea NOT NULL, last4 text NOT NULL,
         expires_at timestamptz, problem text,
         added_at timestamptz NOT NULL DEFAULT now())""",
    # Only the hash of a session id is stored: reading the table signs nobody in.
    """CREATE TABLE IF NOT EXISTS {s}.sessions (
         id_hash bytea PRIMARY KEY,
         github_id bigint NOT NULL,
         login text NOT NULL, name text NOT NULL, avatar text NOT NULL,
         expires_at timestamptz NOT NULL)""",
    # What each person's token reaches, as GitHub last said.
    """CREATE TABLE IF NOT EXISTS {s}.repo_rights (
         github_id bigint NOT NULL REFERENCES {s}.people ON DELETE CASCADE,
         repo text NOT NULL, permission text NOT NULL, archived boolean NOT NULL,
         PRIMARY KEY (github_id, repo))""",
    # Approvals and merges made here. Not tied to people: removing a token must not rewrite history.
    # done: GitHub confirmed it. despite: the warnings the person saw and went ahead with.
    """CREATE TABLE IF NOT EXISTS {s}.actions (
         id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
         github_id bigint NOT NULL, login text NOT NULL, name text NOT NULL,
         kind text NOT NULL CHECK (kind IN ('approve', 'merge')),
         repo text NOT NULL, number integer NOT NULL, title text NOT NULL,
         base text NOT NULL, sha text NOT NULL,
         own_code boolean NOT NULL, despite text[] NOT NULL,
         at timestamptz NOT NULL DEFAULT now(), done boolean NOT NULL DEFAULT false)""",
    """ALTER TABLE {s}.actions ADD COLUMN IF NOT EXISTS
         how text NOT NULL DEFAULT 'click' CHECK (how IN ('click', 'automatic'))""",
    # Since when their approvals, and merges, happen without a click. Null: they don't.
    """ALTER TABLE {s}.people ADD COLUMN IF NOT EXISTS approve_since timestamptz,
                             ADD COLUMN IF NOT EXISTS merge_since timestamptz""",
    # When they last said what they want of that. Null: not yet, so it is on by default, and the page tells them.
    "ALTER TABLE {s}.people ADD COLUMN IF NOT EXISTS chose_at timestamptz",
    # What they have changed about the rules for themselves: see automatic.Rules. The rest is as for everyone.
    "ALTER TABLE {s}.people ADD COLUMN IF NOT EXISTS rules jsonb NOT NULL DEFAULT '{{}}'",
    # Whoever had added a token before it was on by default. In all others, one of the two is set.
    """UPDATE {s}.people SET approve_since = now(), merge_since = now()
       WHERE approve_since IS NULL AND chose_at IS NULL""",
    # The bot's latest reply under a PR link in Slack: which message has the link, and which one is the reply.
    """CREATE TABLE IF NOT EXISTS {s}.answers (
         posted text NOT NULL, repo text NOT NULL, number int NOT NULL,
         sign text NOT NULL, text text NOT NULL, reply text NOT NULL,
         PRIMARY KEY (posted, repo, number))""",
]


def schema_name():
    return os.environ.get("EVAL_DB_SCHEMA") or "evaluate_pr"


def _sql(text):
    """SQL with {s} replaced by the quoted schema name."""
    from psycopg import sql
    return sql.SQL(text).format(s=sql.Identifier(schema_name()))


def _get_pool():
    global _pool
    with _lock:
        if _pool is None:
            from psycopg_pool import ConnectionPool
            # Idle connections close after a minute, so the database can sleep.
            # A transaction-mode pooler in between means no prepared statements.
            _pool = ConnectionPool(
                os.environ["DATABASE_URL"], min_size=0, max_size=20, max_idle=60,
                timeout=15, open=True, name="evaluate-pr", num_workers=6,       # so many can be opened at once
                kwargs={"autocommit": True, "prepare_threshold": None,
                        "connect_timeout": 10, "application_name": "evaluate-pr"})
        return _pool


def _ensure_schema(conn):
    global _ready
    if _ready:
        return
    with _lock:             # concurrent CREATE TABLE IF NOT EXISTS can still collide
        if _ready:
            return
        if not conn.execute("SELECT 1 FROM pg_namespace WHERE nspname = %s",
                            (schema_name(),)).fetchone():
            conn.execute(_sql("CREATE SCHEMA {s}"))
        conn.execute(_sql(";\n".join(_DDL)))         # all in one trip, and all or nothing
        _ready = True


class Tx:
    """Statements inside one transaction."""

    def __init__(self, conn):
        self._conn = conn

    def run(self, text, params=None):
        return self._conn.execute(_sql(text), params).rowcount

    def rows(self, text, params=None):
        return self._conn.execute(_sql(text), params).fetchall()


def _connected(work):
    import psycopg
    for attempt in (1, 2):
        try:
            with _get_pool().connection() as conn:
                _ensure_schema(conn)
                return work(conn)
        except psycopg.OperationalError:
            if attempt == 2:
                raise


def tx(work):
    """work(Tx) in one transaction; returns what it returns."""
    def go(conn):
        with conn.transaction():
            return work(Tx(conn))
    return _connected(go)


def run(text, params=None):
    return _connected(lambda conn: Tx(conn).run(text, params))


def rows(text, params=None):
    return _connected(lambda conn: Tx(conn).rows(text, params))


def row(text, params=None):
    found = rows(text, params)
    return found[0] if found else None


def reset_for_tests():
    global _pool, _ready
    if _pool is not None:
        _pool.close()
    _pool, _ready = None, False
