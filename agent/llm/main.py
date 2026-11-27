"""FastAPI application entry point."""

from contextlib import asynccontextmanager

from fastapi import FastAPI

from ..core.config import env_file_candidates, get_settings, resolved_env_file
from ..core.logging_config import configure_logging, get_logger
from ..mcp.server import refresh_tools_schema
from .api.analysis import router as analysis_router
from .api.events import router as events_router

configure_logging()
logger = get_logger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """FastAPI lifespan handler."""

    settings = get_settings()
    logger.info(
        "agent_startup",
        env=settings.app_env,
        log_level=settings.log_level,
        agent_host=settings.agent_host,
        agent_port=settings.agent_port,
        llm_base=str(settings.llm_api_base),
        llm_model=settings.llm_model,
        okx_base=str(settings.okx_base_url),
    )
    logger.info(
        "environment_loaded",
        log_file=settings.log_file or "stdout-only",
        env_file=resolved_env_file() or "not-found",
        env_candidates=list(env_file_candidates()),
    )
    await refresh_tools_schema()
    logger.info("mcp_tools_schema_ready")
    yield
    logger.info("agent_shutdown")


app = FastAPI(
    title="AiTrader Agent",
    version="0.1.0",
    description="Python AI Agent service for AiTrader.",
    lifespan=lifespan,
)


app.include_router(analysis_router)
app.include_router(events_router)


@app.get("/")
async def index() -> dict[str, str]:
    return {"service": "aitrader-agent", "status": "ok"}
