from __future__ import annotations

from pathlib import Path
from typing import Dict, Iterator, Tuple

import pytest

from tracex.client import Hub
import tracex.dispatcher as dispatcher_mod


@pytest.fixture(autouse=True)
def isolate_sdk_network_and_sqlite(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> Iterator[None]:
    """Ensure no test hits live external endpoints or shares global /tmp SQLite state."""

    def _offline_noop_transport(
        url: str,
        body: bytes,
        headers: Dict[str, str],
        timeout: float,
    ) -> Tuple[int, Dict[str, str]]:
        return 202, {}

    monkeypatch.setattr(dispatcher_mod, "_default_http_transport", _offline_noop_transport)
    monkeypatch.setattr(
        "tracex.buffer.default_sqlite_path",
        lambda project_key="default": str(tmp_path / f"isolated_{project_key}.sqlite3"),
    )
    Hub.current().reset()
    yield
    Hub.current().reset()
