"""Reasoning explanation cache.

Explanations for the same policy outcome on the same failure mode are
deterministic given the prompt structure, but the LLM API is slow and
expensive. We cache successful explanations keyed by the exact rule
tuple that fired.

The key is a hash of the whole prompt plus model id and prompt version. The
prompt itself carries no PII, identifiers, amounts or free text.
"""

from __future__ import annotations

import hashlib
import logging
from collections import OrderedDict
from threading import Lock

from app.reasoning.result import ReasoningResult

logger = logging.getLogger(__name__)


class ExplanationCache:
    """Thread-safe LRU cache for reasoning explanations.

    Keys are derived from the deterministic rules that fired, not the
    payment event details.
    """

    def __init__(self, maxsize: int = 256) -> None:
        self._maxsize = maxsize
        self._cache: OrderedDict[str, ReasoningResult] = OrderedDict()
        self._lock = Lock()
        
        self.hits = 0
        self.misses = 0

    @staticmethod
    def build_key(model_id: str, prompt_version: str, user_prompt: str) -> str:
        """Hash of everything the model sees, plus which model and prompt.

        The prompt carries no amounts, attempt numbers, identifiers or free
        text, so equal keys really are equal inputs: no explanation written
        for one customer's details can be served to another.
        """
        raw = f"{model_id}\n{prompt_version}\n{user_prompt}".encode("utf-8")
        return hashlib.sha256(raw).hexdigest()

    def get(self, key: str) -> ReasoningResult | None:
        """Retrieve a cached explanation for exactly these inputs."""
        with self._lock:
            if key in self._cache:
                self.hits += 1
                # Move to end to show it was recently used (LRU)
                self._cache.move_to_end(key)
                # Return a copy to prevent mutation, set from_cache flag
                result = self._cache[key].model_copy()
                result.from_cache = True
                return result
            self.misses += 1
            return None

    def put(self, key: str, result: ReasoningResult) -> None:
        """Store a successful explanation in the cache."""
        if not result.success or result.is_fallback:
            return
        with self._lock:
            # Store a copy without the from_cache flag set to True
            store_val = result.model_copy()
            store_val.from_cache = False
            self._cache[key] = store_val
            self._cache.move_to_end(key)
            if len(self._cache) > self._maxsize:
                self._cache.popitem(last=False)
