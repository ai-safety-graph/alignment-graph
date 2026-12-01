# `aisafety_pipeline.api` Architecture

## Purpose

FastAPI backend that serves live data from a PostgreSQL + pgvector database to the React frontend; it is the frontend's only data source.

Requires `DATABASE_URL` env var pointing to a PostgreSQL instance with pgvector (run `aisafety-pipeline init-db`, then the full pipeline, to populate it).

---

## Module Structure

```
src/aisafety_pipeline/api/
  __init__.py
  main.py          # FastAPI app, lifespan, CORS + rate-limit middleware, 429/503 handlers, GET /health
  deps.py          # connection pool (_BoundedPool), init_pool/close_pool, borrow_conn(), get_conn() dependency
  ratelimit.py     # slowapi Limiter + client_ip() key function
  search_log.py    # log_search(): anonymous search analytics (search_log table)
  routes/
    graph.py       # POST /api/graph/subset, GET /api/graph/range
    papers.py      # GET /api/papers, GET /api/papers/related, GET /api/papers/{arxiv_id:path}
    search.py      # POST /api/search
    tags.py        # GET /api/tags
    meta.py        # GET /api/batch/latest, GET /api/batch/coverage
```

---

## Startup / Lifespan

`main.py`'s `lifespan` context manager:

1. Calls `init_pool()`, which raises `RuntimeError` if `DATABASE_URL` is unset — so the app fails at startup rather than per request.
2. If `ENABLE_SEMANTIC_SEARCH` is true, **warms the search embedding generator** (`_get_generator()`) so the first `/api/search` request isn't slowed by model load. Best-effort — failures are swallowed and the model loads lazily on first request instead.
3. Calls `close_pool()` on shutdown.

CORS origins come from `config.API_CORS_ORIGINS`, i.e. the comma-separated `CORS_ORIGINS` env var, defaulting to `https://alignmentgraph.com`, `https://alignment-graph.netlify.app`, `http://localhost:5173` (Vite dev) and `http://localhost:4173` (Vite preview). Credentials, all methods and all headers are allowed.

---

## Rate Limiting

Every route except `/health` is rate-limited per client IP by `slowapi` (`ratelimit.py`, wired in `main.py`):

| Limit | Default | Env var | Routes |
|---|---|---|---|
| Expensive | `30/minute` | `RATE_LIMIT_EXPENSIVE` | `/api/papers/related`, `/api/graph/subset`, `/api/graph/range`, `/api/search` |
| Default | `120/minute` | `RATE_LIMIT_DEFAULT` | everything else |

`RATE_LIMIT_ENABLED=false` turns it off (read once at import; the limit strings themselves are re-read per request). Over-limit requests get slowapi's 429 JSON response (`{"error": "Rate limit exceeded: ..."}`).

- **Client IP**: `client_ip()` uses the *leftmost* `X-Forwarded-For` entry, then the socket peer. Railway's edge (Fastly) overwrites XFF, so the leftmost entry is the real client and can't be spoofed. Do **not** use `X-Real-IP`: on Railway it holds a shared Fastly IP, which puts all users in a few shared buckets. The socket peer is Railway's proxy, so it's only a fallback for local runs. This relies on Railway's overwrite behaviour; behind a proxy that *appends* to XFF instead, the leftmost entry would be spoofable.
- **Single-process assumption**: counters are in process memory. That's accurate while the API runs as one uvicorn process in one replica. If you scale out, pass a Redis `storage_uri` to the `Limiter`, or each replica will enforce its own limit.
- **Middleware order**: `SlowAPIMiddleware` is added before `CORSMiddleware`, so CORS stays outermost and 429s carry CORS headers.
- Routes with a stricter limit use `@limiter.limit(expensive_limit)` and must take a `request: Request` parameter.

---

## Dependency

`deps.py` pools connections rather than opening one per request:
- `init_pool()` / `close_pool()` run in `main.py`'s `lifespan`, creating/closing a `ThreadedConnectionPool` (size from `config.API_DB_POOL_MIN`/`API_DB_POOL_MAX`) once for the process lifetime. `API_DB_POOL_MIN` defaults to `API_DB_POOL_MAX`, so every connection is opened at startup and kept. psycopg2's pool closes any returned connection beyond `minconn` and opens new ones while holding its lock. With `MIN=1`, concurrent requests each opened a fresh TLS connection to Supabase, one at a time (in production: p50 5.2s at 5 concurrent requests vs 0.7s with `MIN=MAX`). Don't lower it. `register_vector` is registered once per physical connection (in the pool's `_connect` override), not per request.
- Pooled connections are in **autocommit** mode (set in `_connect`, before `register_vector`). Every route only reads, so this saves the implicit `BEGIN` and the `ROLLBACK` on release, each a round trip to the database. Each statement commits on its own: a future route that needs several writes to be atomic must open a transaction explicitly.
- The pool is wrapped in `_BoundedPool`, a semaphore sized to `API_DB_POOL_MAX`. psycopg2's `ThreadedConnectionPool` raises `PoolError` immediately when every connection is borrowed, which turned bursts of more than 10 concurrent requests into 500s. With the wrapper, borrowers wait up to `config.API_DB_POOL_TIMEOUT` seconds (default 5). If none frees up they get `PoolTimeout`, which `main.py` maps to a `503` with `Retry-After: 1`.
- `borrow_conn()` (context manager) borrows a connection from the pool, wraps it via `PgConnection.from_raw()`, yields it, then rolls back (a safety net in case a request opened a transaction; with none open psycopg2 skips it without contacting the server) and returns it to the pool in `finally` — it never closes the underlying connection.
- Raises `RuntimeError` if `init_pool()` was never called (e.g. outside the app lifespan).
- Pooled connections use psycopg2's `DictCursor`, so rows support both index and key access (`meta.py` relies on `row["value"]`).

`get_conn()` is the FastAPI dependency wrapper around `borrow_conn()`. Route handlers declare `conn=Depends(get_conn)`.

---

## Search Analytics

`search_log.py` records one `search_log` row per search: normalized query text (whitespace-collapsed, lowercased, max 200 chars), `mode` (`keyword`/`semantic`), result `total`, and `has_filters`. No IPs or user identifiers.

- `GET /api/papers` logs when `q` is set **and `page == 1`** (later pages are infinite scroll of the same query). `POST /api/search` logs every call.
- Routes schedule `log_search` as a `BackgroundTasks` task, so it runs after the response is sent, on its **own** pooled connection via `borrow_conn()`, and commits (a no-op under autocommit, kept so it still works on a non-autocommit connection). It can't reuse the request's connection: in tests that is a shared connection that must never be committed.
- Failures (including `PoolTimeout`) are logged and swallowed. `SEARCH_LOG_ENABLED=false` turns it off.
- Search-as-you-type logs prefixes ("alig", "align"). `scripts/search_report.sql` filters these when reporting.
- The table is created by `init_db()`; `migrations/add_search_log.sql` is for databases created before that (and enables RLS).
- `has_filters` means any of tags/domain/from/to/peer_reviewed/kw/author for keyword searches, and domain or tag for semantic searches.

Frontend product analytics (pageviews, custom events) use Umami Cloud; see `ui/src/lib/analytics.ts`.

---

## Endpoints

All endpoints gate on the LLM classification stage (`llm_classify.py`): a paper is served only if `papers.llm_relevant = TRUE`, and its tags come from `papers.llm_tags` (taxonomy names, LLM order, no scores). `ai_stage2_keep` is not read by the API; the legacy zero-shot tagger and its `paper_tags` table have been removed from the codebase and dropped from the database. Unclassified papers (`llm_relevant IS NULL`) are hidden until classified.

Response items carry no numeric `id` except graph nodes (`/subset`, `/range`); the UI assigns `id` by index for everything else.

Every node-shaped item (graph nodes, `/api/papers` items, related, search, single paper) also carries peer-review status, written by the pipeline's `venue` / `venue-enrich` stages:
- `pr`: `true` only when the paper is known to be peer-reviewed (`peer_reviewed IS TRUE`). Unknown status is served as `false`.
- `vn`: venue display name (e.g. `"ICLR 2026"`, `"NeurIPS 2025 Workshop"`), or `null`.

The `peer_reviewed=true` filter (query param on `/api/papers` and `/api/graph/range`, body field on `/api/search`) keeps only papers known to be reviewed. It is written as a bare `peer_reviewed` predicate so it matches the partial index `idx_papers_reviewed_published`.

### `POST /api/graph/subset`

Returns a compact graph for a specific list of paper IDs. See also `GET /api/graph/range` below; there is no full-graph endpoint.

Request body: `{ ids: string[] }` (1 to `_MAX_SUBSET` = 5000 IDs, sized for a month of relevant papers; otherwise 422). IDs that match no relevant paper are silently dropped; if none match, the response is an empty graph with `bounds: null`.

Response shape: `{ meta, tags, nodes: NodeCompact[], links: LinkCompact[] }`

Implementation:
- Fetches only the requested papers (must be `llm_relevant = TRUE`), newest first
- Builds a `tags` legend (`{tag: {size}}`) from each node's `llm_tags`
- Re-normalises stored `graph_x/y` coordinates to fit the 1000×700 canvas (24 px padding) against the raw bounds of the **whole relevant corpus** (`_corpus_bounds`, same as `/range`), so a saved snapshot of a filter-built graph keeps every node where it was — only when **every** node has stored coords; otherwise all nodes get `x = y = 0` and `meta.coords.method = "none"`
- Assigns each node's numeric `id` by index (`_graph_from_rows`)
- Returns no links (`links: []`); related papers are fetched on demand via `GET /api/papers/related`

`meta` shape: `{ model, embedding_dim, generated_at, neighbors: null, coords: { included, method: "stored-subset" | "none", canvas: {w, h, pad}, bounds }, compact: true }`.

Coordinate fields (used by the UI to align ghost nodes — see `ui/ARCHITECTURE.md`):
- Each node carries both the canvas-normalised `x`/`y` **and** the raw stored `rx`/`ry` (= `graph_x`/`graph_y`, nullable)
- `meta.coords.bounds` carries those corpus raw min/max (`x_min`, `x_max`, `y_min`, `y_max`) when every node has coords, else `null`. This lets the frontend re-apply the graph's normalisation to papers fetched in later calls (search / related), so they land in the same coordinate space rather than each call's own normalisation

### `GET /api/graph/range`

Returns one page of a compact graph (same shape as `/subset`) of the relevant papers matching a set of filters. The UI loads every graph built from filters through it (drafts and saved graphs alike), page by page; a saved graph stores the filter recipe, not the result's IDs. Papers added by hand ("pins") are loaded separately through `/subset`, and papers removed by hand are sent back as `exclude`.

Query params (all optional; with none, every relevant paper matches):
- `tags` — repeatable; papers matching any given tag (`llm_tags && %s`)
- `domain` — repeatable; OR-ed (`domain_tag = ANY(%s)`)
- `from` / `to` (`YYYY-MM-DD`, inclusive). Malformed dates return 422.
- `exclude` — repeatable paper IDs left out of both the page and `meta.total` (at most `_MAX_EXCLUDE` = 500, else 422)
- `peer_reviewed` — `true` keeps only papers known to be peer-reviewed (default `false`, no filtering)
- `kw` — repeatable recipe keyword; papers whose title or abstract contains any of them at a word start (case-insensitive prefix match, so `jailbreak` finds "jailbreaks"; inner whitespace matches line breaks). 3–80 characters each, at most 10, else 422
- `author` — repeatable; papers with any of them as a whole entry of the `", "`-joined `authors` column (case-insensitive, so `Li` doesn't match "Oliver Li" or "Liang"). Up to 80 characters each, at most 10
- `before_date` + `before_id` — keyset cursor: return rows after this one in page order. Pass the previous response's `meta.next` back as-is. Giving only one of them returns 422.

Implementation:
- `published` is TEXT (`YYYY-MM-DD`), so bounds are compared as ISO strings
- Newest first (`ORDER BY published DESC, id DESC`), `_MAX_RANGE` (500) papers per page, backed by the partial index `idx_papers_relevant_published`. Paging is keyset (`(published, id) < (before_date, before_id)`), not offset, so pages don't shift when the pipeline adds newer papers
- `meta.total` is the full match count across every page (a separate `count(*)`), `meta.next` the cursor for the next page (`{before_date, before_id}`, or `null` on the last page; found by fetching one extra row), and `meta.span` the page's `{newest, oldest}` published dates (`null` when empty)
- Coordinates are normalised against the raw bounds of the **whole relevant corpus** (`_corpus_bounds`), not the result's own extent, so a paper lands at the same canvas position whichever filters selected it. `meta.coords.bounds` reports those corpus bounds, so ghost placement (`ghostCoord` in the UI) works unchanged
- Node/legend building is shared with `/subset` (`_graph_from_rows`)

### `GET /api/papers`

Paginated paper listing with server-side filtering.

Query params:
- `page` (default 1, ≥ 1), `limit` (default 50, 1–200)
- `tags` — repeatable; papers matching any given tag are included (`llm_tags && %s`, array overlap)
- `domain` — repeatable; multiple values are OR-ed (`domain_tag = ANY(%s)`)
- `from` / `to` — `published` date bounds (plain strings compared against the TEXT column; not validated, unlike `/range`)
- `q` — keyword substring match on `title`/`authors` (`ILIKE`)
- `peer_reviewed` — `true` keeps only papers known to be peer-reviewed (default `false`)
- `kw` / `author` — the recipe keyword and author facets, exactly as on `/api/graph/range`

`tags`, `domain`, `from`/`to`, `peer_reviewed`, `kw` and `author` are the graph-recipe filters. Both endpoints build that WHERE clause with `recipe.recipe_where()`, so a recipe's graph and its Browse listing always match the same papers: each facet is "any of" within itself, ANDed with the others. `q` is added on top here only. Keywords match `db.PAPER_TEXT_EXPR` (title + abstract) and authors match `authors`, each as one `~*` alternation, so they're served by the partial trigram indexes `idx_papers_text_trgm` / `idx_papers_authors_trgm` (`migrations/add_recipe_trigram_indexes.sql`). `~* ANY(array)` can't use a GIN index, and a keyword with no run of 3 letters or digits has no trigram (pg_trgm ignores punctuation); either one scans the whole papers heap (seconds on prod). Keywords under 3 characters are rejected; longer ones without such a run (`C++`) are allowed and scan, since rejecting them would block real keywords. (`q` scans every row too, though more cheaply: an `ILIKE` over titles and authors rather than a regex over abstracts.) User input is escaped before it goes into the regex.

Ordered by `published DESC, id DESC` (stable across pages), matching the partial index `idx_papers_relevant_published` so the page is read straight off the index. `total` is derived from a short (last) page without a query; otherwise it comes from a separate `COUNT(*)`. Don't fold the count back in as `count(*) OVER ()` — that forces a scan and sort of every matching row per page and drained the production Disk IO budget. Returns: `{ total, page, limit, items }` where items have `aid, t, au, pd, ln, dm, tags, pr, vn` — no `id`, coords or `sm` (summary); fetch a single paper for the summary.

### `GET /api/papers/related`

Related papers for a selected paper, by SPECTER2 similarity. Served from neighbours precomputed by the `compute-related` pipeline stage, with a live pgvector HNSW lookup as fallback. Registered before the catch-all `/{arxiv_id:path}` route.

Query params: `id` (arxiv ID or full URL, required), `limit` (default 10, 1–20)

Implementation:
- Fast path: reads the source's `paper_related` row (top 20 neighbour ids + sims, precomputed), takes the first `limit` + 5 in stored order and joins only those to `papers` by PK (the spare 5 cover neighbours skipped as no longer relevant). Both the source and each neighbour must still be `llm_relevant`, so stale rows never serve reclassified papers. One query, a few ms even when nothing is cached.
- Fallback, when the fast path returns no rows (paper classified since the last `compute-related`, or the table not yet populated): reads the paper's SPECTER2 `embedding` (404 `"Paper not found or has no embedding"` if missing or not relevant), then `WHERE id != <self> AND llm_relevant = TRUE ... ORDER BY embedding <=> %s LIMIT %s` via the partial HNSW index `idx_papers_embedding_llm`. That's ~1 ms when the index is cached, but 0.4–0.9 s cold on the production tier (see `docs/audits/2026-10-15-performance-audit.md`, finding 2), which is why the fast path exists.
- `limit`'s cap of 20 matches `related.RELATED_K`, the neighbours stored per paper. Raise both together.
- No embedding inference at query time

Returns: an array of `{ aid, t, au, pd, ln, dm, tags, pr, vn, sim, rx, ry }` — `sim` is cosine similarity (0–1), `rx`/`ry` the raw stored coords (= `graph_x`/`graph_y`, nullable); no `id`. The UI uses `rx`/`ry` together with the main graph's `meta.coords.bounds` to place related papers as ghost nodes in the correct position.

### `GET /api/papers/{arxiv_id:path}`

Single paper detail. The `:path` type handles both bare IDs (`2503.01694`) and full URLs (`https://arxiv.org/abs/2503.01694`).

Returns `{ aid, t, au, pd, sm, ln, dm, tags, lr, pr, vn }` (`sm` = summary, `lr` = the LLM classifier's one-line relevance reason, `""` if none), or 404 if no such paper.

### `POST /api/search`

Semantic search using pgvector ANN over the BGE topic embeddings (`embedding_topic`).

**Disabled by default**: returns 503 unless `ENABLE_SEMANTIC_SEARCH=true`. It loads a transformer model into the API process, so only self-hosted deployments that install the pipeline extras enable it; the Railway API image doesn't. `GET /health` reports the flag so the UI can hide the semantic toggle.

Request body: `{ query: str (1–1000 chars), limit: int = 20 (max 100), domain?: str, tag?: str, peer_reviewed?: bool = false }` — `domain` is a single exact match on `domain_tag`; `tag` matches via `= ANY(llm_tags)`; `peer_reviewed: true` keeps only known-reviewed papers.

Implementation:
- Embeds `query` with a lazily-initialized `TopicEmbeddingGenerator(batch_size=1)` singleton (`_generator`, model `config.TOPIC_EMB_MODEL` = `BAAI/bge-base-en-v1.5`) via `encode_queries`
- SQL: `SELECT ..., 1 - (embedding_topic <=> %s::vector) AS similarity FROM papers WHERE llm_relevant = TRUE AND embedding_topic IS NOT NULL ... ORDER BY embedding_topic <=> %s::vector LIMIT %s` — served by `idx_papers_embedding_topic_llm`
- Parameters: `[query_vec] + filter_params + [query_vec, limit]` — `query_vec` is passed twice, once for the SELECT similarity value and once for ORDER BY

Returns: `{ query: str, results: [{ aid, t, au, pd, ln, dm, sim, tags, pr, vn }] }` — `sim` is cosine similarity rounded to 4 decimals (nullable); no `id` or coords.

### `GET /api/authors`

Author-name suggestions for the graph-recipe `author` facet: `[{name, n}]`, most papers first (ties by name), counting relevant papers only.

Query params: `q` (required, 3–80 characters), `limit` (default 10, 1–20). `q` matches at the start of any word of a name, with the same escaped prefix rule as recipe keywords (`nan` finds "Neel Nanda" and "Nan Rosemary Ke"). An outer `authors ~*` on the same pattern uses `idx_papers_authors_trgm` to find candidate papers before their author lists are unnested. The 3-character minimum is there because a shorter `q` has no trigram; a longer one with no run of 3 letters or digits (`J. S`, while typing initials) has none either and scans every relevant paper's authors, which is cheap and allowed. Default rate limit (it's index-backed and called while typing).

### `GET /api/tags`

All tag metadata, computed live from `papers.llm_tags` of `llm_relevant` papers with at least one tag (not precomputed), cached in-process for 10 minutes (`_CACHE_TTL_S`) since tags only change on the daily pipeline run. A hit doesn't borrow a pooled connection (`tags_conn`), so it's served even when the pool is saturated. `size` counts every paper holding the tag at any rank; `primary_size` counts only papers where it's the first-listed (i.e. `llm_tags[1]`) tag — used so pie-chart percentages sum to 100% instead of being inflated by multi-tag overlap.

`description` is the tag's entry in `taxonomy.TAXONOMY_DESCRIPTIONS` (the text the LLM classifier is given), or `null` for a tag no longer in the taxonomy; the UI's About page renders it as a glossary.

Returns: `{ [tag]: { size, primary_size, description } }`.

### `GET /api/batch/latest`

The most recent `run-all` that added papers, read from the `latest_batch` key in `pipeline_state` (written by `utils.record_latest_batch`). `added` counts papers newly classified `llm_relevant` during that run; runs that add nothing don't overwrite it. Drives the "+N papers · date" badge in the UI headers.

Returns: `{ date: "YYYY-MM-DD", added: int }`, or `null` before the first such run.

### `GET /api/batch/coverage`

Size and publication-date span of the collection (`llm_relevant` papers only), for the UI's About page.

Returns: `{ total: int, earliest: "YYYY-MM-DD" | null, latest: "YYYY-MM-DD" | null }`.

### `GET /health`

Health check, exempt from rate limiting. Runs `SELECT 1` through the API's own pool (`borrow_conn(timeout=HEALTH_DB_TIMEOUT)`: waits at most 2s for a free pool slot, shorter than the normal `API_DB_POOL_TIMEOUT`), so a pass means requests can reach the database. Connecting and the query itself have no client-side timeout; a host that silently drops packets shows up as the caller's own timeout rather than a 503.

Returns `{ status: "ok" | "error", db: "ok" | "error", semantic_search: bool, release: str | null }` — 200 when the database answers, 503 otherwise (the error is logged, never returned). `release` is `RAILWAY_GIT_COMMIT_SHA` (set by Railway; null locally). Railway's deploy healthcheck and the external uptime monitor key on the status code. The UI's `useCapabilities` reads `semantic_search` from here and treats a failed request as "off".

---

## Running the API

```bash
# Development (with auto-reload)
DATABASE_URL=postgresql://... aisafety-pipeline serve --reload

# Production-like local run
DATABASE_URL=postgresql://... aisafety-pipeline serve --host 0.0.0.0 --port 8000
```

The `serve` command is registered in `utils.py` and delegates to `uvicorn.run("aisafety_pipeline.api.main:app", ...)`; `--host`/`--port` default to `API_HOST`/`API_PORT`. The deployed Railway service doesn't use `serve`: the root `Dockerfile` runs `uvicorn aisafety_pipeline.api.main:app` directly on Railway's `$PORT`, and installs only the base dependencies (no pipeline extras), so `ENABLE_SEMANTIC_SEARCH` must stay off there.

Other env vars read by the API: `CORS_ORIGINS`, `API_DB_POOL_MAX`/`MIN`/`TIMEOUT`, `RATE_LIMIT_*`, `ENABLE_SEMANTIC_SEARCH`, `SEARCH_LOG_ENABLED`, `RAILWAY_GIT_COMMIT_SHA` (see `config.py` and `src/aisafety_pipeline/ARCHITECTURE.md`). Booleans are true only for `1`/`true`/`yes`.

API docs: `http://localhost:8000/docs`

---

## Invariants

- All routes require PostgreSQL — there is no SQLite fallback in the API
- There is no full-graph endpoint; the frontend always works with subsets or paginated paper lists
- Related papers require `embedding` (SPECTER2) and semantic search requires `embedding_topic` (BGE); papers missing the relevant column are excluded
- `GET /api/papers/related` must remain registered before `GET /api/papers/{arxiv_id:path}` in `papers.py` to avoid the catch-all route swallowing it

---

## Safe Edit Zones

Safe:
- Response field additions (additive, backwards compatible)
- Pagination defaults
- Related papers `limit` cap

Be careful around:
- pgvector operator syntax (`<=>` for cosine distance)
- Parameter order in search SQL (`query_vec` used twice)
- Route registration order in `papers.py` (`/related` before `/{arxiv_id:path}`)
- `get_conn()` / the pool in `deps.py` — keep `API_DB_POOL_MIN` = MAX, keep pooled connections in autocommit, and keep the rollback before a connection is returned to the pool
- CORS origins list (`config.py` / `CORS_ORIGINS`; affects which frontends can call the API)
