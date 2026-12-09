from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any

from .config import DATABASE_URL

if TYPE_CHECKING:
    import numpy as np

# ---------------------------------------------------------------------------
# SQL translation helpers
# ---------------------------------------------------------------------------

def _to_pg_sql(sql: str, params: Any) -> tuple[str, Any]:
    """Translate sqlite3-style SQL to psycopg2 paramstyle."""
    if isinstance(params, dict):
        sql = re.sub(r":(\w+)", r"%(\1)s", sql)
    elif params:
        sql = sql.replace("?", "%s")
    return sql, params


def vector_to_array(vec: Any) -> np.ndarray:
    """Normalize a `papers.embedding` value read via psycopg2 into a float32 array.

    pgvector's psycopg2 caster returns a plain list/ndarray on some versions
    and a `Vector` wrapper (with `.to_numpy()`) on others (>=0.5), depending
    on which pgvector-python release is installed.
    """
    import numpy as np

    if hasattr(vec, "to_numpy"):
        return vec.to_numpy().astype(np.float32)
    return np.array(vec, dtype=np.float32)


# ---------------------------------------------------------------------------
# Cursor wrappers
# ---------------------------------------------------------------------------

class _FakeCursor:
    def fetchone(self): return None
    def fetchall(self): return []
    def __iter__(self): return iter([])
    @property
    def description(self): return None
    @property
    def rowcount(self): return 0


class _PgCursor:
    """Wraps a psycopg2 DictCursor to handle BEGIN/COMMIT and ? params."""

    def __init__(self, cur, conn_ref: PgConnection):
        self._cur = cur
        self._conn = conn_ref

    def execute(self, sql: str, params=None):
        norm = sql.strip().upper()
        if norm in ("BEGIN", "BEGIN TRANSACTION"):
            return self
        if norm == "COMMIT":
            self._conn.commit()
            return self
        if norm == "ROLLBACK":
            self._conn.rollback()
            return self
        sql, params = _to_pg_sql(sql, params)
        self._cur.execute(sql, params)
        return self

    def executemany(self, sql: str, seq):
        sql, _ = _to_pg_sql(sql, ())
        for p in seq:
            self._cur.execute(sql, p)

    def fetchone(self):
        return self._cur.fetchone()

    def fetchall(self):
        return self._cur.fetchall()

    def __iter__(self):
        return iter(self._cur)

    @property
    def description(self):
        return self._cur.description

    @property
    def rowcount(self):
        return self._cur.rowcount


# ---------------------------------------------------------------------------
# Connection wrapper
# ---------------------------------------------------------------------------

class PgConnection:
    """Wraps a psycopg2 connection with a sqlite3-compatible interface.

    Uses DictCursor so rows support both row["col"] and row[0] access.
    """

    def __init__(self, dsn: str):
        import psycopg2
        import psycopg2.extras
        self._dsn = dsn
        self._conn = psycopg2.connect(dsn, cursor_factory=psycopg2.extras.DictCursor)
        self._conn.autocommit = False
        self.try_register_vector()

    def reconnect(self) -> None:
        """Replace a dead underlying connection with a fresh one to the same
        DSN. Any uncommitted work on the old connection is lost. Only for
        connections opened via `connect()`/`PgConnection(dsn)`, not pooled
        ones wrapped with `from_raw` (the pool owns those)."""
        import psycopg2
        import psycopg2.extras
        if getattr(self, "_dsn", None) is None:
            raise RuntimeError("cannot reconnect a connection wrapped via from_raw")
        try:
            self._conn.close()
        except Exception:
            pass
        self._conn = psycopg2.connect(self._dsn, cursor_factory=psycopg2.extras.DictCursor)
        self._conn.autocommit = False
        self.try_register_vector()

    @classmethod
    def from_raw(cls, conn) -> PgConnection:
        """Wrap an already-open, already-configured psycopg2 connection.

        Used by the API's connection pool: the pool owns connect() and
        register_vector() calls (done once per physical connection), so
        borrowing one for a request should skip both instead of redoing
        them on every request.
        """
        self = cls.__new__(cls)
        self._conn = conn
        return self

    def try_register_vector(self) -> bool:
        """Register pgvector's type adapter on this connection, if available.

        No-ops if pgvector isn't installed, or if the `vector` extension
        hasn't been created in the database yet (e.g. before init_db() has
        run its schema on a fresh database) -- callers that bootstrap a new
        database should call this again after CREATE EXTENSION succeeds.
        """
        try:
            from pgvector.psycopg2 import register_vector
            register_vector(self._conn)
            return True
        except ImportError:
            return False
        except Exception:
            self._conn.rollback()
            return False

    def execute(self, sql: str, params=None):
        norm = sql.strip().upper()
        if norm in ("BEGIN", "BEGIN TRANSACTION"):
            return _FakeCursor()
        if norm == "COMMIT":
            self._conn.commit()
            return _FakeCursor()
        if norm == "ROLLBACK":
            self._conn.rollback()
            return _FakeCursor()
        sql, params = _to_pg_sql(sql, params)
        cur = self._conn.cursor()
        cur.execute(sql, params)
        return cur

    def cursor(self):
        import psycopg2.extras
        raw = self._conn.cursor(cursor_factory=psycopg2.extras.DictCursor)
        return _PgCursor(raw, self)

    def raw_cursor(self):
        """Return the underlying psycopg2 cursor, unwrapped.

        Needed for psycopg2.extras.execute_values(), which requires a real
        cursor (it calls .mogrify() internally) rather than the ?/:name-
        translating _PgCursor wrapper.
        """
        import psycopg2.extras
        return self._conn.cursor(cursor_factory=psycopg2.extras.DictCursor)

    def commit(self):
        self._conn.commit()

    def rollback(self):
        self._conn.rollback()

    def close(self):
        self._conn.close()

    # no-op — PgConnection always uses DictCursor
    @property
    def row_factory(self):
        return None

    @row_factory.setter
    def row_factory(self, value):
        pass


# ---------------------------------------------------------------------------
# Schema
# ---------------------------------------------------------------------------

# NOTE: the legacy `paper_tags` table (zero-shot tagging, superseded by
# llm_relevant/llm_tags on `papers`) has been dropped; see
# migrations/drop_paper_tags.sql.

# Title + abstract as one string, for graph-recipe keyword filters
# (api/recipe.py). Queries must use this exact expression to hit
# idx_papers_text_trgm.
PAPER_TEXT_EXPR = "(coalesce(title, '') || ' ' || coalesce(summary, ''))"

_PG_SCHEMA = [
    "CREATE EXTENSION IF NOT EXISTS vector",
    # Trigram indexes for the recipe keyword/author regex filters.
    "CREATE EXTENSION IF NOT EXISTS pg_trgm",
    """
    CREATE TABLE IF NOT EXISTS papers_raw (
        id TEXT PRIMARY KEY,
        title TEXT, authors TEXT, published TEXT, summary TEXT, link TEXT,
        categories TEXT, updated TEXT, pdf_url TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS papers (
        id TEXT PRIMARY KEY REFERENCES papers_raw(id) ON DELETE CASCADE,
        title TEXT, authors TEXT, published TEXT, summary TEXT, link TEXT,
        ai_regex_hit INTEGER, ai_sem_sim REAL, ai_stage2_keep BOOLEAN,
        ai_stage2_reason TEXT, domain_tag TEXT,
        graph_x REAL, graph_y REAL,
        embedding vector(768)
    )
    """,
    # Precomputed SPECTER2 nearest neighbours per llm_relevant paper, written
    # by the compute-related stage (related.py) and read by
    # GET /api/papers/related -- a cold HNSW lookup reads hundreds of index
    # pages from disk, this is one row plus a PK lookup per neighbour.
    """
    CREATE TABLE IF NOT EXISTS paper_related (
        paper_id TEXT PRIMARY KEY REFERENCES papers(id) ON DELETE CASCADE,
        neighbor_ids TEXT[] NOT NULL,
        sims REAL[] NOT NULL,
        computed_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_papers_keep ON papers (ai_stage2_keep)",
    "CREATE INDEX IF NOT EXISTS idx_papers_domain ON papers (domain_tag)",
    # Small key/value store for cross-run pipeline bookkeeping (harvest
    # watermark, in-flight OpenAI batch tracking) that used to live in local
    # JSON files under data/ -- unsafe for a cron-triggered service, which
    # gets a fresh container per run with no guaranteed persisted disk. See
    # get_state/set_state below.
    """
    CREATE TABLE IF NOT EXISTS pipeline_state (
        key TEXT PRIMARY KEY,
        value JSONB NOT NULL,
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    # Anonymous search analytics written by the API (api/search_log.py):
    # query text and result count only -- no IPs or user identifiers.
    """
    CREATE TABLE IF NOT EXISTS search_log (
        id BIGSERIAL PRIMARY KEY,
        ts TIMESTAMPTZ NOT NULL DEFAULT now(),
        query TEXT NOT NULL,
        mode TEXT NOT NULL,
        total INTEGER NOT NULL,
        has_filters BOOLEAN NOT NULL DEFAULT FALSE
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_search_log_ts ON search_log (ts)",
]

_PG_VECTOR_INDEX = (
    "CREATE INDEX IF NOT EXISTS idx_papers_embedding_llm ON papers "
    "USING hnsw (embedding vector_cosine_ops) "
    "WHERE llm_relevant = TRUE AND embedding IS NOT NULL"
)

_PG_VECTOR_INDEX_TOPIC = (
    "CREATE INDEX IF NOT EXISTS idx_papers_embedding_topic_llm ON papers "
    "USING hnsw (embedding_topic vector_cosine_ops) "
    "WHERE llm_relevant = TRUE AND embedding_topic IS NOT NULL"
)

# The API gates on llm_relevant / llm_tags (see api/ARCHITECTURE.md). Partial
# HNSW indexes are only used when the query's WHERE implies the index
# predicate, so the old ai_stage2_keep-based ones (idx_papers_embedding,
# idx_papers_embedding_topic) are dead weight once the *_llm ones exist.
_PG_LLM_INDEXES = [
    "CREATE INDEX IF NOT EXISTS idx_papers_llm_relevant ON papers (llm_relevant)",
    "CREATE INDEX IF NOT EXISTS idx_papers_llm_tags ON papers USING gin (llm_tags)",
    # Graph-recipe keyword / author filters (`~*` regexes, api/recipe.py).
    # Without them every such query reads the whole (wide) papers heap.
    "CREATE INDEX IF NOT EXISTS idx_papers_text_trgm ON papers "
    f"USING gin ({PAPER_TEXT_EXPR} gin_trgm_ops) WHERE llm_relevant = TRUE",
    "CREATE INDEX IF NOT EXISTS idx_papers_authors_trgm ON papers "
    "USING gin (authors gin_trgm_ops) WHERE llm_relevant = TRUE",
]
_PG_DROP_LEGACY_VECTOR_INDEXES = [
    "DROP INDEX IF EXISTS idx_papers_embedding",
    "DROP INDEX IF EXISTS idx_papers_embedding_topic",
]


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def connect(db_arg: str | None = None) -> PgConnection:
    """Return a connection to the configured PostgreSQL database.

    Uses DATABASE_URL env var by default; db_arg overrides it when passed
    a Postgres DSN directly.
    """
    dsn = db_arg if (db_arg and db_arg.startswith(("postgresql://", "postgres://"))) \
        else DATABASE_URL
    if not dsn:
        raise RuntimeError(
            "DATABASE_URL is not set. This tool requires PostgreSQL — see .env.example."
        )
    return PgConnection(dsn)


def get_state(conn: PgConnection, key: str, default: Any = None) -> Any:
    """Read one `pipeline_state` value (already JSON-decoded), or `default`
    if `key` has never been set."""
    row = conn.execute("SELECT value FROM pipeline_state WHERE key = ?", (key,)).fetchone()
    return row["value"] if row is not None else default


def set_state(conn: PgConnection, key: str, value: Any) -> None:
    """Upsert one `pipeline_state` value. Commits immediately so the write
    survives even if the caller's transaction later rolls back or the
    process crashes right after -- this is bookkeeping state, not part of
    the atomic unit of work it's recorded alongside."""
    import psycopg2.extras
    conn.execute(
        "INSERT INTO pipeline_state (key, value, updated_at) VALUES (?, ?, now()) "
        "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = now()",
        (key, psycopg2.extras.Json(value)),
    )
    conn.commit()


def init_db(db_arg: str | None = None) -> PgConnection:
    conn = connect(db_arg)
    cur = conn.cursor()
    for stmt in _PG_SCHEMA:
        cur.execute(stmt)
    conn.commit()
    conn.try_register_vector()  # extension now exists; register if __init__ couldn't
    _ensure_columns(conn)  # adds llm_* columns the indexes below depend on
    vector_ok = True
    for stmt in (_PG_VECTOR_INDEX, _PG_VECTOR_INDEX_TOPIC):
        try:
            cur.execute(stmt)
        except Exception:
            vector_ok = False  # index may fail if the embedding col is empty; ok
            conn.rollback()
        conn.commit()
    for stmt in _PG_LLM_INDEXES:
        cur.execute(stmt)
    conn.commit()
    if vector_ok:
        for stmt in _PG_DROP_LEGACY_VECTOR_INDEXES:
            cur.execute(stmt)
        conn.commit()
    try:
        # Partial index (only in-flight rows) backing llm_classify.py's
        # release-on-failure query (`WHERE llm_batch_id = %s`). Without it,
        # that UPDATE was a full sequential scan of `papers` and hit this
        # DB's 2-minute statement_timeout in practice on a ~23k-row match.
        cur.execute(
            "CREATE INDEX IF NOT EXISTS idx_papers_llm_batch_id ON papers (llm_batch_id) "
            "WHERE llm_batch_id IS NOT NULL"
        )
    except Exception:
        pass
    conn.commit()
    # "Work queue" indexes for the incremental stages: each only holds rows
    # still waiting for that stage, so it stays near-empty, and finding them
    # no longer means reading the whole `papers` heap (~2-4s each on prod).
    for stmt in (
        # embed
        "CREATE INDEX IF NOT EXISTS idx_papers_missing_embedding ON papers (id) "
        "WHERE embedding IS NULL",
        # filter (centroid, incremental)
        "CREATE INDEX IF NOT EXISTS idx_papers_unscored ON papers (id) "
        "WHERE ai_sem_sim IS NULL",
        # embed-topic
        "CREATE INDEX IF NOT EXISTS idx_papers_missing_topic ON papers (id) "
        "WHERE llm_relevant AND embedding_topic IS NULL",
        # compute-layout (incremental)
        "CREATE INDEX IF NOT EXISTS idx_papers_unplaced ON papers (id) "
        "WHERE llm_relevant AND graph_x IS NULL",
        # /api/graph/range keyset pages (`ORDER BY published DESC, id DESC`);
        # without it every page sorted all relevant rows.
        "CREATE INDEX IF NOT EXISTS idx_papers_relevant_published ON papers "
        "(published DESC, id DESC) WHERE llm_relevant",
        # Same keyset order for the "peer-reviewed only" filter.
        "CREATE INDEX IF NOT EXISTS idx_papers_reviewed_published ON papers "
        "(published DESC, id DESC) WHERE llm_relevant AND peer_reviewed",
        # venue stage work queue: relevant papers never derived.
        "CREATE INDEX IF NOT EXISTS idx_papers_venue_pending ON papers (id) "
        "WHERE llm_relevant AND venue_derived_at IS NULL",
        # llm-classify work queue (llm_classify._eligibility_clause): kept
        # papers neither classified nor in flight in a batch. Without it the
        # pending count and paged select read the heap of every kept paper
        # (~70k, ~24k pages per query on prod) to find a handful.
        "CREATE INDEX IF NOT EXISTS idx_papers_unclassified ON papers (id) "
        "WHERE ai_stage2_keep AND llm_classified_at IS NULL AND llm_batch_id IS NULL",
        # compute-related's input set (`ORDER BY id`), read every run to check
        # whether anything changed; index-only instead of visiting the heap
        # of every relevant paper (~23k pages on prod).
        "CREATE INDEX IF NOT EXISTS idx_papers_related_input ON papers (id) "
        "WHERE llm_relevant AND embedding IS NOT NULL",
    ):
        cur.execute(stmt)
    conn.commit()
    # Backs stage1's incremental scan (`WHERE harvested_at > watermark`).
    # Rows harvested before this column existed stay NULL; stage1 covers
    # them with a full scan whenever it has no watermark yet. Partial, so
    # those ~1M legacy NULL rows don't bloat the index -- the incremental
    # scan's `harvested_at > ...` predicate never matches NULLs anyway.
    cur.execute("ALTER TABLE papers_raw ALTER COLUMN harvested_at SET DEFAULT now()")
    cur.execute(
        "CREATE INDEX IF NOT EXISTS idx_papers_raw_harvested_at ON papers_raw (harvested_at) "
        "WHERE harvested_at IS NOT NULL"
    )
    conn.commit()
    return conn


def _ensure_columns(conn: PgConnection) -> None:
    _ENSURE = [
        ("papers", "graph_x", "REAL"),
        ("papers", "graph_y", "REAL"),
        ("papers", "embedding_topic", "vector(768)"),
        # LLM classification stage (llm_classify.py) -- combined relevance +
        # taxonomy-tag judgment. This is what the API gates on (llm_relevant)
        # and serves as tags (llm_tags) -- see api/ARCHITECTURE.md.
        ("papers", "llm_relevant", "BOOLEAN"),
        ("papers", "llm_confidence", "REAL"),
        ("papers", "llm_tags", "TEXT[]"),
        ("papers", "llm_reason", "TEXT"),
        ("papers", "llm_model", "TEXT"),
        ("papers", "llm_classified_at", "TIMESTAMPTZ"),
        # llm_classify.PROMPT_SHA of the prompt + schema that made the
        # verdict, so verdicts from different prompt versions can be told
        # apart. NULL for rows classified before it was recorded.
        ("papers", "llm_prompt_sha", "TEXT"),
        # Set while a paper is in flight in a submitted-but-uncollected
        # OpenAI Batch API job (llm_classify.py's submit_batch/collect_batch)
        # so it isn't also picked up by the synchronous path meanwhile.
        ("papers", "llm_batch_id", "TEXT"),
        # When harvest last inserted/updated the row -- lets stage1 scan only
        # rows harvested since its last run (see filters.cmd_stage1). Added
        # without a default on purpose: ADD COLUMN ... DEFAULT now() is
        # volatile and would rewrite the whole ~1M-row table; init_db sets
        # the default separately, which only affects future inserts.
        ("papers_raw", "harvested_at", "TIMESTAMPTZ"),
        # arXiv's own peer-review signals, harvested from the OAI `arXiv`
        # record (oai._oai_parse_record). Raw author-supplied text; the
        # peer-review flag is derived from them later.
        ("papers_raw", "journal_ref", "TEXT"),
        ("papers_raw", "doi", "TEXT"),
        ("papers_raw", "comments", "TEXT"),
        # Peer-review status derived from those fields by the `venue` stage
        # (venue.py). peer_reviewed is NULL when there's no signal either
        # way -- unknown, not "not reviewed". venue_type is conference /
        # workshop / journal / unknown; venue_source says which field decided.
        ("papers", "peer_reviewed", "BOOLEAN"),
        ("papers", "venue", "TEXT"),
        ("papers", "venue_type", "TEXT"),
        ("papers", "venue_source", "TEXT"),
        ("papers", "venue_derived_at", "TIMESTAMPTZ"),
        # Last OpenAlex lookup by the venue-enrich stage (venue.py), which
        # rechecks recent unknown papers since acceptance comes months later.
        ("papers", "openalex_checked_at", "TIMESTAMPTZ"),
    ]
    for table, col, dtype in _ENSURE:
        try:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {col} {dtype}")
        except Exception:
            pass
    conn.commit()
