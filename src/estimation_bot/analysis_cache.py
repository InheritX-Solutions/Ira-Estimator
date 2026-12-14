"""Short-lived in-process reuse of successfully validated AI project scopes."""

import asyncio
import hashlib
import json
import threading
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable

from pydantic import ValidationError

from . import analyzer
from .config import settings
from .models import ProjectScope
from .standards import STANDARDS, STANDARDS_VERSION

_MAX_ENTRIES = 32
_TTL_SECONDS = 60 * 60


def _validated_scope(value) -> ProjectScope:
    try:
        return value if isinstance(value, ProjectScope) else ProjectScope.model_validate(value)
    except ValidationError as exc:
        raise analyzer.AnalysisError(
            "AI analysis did not conform to the required ProjectScope contract."
        ) from exc


def _fingerprint(text: str) -> str:
    """Hash exact analysis input and all settings that can change the response."""
    api_key_digest = hashlib.sha256(settings.ai_api_key.encode()).hexdigest()
    identity = {
        "input": hashlib.sha256(text.encode("utf-8")).hexdigest(),
        "provider": settings.ai_provider,
        "model": settings.ai_model,
        "base_url": settings.ai_base_url,
        "api_key_digest": api_key_digest,
        "api_style": settings.ai_api_style,
        "structured_output": settings.ai_structured_output,
        "model_capabilities": settings.ai_model_capabilities_json,
        "temperature": settings.ai_temperature,
        "max_tokens": settings.ai_max_tokens,
        "openai_max_tokens_field": settings.ai_openai_max_tokens_field,
        "reasoning_effort": settings.ai_reasoning_effort,
        "reasoning_budget_tokens": settings.ai_reasoning_budget_tokens,
        "extra_params": settings.ai_extra_params_json,
        "system_prompt": hashlib.sha256(analyzer.SYSTEM_PROMPT.encode()).hexdigest(),
        "standards_version": STANDARDS_VERSION,
        "standards": hashlib.sha256(json.dumps(STANDARDS, sort_keys=True).encode()).hexdigest(),
        "schema": hashlib.sha256(
            json.dumps(ProjectScope.model_json_schema(), sort_keys=True).encode()
        ).hexdigest(),
        "workbook_schema": hashlib.sha256(
            json.dumps(analyzer._workbook_provider_schema(), sort_keys=True).encode()
        ).hexdigest(),
    }
    return hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()


class ValidatedScopeCache:
    """Bounded TTL cache; only validated scopes are stored, never source text."""

    def __init__(self, max_entries: int = _MAX_ENTRIES, ttl_seconds: int = _TTL_SECONDS):
        self._max_entries = max_entries
        self._ttl_seconds = ttl_seconds
        self._entries: OrderedDict[str, tuple[float, ProjectScope]] = OrderedDict()
        self._inflight: dict[str, asyncio.Future[ProjectScope]] = {}
        self._lock = threading.RLock()

    async def get_or_analyze(
        self,
        text: str,
        analyze: Callable[[str], Awaitable[ProjectScope]],
        *,
        refresh: bool = False,
        namespace: str = "default",
    ) -> tuple[ProjectScope, bool]:
        key = _fingerprint(namespace + "\0" + text)
        flight_key = f"{key}:refresh" if refresh else key
        with self._lock:
            if not refresh:
                now = time.monotonic()
                expired = [
                    cache_key
                    for cache_key, (created, _) in self._entries.items()
                    if now - created >= self._ttl_seconds
                ]
                for expired_key in expired:
                    self._entries.pop(expired_key, None)
                entry = self._entries.get(key)
                if entry is not None:
                    self._entries.move_to_end(key)
                    return entry[1].model_copy(deep=True), True
            future = self._inflight.get(flight_key)
            is_owner = future is None
            if future is None:
                future = asyncio.get_running_loop().create_future()
                self._inflight[flight_key] = future

        if not is_owner:
            return (await asyncio.shield(future)).model_copy(deep=True), not refresh

        try:
            scope = _validated_scope(await analyze(text))
            saved_scope = scope.model_copy(deep=True)
        except BaseException as exc:
            with self._lock:
                self._inflight.pop(flight_key, None)
                if not future.done():
                    future.set_exception(exc)
                    # Mark the owner-side exception as observed when there are no waiters.
                    future.exception()
            raise

        with self._lock:
            self._entries[key] = (time.monotonic(), saved_scope)
            self._entries.move_to_end(key)
            while len(self._entries) > self._max_entries:
                self._entries.popitem(last=False)
            self._inflight.pop(flight_key, None)
            if not future.done():
                future.set_result(saved_scope)
        return saved_scope.model_copy(deep=True), False

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()


validated_scope_cache = ValidatedScopeCache()
