from __future__ import annotations

import threading

import tracex
from tracex.breadcrumbs import BreadcrumbBuffer
from tracex.client import Hub


def test_ring_buffer_fifo_eviction_and_wire_schema() -> None:
    buf = BreadcrumbBuffer(maxlen=50)
    for idx in range(75):
        buf.add(
            message=f"step_{idx}",
            category="system",
            action=f"action_{idx}",
            target=f"/target/{idx}",
            data={"unpicklable_lock": threading.Lock()},
        )

    snap = buf.snapshot()
    assert len(snap) == 50
    assert snap[0]["sequence_order"] == 1
    assert snap[0]["action"] == "action_25"
    assert snap[0]["target"] == "/target/25"
    assert snap[0]["data"]["message"] == "step_25"
    assert set(snap[0].keys()) == {
        "sequence_order",
        "timestamp",
        "category",
        "action",
        "target",
        "data",
    }

    assert snap[-1]["sequence_order"] == 50
    assert snap[-1]["action"] == "action_74"


def test_breadcrumb_categories_and_thread_safety() -> None:
    Hub.current().reset()
    client = tracex.init(project_key="proj_crumbs", install_hooks=False)

    def worker(tid: int) -> None:
        for i in range(10):
            tracex.add_breadcrumb(
                message=f"query_{tid}_{i}",
                category="db.query",
                action="SELECT",
                target="users",
                data={"row": i},
            )

    threads = [threading.Thread(target=worker, args=(t,)) for t in range(5)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert len(client.breadcrumbs) == 50
    payload = tracex.capture_exception(RuntimeError("db timeout"))
    assert payload is not None
    assert len(payload["breadcrumbs"]) == 50
    assert all(b["category"] == "db.query" for b in payload["breadcrumbs"])
    assert [b["sequence_order"] for b in payload["breadcrumbs"]] == list(range(1, 51))
    Hub.current().reset()