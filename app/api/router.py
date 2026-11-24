"""
Collects all versioned routers. main.py mounts this under /api/v1.
New feature later? Add its router file and one include_router line here.
"""

from fastapi import APIRouter

from app.api.routes import admin, auth, events, me, organizer, organizer_events, organizers, settings

api_router = APIRouter()
api_router.include_router(auth.router)
api_router.include_router(events.router)
api_router.include_router(organizers.router)
api_router.include_router(me.router)
api_router.include_router(organizer.router)
api_router.include_router(organizer_events.router)
api_router.include_router(settings.router)
api_router.include_router(admin.router)
