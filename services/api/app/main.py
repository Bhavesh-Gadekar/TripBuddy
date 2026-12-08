from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from tripbuddy_core import __version__ as core_version
from tripbuddy_core.config import settings
from app.routes.listings import router as listings_router
from app.routes.auth import router as auth_router
from app.routes.users import router as users_router
from app.routes.bookings import router as bookings_router
from app.routes.messages import router as messages_router
from app.routes.concierge import router as concierge_router
from app.routes.lab import router as lab_router


def health_check():
    return {
        "status": "healthy",
        "service": "api",
        "core_version": core_version,
        "database_configured": bool(settings.DATABASE_URL),
        "mcp_server_url": settings.MCP_SERVER_URL,
        "lab_mode": settings.LAB_MODE,
    }


def create_app() -> FastAPI:
    application = FastAPI(title="TripBuddy API", version="0.1.0")

    application.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    application.include_router(listings_router)
    application.include_router(auth_router)
    application.include_router(users_router)
    application.include_router(bookings_router)
    application.include_router(messages_router)
    application.include_router(concierge_router)

    if settings.LAB_MODE:
        application.include_router(lab_router)

    application.add_api_route("/health", health_check, methods=["GET"])

    return application


app = create_app()
