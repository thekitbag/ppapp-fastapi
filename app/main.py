from contextlib import asynccontextmanager
from fastapi import FastAPI, Request, Response, Cookie
from fastapi.middleware.cors import CORSMiddleware
from typing import Optional

from app.core import settings, setup_logging, get_logger
from app.exceptions import AppException, app_exception_handler, general_exception_handler
from app.api.v1 import api_router
from app.api.v1 import auth as auth_v1
from app.testing import configure_test_overrides, is_test_mode

logger = get_logger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Application lifespan events."""
    # Startup
    setup_logging()
    logger.info("Starting up Personal Productivity API")

    if not is_test_mode():
        from alembic.config import Config
        from alembic import command as alembic_command
        alembic_cfg = Config("alembic.ini")
        alembic_command.upgrade(alembic_cfg, "head")
        logger.info("Database migrations applied")

    async with app.state.mcp.session_manager.run():
        yield

    # Shutdown
    logger.info("Shutting down Personal Productivity API")


def create_app() -> FastAPI:
    """Create and configure the FastAPI application."""
    
    app = FastAPI(
        title=settings.api_title,
        version=settings.api_version,
        description=settings.api_description,
        lifespan=lifespan
    )
    
    # CORS middleware - environment-specific origins
    cors_origins = settings.cors_origins
    
    # Runtime safety check for production
    if settings.environment == "production":
        localhost_origins = [origin for origin in cors_origins if "localhost" in origin or "127.0.0.1" in origin]
        if localhost_origins:
            logger.warning(f"Production environment detected with localhost origins: {localhost_origins}")
    
    logger.info(f"CORS allowed origins: {cors_origins}")
    
    app.add_middleware(
        CORSMiddleware,
        allow_origins=cors_origins,     # exact origins only (no "*")
        allow_credentials=True,         # required for cookies
        allow_methods=["*"],           # GET, POST, PATCH, DELETE, OPTIONS
        allow_headers=["*"],           # Authorization, Content-Type, etc.
    )
    
    # Exception handlers
    app.add_exception_handler(AppException, app_exception_handler)
    app.add_exception_handler(Exception, general_exception_handler)
    
    # Include API routes
    app.include_router(api_router)
    # MCP OAuth discovery and protocol endpoints sit at the root (RFC 8414/9728 fix the paths).
    from app.api.v1 import oauth as oauth_v1
    app.include_router(oauth_v1.router)

    if is_test_mode():
        configure_test_overrides(app)
    
    # Health check endpoints
    @app.get("/")
    async def root():
        """Root endpoint for basic health check."""
        return {"status": "ok", "message": "Personal Productivity API is running"}
    
    @app.get("/healthz")
    async def healthz():
        """Production health check endpoint."""
        return {"status": "ok"}
    
    # Auth callback alias routes for Microsoft redirect URIs
    @app.get("/auth/ms/login")
    async def ms_login_alias(request: Request, response: Response):
        """Alias for Microsoft login endpoint."""
        return await auth_v1.microsoft_login(request, response)
    
    @app.get("/auth/ms/callback")
    async def ms_callback_alias(
        request: Request,
        response: Response,
        code: Optional[str] = None,
        state: Optional[str] = None,
        error: Optional[str] = None,
        oauth_state: Optional[str] = Cookie(None)
    ):
        """Alias for Microsoft callback endpoint."""
        return await auth_v1.microsoft_callback(request, response, code, state, error, oauth_state)

    # Auth callback alias routes for Google redirect URIs
    @app.get("/auth/google/login")
    async def google_login_alias(request: Request, response: Response):
        """Alias for Google login endpoint."""
        return await auth_v1.google_login(request, response)

    @app.get("/auth/google/callback")
    async def google_callback_alias(
        request: Request,
        response: Response,
        code: Optional[str] = None,
        state: Optional[str] = None,
        error: Optional[str] = None,
        oauth_state: Optional[str] = Cookie(None)
    ):
        """Alias for Google callback endpoint."""
        return await auth_v1.google_callback(request, response, code, state, error, oauth_state)
    
    from app.mcp_server import create_mcp
    app.state.mcp, mcp_app = create_mcp(app)
    # An exact ASGI route preserves REST trailing-slash redirects and serves
    # /mcp directly, without /mcp/mcp or a redirect that could drop auth headers.
    from starlette.routing import Route
    app.router.routes.append(Route("/mcp", mcp_app, methods=["GET", "POST", "DELETE"]))

    return app


# Create the app instance
app = create_app()
