"""
Collects all versioned routers. main.py mounts this under /api/v1.
New feature later? Add its router file and one include_router line here.
"""

from fastapi import APIRouter

from app.api.routes import events, organizers

api_router = APIRouter()
api_router.include_router(events.router)
api_router.include_router(organizers.router)
