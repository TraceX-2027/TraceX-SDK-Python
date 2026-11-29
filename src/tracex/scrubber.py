from __future__ import annotations

import re
from typing import Any, Dict, List, Pattern, Set, Tuple

REDACTED = "[REDACTED]"

_SENSITIVE_KEYS = frozenset(
    {
        "password",
        "passwd",
        "pwd",
        "secret",
        "secret_key",
        "api_key",
        "apikey",
        "x_api_key",
        "x_tracex_key",
        "x_auth_token",
        "tracex_key",
        "token",
        "access_token",
        "refresh_token",
        "auth_token",
        "authorization",
        "cookie",
        "set_cookie",
        "credit_card",
        "card_number",
        "cvv",
        "ssn",
    }
)

_REGEX_RULES: Tuple[Tuple[Pattern[str], str], ...] = (
    # 1. Bearer tokens
    (
        re.compile(r"(?i)\b(Bearer)\s+[A-Za-z0-9\-._~+/]+=*"),
        rf"\1 {REDACTED}",
    ),
    # 2. Password / pwd / secret assignments (supports JSON quotes, spaces in quotes, and & query delimiters)
    (
        re.compile(
            r"""(?i)(["']?(?:password|passwd|pwd|secret|secret_key)["']?\s*[:=]\s*)(?:"[^"]*"|'[^']*'|[^\s,;&}"']+)"""
        ),
        rf"\1{REDACTED}",
    ),
    # 3. API keys / tokens assignments (preserves & query delimiters)
    (
        re.compile(
            r"""(?i)(["']?(?:api[_-]?key|x[_-]api[_-]key|x[_-]tracex[_-]key|access[_-]?token|auth[_-]?token|token)["']?\s*[:=]\s*)(?:"[^"]*"|'[^']*'|[^\s,;&}"']+)"""
        ),
        rf"\1{REDACTED}",
    ),
    # 4. Standalone provider API keys (sk_live_*, pk_test_*, rk_prod_*, etc.)
    (
        re.compile(r"\b(?:sk|pk|rk)[_-](?:live|test|prod)[_-][A-Za-z0-9]{12,}\b"),
        REDACTED,
    ),
    # 5. Standalone TraceX live/test project keys
    (
        re.compile(r"\btracex_(?:live|test)_[A-Za-z0-9_-]+\b"),
        REDACTED,
    ),
    # 6. 16-digit credit card numbers (with optional spaces or hyphens)
    (
        re.compile(r"\b(?:\d{4}[-\s]?){3}\d{4}\b"),
        REDACTED,
    ),
)


class PIIScrubber:
    def __init__(self, extra_sensitive_keys: Tuple[str, ...] = ()) -> None:
        normalized_extras = {self._normalize_key(k) for k in extra_sensitive_keys}
        self._sensitive_keys = _SENSITIVE_KEYS | normalized_extras

    @staticmethod
    def _normalize_key(key: str) -> str:
        return key.strip().lower().replace("-", "_")

    def scrub_text(self, text: str) -> str:
        if not text:
            return text
        result = text
        for pattern, replacement in _REGEX_RULES:
            result = pattern.sub(replacement, result)
        return result

    def scrub_value(
        self,
        value: Any,
        key_hint: str = "",
        _seen: Set[int] | None = None,
    ) -> Any:
        if key_hint and self._normalize_key(key_hint) in self._sensitive_keys:
            if isinstance(value, str) and value.lower().startswith("bearer "):
                return f"Bearer {REDACTED}"
            return REDACTED

        if isinstance(value, str):
            return self.scrub_text(value)

        if isinstance(value, (dict, list, tuple)):
            seen: Set[int] = _seen if _seen is not None else set()
            obj_id = id(value)
            if obj_id in seen:
                return "[CYCLIC_REF]"
            seen.add(obj_id)
            try:
                if isinstance(value, dict):
                    return {
                        str(k): self.scrub_value(v, key_hint=str(k), _seen=seen)
                        for k, v in value.items()
                    }
                if isinstance(value, list):
                    return [self.scrub_value(item, _seen=seen) for item in value]
                return tuple(self.scrub_value(item, _seen=seen) for item in value)
            finally:
                seen.discard(obj_id)

        return value

    def scrub_dict(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        scrubbed = self.scrub_value(payload)
        return scrubbed if isinstance(scrubbed, dict) else {}

    def scrub_list(self, items: List[Any]) -> List[Any]:
        scrubbed = self.scrub_value(items)
        return scrubbed if isinstance(scrubbed, list) else []