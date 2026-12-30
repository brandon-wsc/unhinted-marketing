import logging
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from sqlalchemy.exc import SQLAlchemyError

from cmd.api.routes.admin import router as admin_router
from cmd.api.routes.attachments import router as attachments_router
from cmd.api.routes.auth import router as auth_router
from cmd.api.routes.byok import router as byok_router
from cmd.api.routes.companies import router as companies_router
from cmd.api.routes.invites import router as invites_router
from cmd.api.routes.knowledge_sources import (
    oauth_callback_router as knowledge_sources_oauth_callback_router,
)
from cmd.api.routes.knowledge_sources import router as knowledge_sources_router
from cmd.api.routes.mcp import discovery_router as oauth_discovery_router
from cmd.api.routes.mcp import router as mcp_router
from cmd.api.routes.media import router as media_router
from cmd.api.routes.meta import router as meta_router
from cmd.api.routes.oauth import router as oauth_router
from cmd.api.routes.products import router as products_router
from cmd.api.routes.proposals import router as proposals_router
from cmd.api.routes.publish_approvals import router as publish_approvals_router
from cmd.api.routes.questions import router as questions_router
from cmd.api.routes.sessions import router as sessions_router
from cmd.api.routes.setup import router as setup_router
from cmd.api.routes.signals import router as signals_router
from cmd.api.routes.social import oauth_callback_router
from cmd.api.routes.social import router as social_router
from cmd.api.routes.storage import router as storage_router
from internal.auth.rate_limit import assert_jwt_secret_safe
from internal.cache import assert_multi_worker_redis_configured
from internal.config import settings
from internal.llm.keys import assert_byok_encryption_key_safe
from internal.llm.recorder import drain as drain_llm_records
from internal.session.checkpointer import close_postgres_checkpointer, open_postgres_checkpointer
from internal.session.graph import build_session_graph, set_session_graph
from internal.session.guards import SessionGuardError
from internal.session.trace import drain as drain_node_steps


@asynccontextmanager
async def lifespan(app: FastAPI):
    pool, checkpointer = await open_postgres_checkpointer()
    graph = build_session_graph(checkpointer=checkpointer)
    set_session_graph(graph)
    app.state.checkpoint_pool = pool
    app.state.checkpointer = checkpointer
    app.state.session_graph = graph
    from internal.session.semantic_gate import start_semantic_router_warmup

    start_semantic_router_warmup()
    from internal.memory.embeddings import start_product_embedder_warmup

    start_product_embedder_warmup()
    from internal.instance.config import ensure_instance_settings_seeded
    from internal.media.config import ensure_storage_config_seeded
    from internal.media.migrate import resume_open_migration
    from internal.memory.database import open_session

    async with open_session() as db:
        try:
            await ensure_instance_settings_seeded(db)
        except Exception:
            # audit-allow(ERR-03): startup seeding/migration is best-effort —
            # the three handlers here log and continue so optional init work
            # cannot keep the API from serving.
            # audit-allow(ERR-01): the app serving after a failed seed is the
            # intended outcome; each failure is logged with exc_info.
            logging.getLogger(__name__).warning("instance settings seed failed", exc_info=True)
        try:
            await ensure_storage_config_seeded(db)
        except Exception:  # audit-allow(ERR-01): seed failure is logged; API still serves
            logging.getLogger(__name__).warning("storage config seed failed", exc_info=True)
    try:
        await resume_open_migration()
    except Exception:  # audit-allow(ERR-01): resume failure is logged; API still serves
        logging.getLogger(__name__).warning("resume storage migration failed", exc_info=True)
    try:
        yield
    finally:
        # ADR 0067 §2 — cancel local in-flight leases before shared resources
        # close: image ops get a grace window, turns/MCP runs cancel without
        # touching user messages or parked flags.
        from internal.session.leases import session_leases

        try:
            await session_leases.shutdown()
        except Exception:  # audit-allow(ERR-01): shutdown failure is logged; teardown continues
            logging.getLogger(__name__).warning("lease shutdown failed", exc_info=True)
        set_session_graph(None)
        await drain_llm_records()
        await drain_node_steps()
        from internal.session.events import session_event_bus

        await session_event_bus.aclose()
        from internal.cache import aclose_shared_state

        await aclose_shared_state()
        await close_postgres_checkpointer(pool)


async def _refresh_stale_snapshots() -> None:
    from internal.instance import config as instance_config
    from internal.media import config as media_config
    from internal.memory.database import open_session

    instance_stale = instance_config.cache_is_stale()
    media_stale = media_config.cache_is_stale()
    if not (instance_stale or media_stale):
        return
    try:
        async with open_session() as db:
            if instance_stale:
                await instance_config.refresh_if_stale(db)
            if media_stale:
                await media_config.refresh_if_stale(db)
    except (SQLAlchemyError, OSError):
        logging.getLogger(__name__).warning("stale snapshot refresh failed", exc_info=True)


def create_app(*, lifespan_fn: Any = lifespan) -> FastAPI:
    """Build the API app. Tests pass a noop lifespan to skip Postgres checkpointer."""
    assert_jwt_secret_safe()
    assert_byok_encryption_key_safe()
    assert_multi_worker_redis_configured()
    application = FastAPI(
        title="Unhinted API",
        version="1.0.0-beta",
        lifespan=lifespan_fn,
    )

    @application.middleware("http")
    async def refresh_stale_snapshots_middleware(request: Request, call_next: Any):
        if request.url.path != "/api/health":
            await _refresh_stale_snapshots()
        return await call_next(request)

    application.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origin_list,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    # All public JSON/SSE routes live under /api (ADR 0006) so the SPA
    # owns every other same-origin path (e.g. document /admin).
    application.include_router(auth_router, prefix="/api")
    application.include_router(signals_router, prefix="/api")
    application.include_router(questions_router, prefix="/api")
    application.include_router(companies_router, prefix="/api")
    application.include_router(byok_router, prefix="/api")
    application.include_router(social_router, prefix="/api")
    application.include_router(oauth_callback_router, prefix="/api")
    application.include_router(storage_router, prefix="/api")
    application.include_router(invites_router, prefix="/api")
    application.include_router(knowledge_sources_router, prefix="/api")
    application.include_router(knowledge_sources_oauth_callback_router, prefix="/api")
    application.include_router(products_router, prefix="/api")
    application.include_router(proposals_router, prefix="/api")
    application.include_router(publish_approvals_router, prefix="/api")
    application.include_router(sessions_router, prefix="/api")
    application.include_router(attachments_router, prefix="/api")
    application.include_router(media_router, prefix="/api")
    application.include_router(admin_router, prefix="/api")
    application.include_router(meta_router, prefix="/api")
    application.include_router(setup_router, prefix="/api")
    application.include_router(mcp_router, prefix="/api")
    application.include_router(oauth_router, prefix="/api")
    # ADR 0006 exception (ADR 0051 §2): OAuth discovery metadata must sit at
    # the domain root, so this one router mounts without the /api prefix.
    # Ingress must route /.well-known/oauth-* to the API, not the SPA.
    application.include_router(oauth_discovery_router)

    @application.exception_handler(SessionGuardError)
    async def session_guard_error_handler(request: Request, exc: SessionGuardError):
        # Domain guard errors become HTTP responses here; other
        # transports map them to their own error shape.
        return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})

    @application.get("/api/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    return application


app = create_app()
