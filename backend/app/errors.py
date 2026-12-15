"""Turn an unexpected exception into a reference, never into response text.

Exception text can carry SQL, file paths, upstream responses or payload
fragments. Results, responses and audit rows get "X failed (reference …)";
the server log gets the full exception under the same reference.
"""

from __future__ import annotations

import logging
import uuid

logger = logging.getLogger(__name__)


def reference(what: str, exc: BaseException) -> str:
    ref = uuid.uuid4().hex[:12]
    logger.error("%s failed [ref %s]: %s", what, ref, exc, exc_info=exc)
    return f"{what} failed (reference {ref}); the server log has the detail"
