"""The demo profile's sweep in the web lifespan: it records overdue
instructions' lapses, runs only in the demo environment, and is stopped
and joined when the app shuts down."""

import threading

import pytest
from fastapi.testclient import TestClient

from glasshouse.api import app as app_module
from glasshouse.sweep import RunningSweep


def test_the_sweep_runs_only_in_the_demo_and_stops_with_the_app(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GLASSHOUSE_DATABASE_URL", "postgresql://127.0.0.1:1/nowhere")
    monkeypatch.setenv("GLASSHOUSE_MORPHOLOG_BIN", "/nonexistent/morpholog")
    started: list[RunningSweep] = []

    def fake_start(client: object, *, actor: str) -> RunningSweep:
        stop = threading.Event()
        thread = threading.Thread(target=stop.wait, daemon=True)
        thread.start()
        started.append(RunningSweep(thread=thread, stop=stop))
        return started[-1]

    monkeypatch.setattr(app_module, "start_sweep_thread", fake_start)

    monkeypatch.setenv("GLASSHOUSE_ENVIRONMENT", "dev")
    with TestClient(app_module.create_app()):
        pass
    assert started == []

    monkeypatch.setenv("GLASSHOUSE_ENVIRONMENT", "demo")
    with TestClient(app_module.create_app()):
        (sweep,) = started
        assert sweep.thread.is_alive()
    assert not sweep.thread.is_alive()
