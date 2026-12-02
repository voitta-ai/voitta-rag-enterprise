"""Personal API keys — mint, verify, CRUD, and the WS keys plane.

Token format: ``vk_<43 url-safe base64 chars>`` → ~256 bits of entropy.
The full token is shown to the user exactly once at creation time. We
persist only its SHA-256 hash plus a short prefix for UI display.

Scoping model: one key belongs to one ACCOUNT row (``ApiKey.user_id`` →
``users.id``, which is an (email, company_id) pair). The key therefore IS
the account selector for MCP requests — a key minted while a company
account was active stays scoped to that account. ``identity_for_token``
is the single seam that turns a bearer token into that identity.
"""

from __future__ import annotations

import hashlib
import logging
import secrets
import time

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from ...db.database import session_scope
from ...db.models import ApiKey, User
from ...services import events
from ...services.acl import CurrentUser
from ..deps import current_user, db_session, real_user

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/auth", tags=["auth"])

KEY_TOKEN_PREFIX = "vk_"
KEY_DISPLAY_PREFIX_CHARS = 10  # "vk_" + 7 random chars — enough to disambiguate
MAX_KEY_NAME_LEN = 80


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def mint_token() -> tuple[str, str, str]:
    """Generate a fresh API key.

    Returns ``(token, prefix, key_hash)``. ``token`` is the only ever
    plaintext copy — call sites must surface it to the user immediately
    and must never log it.
    """
    body = secrets.token_urlsafe(32)
    token = f"{KEY_TOKEN_PREFIX}{body}"
    prefix = token[:KEY_DISPLAY_PREFIX_CHARS]
    return token, prefix, _hash_token(token)


# ``last_used_at`` is a UI nicety ("when was this key last used"), not a
# security control. It used to be written on EVERY authenticated request, which
# made each API-key GET take the SQLite write lock — and fail with a 500
# ("database is locked") whenever the indexer held it. Now it is only written
# when the stored value is older than this, so the common request is read-only,
# and a lock on the rare write is tolerated (see ``commit_best_effort``).
LAST_USED_GRANULARITY_S = 60


def last_used_is_stale(prev: int | None, now: int | None = None) -> bool:
    """True if ``last_used_at`` should be refreshed (never set, or old enough)."""
    now = int(time.time()) if now is None else now
    return prev is None or now - prev >= LAST_USED_GRANULARITY_S


def commit_best_effort(db: Session) -> None:
    """Commit a ``last_used_at`` bump; a busy DB must never fail the request.

    Only ``OperationalError`` (e.g. ``database is locked``) is swallowed, and
    the session is rolled back so it stays usable. The bump is simply retried
    on a later request.
    """
    try:
        db.commit()
    except OperationalError as e:
        db.rollback()
        logger.warning("last_used_at bump skipped (db busy): %s", e.orig)


def verify_token(db: Session, token: str) -> ApiKey | None:
    """Look up an API key by its plaintext token; bump ``last_used_at``.

    Returns the ``ApiKey`` row when the token matches, ``None`` otherwise.
    Exposed at module level so the MCP auth flow can import it without
    depending on this whole router. The caller commits.
    """
    if not token or not token.startswith(KEY_TOKEN_PREFIX):
        return None
    key = db.execute(
        select(ApiKey).where(ApiKey.key_hash == _hash_token(token))
    ).scalar_one_or_none()
    if key is None:
        return None
    now = int(time.time())
    if last_used_is_stale(key.last_used_at, now):
        key.last_used_at = now
    return key


def key_identity_for_token(db: Session, bearer: str) -> tuple[str, int, int] | None:
    """Like :func:`identity_for_token`, plus the key's own id.

    ``(email, account_id, key_id)`` — MCP needs the key id for per-key
    settings (the file tools). Bumps ``last_used_at``; the caller commits.
    """
    key = verify_token(db, bearer)
    if key is None:
        return None
    user = db.get(User, key.user_id)
    if user is None:
        return None
    return (user.email, user.id, key.id)


def identity_for_token(db: Session, bearer: str) -> tuple[str, int] | None:
    """Resolve a bearer token to ``(email, account_id)``, or None.

    The account id is the ACCOUNT the key was minted under — that, not the
    email, drives every visibility filter downstream (MCP folder scoping).
    Bumps ``last_used_at`` as a side effect; the caller commits.

    This is the single token→identity seam: MCP's BearerAuthMiddleware is a
    thin caller, and any future change to what a key can represent (e.g.
    org-scoped keys) happens here and in the ``ApiKey`` model, not in
    middleware guts.
    """
    key = verify_token(db, bearer)
    if key is None:
        return None
    user = db.get(User, key.user_id)
    if user is None:
        # Defensive: orphaned key (user row gone).
        return None
    return (user.email, user.id)


class KeyFolderOut(BaseModel):
    id: int
    display_name: str
    # False: the account can no longer write this folder (sharing revoked,
    # folder became synced). Kept so the UI can show it and offer removal;
    # MCP ignores it either way.
    eligible: bool


class ApiKeyOut(BaseModel):
    id: int
    name: str
    prefix: str
    created_at: int
    last_used_at: int | None
    # MCP file management: off by default; while off the tools are hidden.
    mcp_file_access: bool = False
    mcp_folders: list[KeyFolderOut] = Field(default_factory=list)


class ApiKeyCreatedOut(ApiKeyOut):
    """Returned on POST — includes the plaintext ``token`` exactly once."""

    token: str


class ApiKeyCreateIn(BaseModel):
    name: str = Field(..., min_length=1, max_length=MAX_KEY_NAME_LEN)


def _key_folders(db: Session, keys: list[ApiKey]) -> dict[int, list[KeyFolderOut]]:
    """Enabled folders per key, with whether each is still writable."""
    from ...db.models import ApiKeyFolder, Folder
    from ...services.file_ops.access import write_denial

    out: dict[int, list[KeyFolderOut]] = {k.id: [] for k in keys}
    if not keys:
        return out
    owner = {k.id: k.user_id for k in keys}
    rows = db.execute(
        select(ApiKeyFolder.key_id, Folder)
        .join(Folder, Folder.id == ApiKeyFolder.folder_id)
        .where(ApiKeyFolder.key_id.in_(list(owner)))
        .order_by(Folder.display_name)
    ).all()
    for key_id, folder in rows:
        out[key_id].append(
            KeyFolderOut(
                id=folder.id,
                display_name=folder.display_name,
                eligible=write_denial(db, folder, owner[key_id]) is None,
            )
        )
    return out


def _to_out(k: ApiKey, folders: list[KeyFolderOut] | None = None) -> ApiKeyOut:
    return ApiKeyOut(
        id=k.id,
        name=k.name,
        prefix=k.prefix,
        created_at=k.created_at,
        last_used_at=k.last_used_at,
        mcp_file_access=bool(k.mcp_file_access),
        mcp_folders=folders or [],
    )


def build_keys_state(db: Session, user_id: int) -> list[dict]:
    """A user's API keys, newest first — the shape the settings modal renders.

    Feeds both the WS connect snapshot and the on-mutation push (the plaintext
    token is never included here; it's returned only in the create response)."""
    rows = (
        db.execute(
            select(ApiKey)
            .where(ApiKey.user_id == user_id)
            .order_by(ApiKey.created_at.desc(), ApiKey.id.desc())
        )
        .scalars()
        .all()
    )
    folders = _key_folders(db, list(rows))
    return [_to_out(k, folders[k.id]).model_dump() for k in rows]


def publish_keys_state(user_id: int) -> None:
    """Push the user's key list to *their* WS connection(s).

    The ``keys.*`` plane is strictly per-user: the WS pump only delivers these
    to the connection whose ``user_id`` matches the event's."""
    with session_scope() as db:
        items = build_keys_state(db, user_id)
    events.publish(
        "keys", {"type": "keys.snapshot", "user_id": user_id, "items": items}
    )


@router.get("/keys", response_model=list[ApiKeyOut])
def list_keys(
    db: Session = Depends(db_session),
    user: CurrentUser = Depends(current_user),
) -> list[ApiKeyOut]:
    """Return the signed-in user's keys, newest first."""
    rows = (
        db.execute(
            select(ApiKey)
            .where(ApiKey.user_id == user.id)
            .order_by(ApiKey.created_at.desc(), ApiKey.id.desc())
        )
        .scalars()
        .all()
    )
    folders = _key_folders(db, list(rows))
    return [_to_out(k, folders[k.id]) for k in rows]


@router.post("/keys", response_model=ApiKeyCreatedOut)
def create_key(
    body: ApiKeyCreateIn,
    db: Session = Depends(db_session),
    user: CurrentUser = Depends(current_user),
) -> ApiKeyCreatedOut:
    """Mint a new key. The plaintext ``token`` is in the response and will
    never be returned again — the UI must show a "copy now" callout.
    """
    name = body.name.strip()
    if not name:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, "Key name cannot be blank"
        )
    token, prefix, key_hash = mint_token()
    row = ApiKey(
        user_id=user.id,
        name=name,
        prefix=prefix,
        key_hash=key_hash,
        created_at=int(time.time()),
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    logger.info("api_key.create user=%s id=%d name=%r", user.email, row.id, name)
    publish_keys_state(user.id)
    return ApiKeyCreatedOut(**_to_out(row).model_dump(), token=token)


@router.delete("/keys/{key_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_key(
    key_id: int,
    db: Session = Depends(db_session),
    user: CurrentUser = Depends(current_user),
) -> None:
    row = db.get(ApiKey, key_id)
    if row is None or row.user_id != user.id:
        # Same response for "not yours" and "not found" — don't leak
        # whether a key id belongs to a different user.
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Key not found")
    db.delete(row)
    db.commit()
    logger.info("api_key.delete user=%s id=%d", user.email, key_id)
    publish_keys_state(user.id)


class FileAccessIn(BaseModel):
    enabled: bool
    folder_ids: list[int] = Field(default_factory=list, max_length=500)


@router.patch("/keys/{key_id}/file-access", response_model=ApiKeyOut)
def set_file_access(
    key_id: int,
    body: FileAccessIn,
    db: Session = Depends(db_session),
    user: CurrentUser = Depends(current_user),
    me: CurrentUser = Depends(real_user),
) -> ApiKeyOut:
    """Switch MCP file management on/off for a key and set its folders.

    ``folder_ids`` replaces the key's folder list. Each must be a regular
    folder the key's account can write (400 otherwise). Off by default;
    while off, the key's MCP sessions don't even list the file tools.

    Session cookie only (all of ``/api/auth/*``), so a key can never grant
    itself access. Refused while an admin is viewing as someone else: this
    changes what a credential may do, so only its real owner decides.
    """
    from ...db.models import ApiKeyFolder, Folder
    from ...services.file_ops.access import write_denial

    if me.id != user.id:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            "Stop viewing as another user to change API key settings.",
        )
    row = db.get(ApiKey, key_id)
    if row is None or row.user_id != user.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Key not found")

    wanted = list(dict.fromkeys(body.folder_ids))
    bad = [
        fid for fid in wanted if write_denial(db, db.get(Folder, fid), user.id) is not None
    ]
    if bad:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            f"Not a folder you can write files into: {bad}. Only regular "
            "folders you own (or administer) can be enabled — not synced or "
            "linked ones.",
        )

    row.mcp_file_access = body.enabled
    db.query(ApiKeyFolder).filter(ApiKeyFolder.key_id == key_id).delete()
    for fid in wanted:
        db.add(ApiKeyFolder(key_id=key_id, folder_id=fid))
    db.commit()
    db.refresh(row)
    logger.info(
        "api_key.file_access user=%s id=%d enabled=%s folders=%s",
        user.email, key_id, body.enabled, wanted,
    )
    publish_keys_state(user.id)
    return _to_out(row, _key_folders(db, [row])[row.id])
