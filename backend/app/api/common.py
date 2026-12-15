"""Helpers shared by the dashboard routes."""

from __future__ import annotations

import logging

from fastapi import HTTPException

from app.config import settings
from app.errors import reference




logger = logging.getLogger(__name__)


def _internal_error(what: str, exc: Exception) -> HTTPException:
    """Log the exception under a reference and tell the client only the reference.

    Exception text can carry SQL, file paths, upstream responses or payload
    fragments, none of which belong in a response body.
    """
    return HTTPException(status_code=500, detail=reference(what, exc))


def _require_non_production(what: str) -> None:
    """Demo controls that skip cooldowns or erase the ledger. Never in production."""
    if settings.environment == "production":
        raise HTTPException(status_code=403, detail=f"{what} is disabled in production")

