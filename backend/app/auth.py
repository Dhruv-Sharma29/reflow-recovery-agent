"""Who may call what.

Three tiers:

1. Demo routes take ``API_SECRET_KEY``. The frontend bundles that value as
   ``VITE_API_KEY``, so it is public: these routes only read, or run
   synthetic batches against throwaway state.
2. Operator routes take ``OPERATOR_API_KEY``, which never leaves the server
   side. They wipe state, run the real scheduler, export the audit log or
   ask a live gateway to move money. Without the key they are disabled,
   except in development, where the demo key stands in for it.
3. The Razorpay webhook is authenticated by its signature, not by a key.

The operator key also opens every demo route.
"""

import hmac

from fastapi import HTTPException, Security, status
from fastapi.security import APIKeyHeader

from app.config import settings

api_key_header = APIKeyHeader(name="X-API-Key", auto_error=False)


def _matches(supplied: str, expected: str) -> bool:
    return bool(expected) and hmac.compare_digest(
        supplied.encode("utf-8"), expected.encode("utf-8")
    )


def _require(supplied: str | None, accepted: list[str]) -> str:
    if not supplied:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing X-API-Key header",
        )
    if not any(_matches(supplied, key) for key in accepted):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Could not validate credentials",
        )
    return supplied


def get_api_key(api_key_header: str | None = Security(api_key_header)) -> str | None:
    """Demo tier. Require a key, except for explicitly enabled local development."""
    demo = settings.api_secret_key.get_secret_value()
    operator = settings.operator_api_key.get_secret_value()
    if not demo:
        if settings.environment == "development" and settings.allow_unauthenticated_development:
            return None
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Dashboard authentication is not configured",
        )
    return _require(api_key_header, [demo, operator])


def require_operator(api_key_header: str | None = Security(api_key_header)) -> str | None:
    """Operator tier: the server-only key, never the public demo key."""
    operator = settings.operator_api_key.get_secret_value()
    if operator:
        return _require(api_key_header, [operator])
    if settings.environment == "development":
        # One key is enough to work locally.
        return get_api_key(api_key_header)
    raise HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail="Operator routes are disabled: OPERATOR_API_KEY is not set",
    )


def require_operator_for_live_execution(
    api_key_header: str | None = Security(api_key_header),
) -> None:
    """A single event may name any saved mandate, so a live gateway needs an operator."""
    if settings.executor_mode != "mock":
        require_operator(api_key_header)
