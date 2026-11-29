from __future__ import annotations

from collections import deque
from contextvars import ContextVar, Token
from dataclasses import dataclass, field
from datetime import datetime, timezone
import threading
from typing import Any, Deque, Dict, FrozenSet, List, Optional

DEFAULT_MAX_BREADCRUMBS = 50
ALLOWED_CATEGORIES: FrozenSet[str] = frozenset(
    {"network.http", "db.query", "system", "custom"}
)


@dataclass
class Breadcrumb:
    action: str
    category: str = "custom"
    target: str = ""
    timestamp: str = field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat()
    )
    data: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self, sequence_order: int = 0) -> Dict[str, Any]:
        return {
            "sequence_order": sequence_order,
            "timestamp": self.timestamp,
            "category": self.category,
            "action": self.action,
            "target": self.target,
            "data": dict(self.data),
        }


class BreadcrumbBuffer:
    def __init__(self, maxlen: int = DEFAULT_MAX_BREADCRUMBS) -> None:
        if maxlen < 0:
            raise ValueError("maxlen must be non-negative")
        self._maxlen = maxlen
        self._buffer: Deque[Breadcrumb] = deque(maxlen=maxlen)
        self._lock = threading.RLock()

    @property
    def maxlen(self) -> int:
        return self._maxlen

    def add(
        self,
        message: str = "",
        category: str = "custom",
        level: str = "info",
        data: Optional[Dict[str, Any]] = None,
        action: Optional[str] = None,
        target: str = "",
    ) -> Breadcrumb:
        normalized_category = category if category in ALLOWED_CATEGORIES else "custom"
        resolved_action = action if action is not None else (message or normalized_category)
        payload_data: Dict[str, Any] = dict(data) if data else {}
        if message and "message" not in payload_data:
            payload_data["message"] = message
        if level and "level" not in payload_data:
            payload_data["level"] = level

        crumb = Breadcrumb(
            action=resolved_action,
            category=normalized_category,
            target=target,
            data=payload_data,
        )
        with self._lock:
            self._buffer.append(crumb)
        return crumb

    def snapshot(self) -> List[Dict[str, Any]]:
        with self._lock:
            items: List[Dict[str, Any]] = []
            for idx, crumb in enumerate(self._buffer, start=1):
                items.append(crumb.to_dict(sequence_order=idx))
            return items

    def clear(self) -> None:
        with self._lock:
            self._buffer.clear()

    def __len__(self) -> int:
        with self._lock:
            return len(self._buffer)


_request_breadcrumbs: ContextVar[Optional[BreadcrumbBuffer]] = ContextVar(
    "tracex_request_breadcrumbs", default=None
)


def get_request_breadcrumbs() -> Optional[BreadcrumbBuffer]:
    return _request_breadcrumbs.get()


def start_request_breadcrumbs(
    maxlen: int = DEFAULT_MAX_BREADCRUMBS,
) -> tuple[BreadcrumbBuffer, Token[Optional[BreadcrumbBuffer]]]:
    buf = BreadcrumbBuffer(maxlen=maxlen)
    token = _request_breadcrumbs.set(buf)
    return buf, token


def reset_request_breadcrumbs(token: Token[Optional[BreadcrumbBuffer]]) -> None:
    try:
        _request_breadcrumbs.reset(token)
    except ValueError:
        _request_breadcrumbs.set(None)