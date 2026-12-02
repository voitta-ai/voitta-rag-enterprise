"""HTTP API routers — aggregated and mounted under ``/api``."""

from fastapi import APIRouter

from .assistant_ws import router as assistant_ws_router
from .routes.admin import router as admin_router
from .routes.api_keys import router as api_keys_router
from .routes.assets import router as assets_router
from .routes.assistant import router as assistant_router
from .routes.auth import router as auth_router
from .routes.company_keys import router as company_keys_router
from .routes.docs import router as docs_router
from .routes.file_ops import router as file_ops_router
from .routes.files import router as files_router
from .routes.folders import router as folders_router
from .routes.images import router as images_router
from .routes.jobs import router as jobs_router
from .routes.search import router as search_router
from .routes.sharing import groups_router as sharing_groups_router
from .routes.sharing import router as sharing_router
from .routes.sync import oauth_router as sync_oauth_router
from .routes.sync import router as sync_router
from .routes.users import router as users_router
from .ws import router as ws_router

api_router = APIRouter()
# Auth must mount before the per-folder/sync routes that depend on
# ``current_user``. Order doesn't actually matter for routing in FastAPI,
# but registering it first reads the right way at the call site.
api_router.include_router(auth_router)
api_router.include_router(api_keys_router)  # same /auth prefix — /auth/keys
api_router.include_router(company_keys_router)  # /auth/company-keys
# file_ops before folders: its literal ``/{id}/files/lookup`` must win
# over any parameterised ``/{id}/files/…`` route.
api_router.include_router(file_ops_router)  # /folders/{id}/move|copy|delete|archive
api_router.include_router(folders_router)
api_router.include_router(sharing_router)  # /folders/{id}/sharing
api_router.include_router(sharing_groups_router)  # /groups (pick-list)
api_router.include_router(files_router)
api_router.include_router(images_router)
api_router.include_router(jobs_router)
api_router.include_router(search_router)
api_router.include_router(sync_router)
api_router.include_router(sync_oauth_router)
api_router.include_router(users_router)
api_router.include_router(admin_router)
api_router.include_router(assets_router)
api_router.include_router(assistant_router)  # /assistant (cookie-only)
api_router.include_router(docs_router)  # /api/docs + /api/openapi.json (authed)

__all__ = ["api_router", "assistant_ws_router", "ws_router"]
