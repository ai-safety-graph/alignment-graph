from __future__ import annotations

import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from slowapi import _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from slowapi.middleware import SlowAPIMiddleware

from .. import config
from ..config import API_CORS_ORIGINS, ENABLE_SEMANTIC_SEARCH
from . import deps
from .deps import PoolTimeout, close_pool, init_pool
from .ratelimit import limiter
from .routes import authors, graph, meta, papers, search, tags

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_pool()
    # Warm the search generator on startup so the first query isn't slow.
    # Only self-hosted deployments enable this: it loads a transformer model.
    if ENABLE_SEMANTIC_SEARCH:
        try:
            from .routes.search import _get_generator
            _get_generator()
        except Exception:
            pass  # model load is optional at startup; will load on first request
    yield
    close_pool()


app = FastAPI(
    title="AI Safety ArXiv API",
    version="1.0.0",
    description="REST API for the AI Safety ArXiv corpus with semantic search",
    lifespan=lifespan,
)

def _pool_timeout_handler(request: Request, exc: PoolTimeout) -> JSONResponse:
    # Every DB connection stayed busy for API_DB_POOL_TIMEOUT: a transient
    # overload, so tell the client to retry rather than returning a 500.
    return JSONResponse({"detail": "Server busy, please retry."}, status_code=503, headers={"Retry-After": "1"})


app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)
app.add_exception_handler(PoolTimeout, _pool_timeout_handler)
# Added before CORS so CORS is the outermost middleware (Starlette wraps in
# reverse order) and 429 responses still carry CORS headers -- otherwise the
# browser reports a throttled request as an opaque CORS failure.
app.add_middleware(SlowAPIMiddleware)

app.add_middleware(
    CORSMiddleware,
    allow_origins=API_CORS_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(graph.router)
app.include_router(papers.router)
app.include_router(search.router)
app.include_router(tags.router)
app.include_router(meta.router)
app.include_router(authors.router)


def _db_ok() -> bool:
    """One `SELECT 1` through the API's own pool, so a pass means requests
    can actually reach the database (pool, DSN, pooler, network)."""
    try:
        with deps.borrow_conn(timeout=config.HEALTH_DB_TIMEOUT) as conn:
            conn.execute("SELECT 1").fetchone()
        return True
    except Exception:
        logger.exception("health check: database unreachable")
        return False


@app.get("/health")
@limiter.exempt
def health():
    # Railway's deploy healthcheck and the uptime monitor key on the status
    # code, so a database failure is a 503. The UI reads semantic_search from
    # here too and already treats a failed request as "off". Error details go
    # to the log, never the response.
    db_ok = _db_ok()
    body = {
        "status": "ok" if db_ok else "error",
        "db": "ok" if db_ok else "error",
        "semantic_search": ENABLE_SEMANTIC_SEARCH,
        "release": config.RELEASE,
    }
    return JSONResponse(body, status_code=200 if db_ok else 503)
