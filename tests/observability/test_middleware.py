import importlib
import logging
import sys

import pytest
from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient

from stitch.core.observability import middleware as mw
from stitch.core.observability.middleware import RequestContextMiddleware


def _make_app(middleware_cls=RequestContextMiddleware) -> FastAPI:
    app = FastAPI()
    app.add_middleware(middleware_cls)

    @app.get("/things/{thing_id}")
    async def get_thing(thing_id: int):
        return {"id": thing_id}

    return app


def _request_events(caplog) -> list[dict]:
    return [r.event for r in caplog.records if r.name == "stitch.core.observability.request"]


def test_emits_summary_and_sets_request_id_header(caplog) -> None:
    client = TestClient(_make_app())
    with caplog.at_level(logging.INFO, logger="stitch.core.observability.request"):
        response = client.get("/things/42")

    assert response.status_code == 200
    request_id = response.headers["X-Request-ID"]
    assert request_id

    events = _request_events(caplog)
    assert len(events) == 1
    event = events[0]
    assert event["request_id"] == request_id
    assert event["method"] == "GET"
    assert event["route"] == "/things/{thing_id}"
    assert event["status_code"] == 200
    assert event["duration_ms"] >= 0
    assert event["scenario"] is None


def _make_routed_app() -> FastAPI:
    """An app shaped like Stitch: a plain route, an included v1 router, a mounted v2 app."""

    def record_route() -> dict:
        return {"route_var": mw.route_var.get()}

    app = FastAPI()
    app.add_middleware(RequestContextMiddleware)

    @app.get("/health")
    async def health():
        return record_route()

    v1 = APIRouter()

    @v1.get("/oil-gas-fields/{id}")
    async def v1_field(id: int):
        return record_route()

    app.include_router(v1, prefix="/api/v1")

    v2_fields = APIRouter()

    @v2_fields.get("/oil-gas-fields/{id}")
    async def v2_field(id: int):
        return record_route()

    v2 = FastAPI()
    v2.include_router(v2_fields)
    app.mount("/api/v2", v2)

    return app


@pytest.mark.parametrize(
    ("url", "expected_route"),
    [
        ("/health", "/health"),
        ("/api/v1/oil-gas-fields/7", "/api/v1/oil-gas-fields/{id}"),
        ("/api/v2/oil-gas-fields/7", "/api/v2/oil-gas-fields/{id}"),
    ],
)
def test_route_template_for_plain_included_and_mounted_routes(caplog, url, expected_route) -> None:
    client = TestClient(_make_routed_app())
    with caplog.at_level(logging.INFO, logger="stitch.core.observability.request"):
        response = client.get(url)

    assert response.status_code == 200
    assert response.json() == {"route_var": expected_route}
    assert _request_events(caplog)[-1]["route"] == expected_route


@pytest.mark.parametrize(
    ("url", "expected_route"),
    [
        ("/no/such/route", "/no/such/route"),
        ("/api/v2/no-such-route", "/api/v2"),
    ],
)
def test_route_template_when_no_route_matches(caplog, url, expected_route) -> None:
    client = TestClient(_make_routed_app())
    with caplog.at_level(logging.INFO, logger="stitch.core.observability.request"):
        response = client.get(url)

    assert response.status_code == 404
    assert _request_events(caplog)[-1]["route"] == expected_route


def test_scenario_header_is_captured_and_truncated(caplog) -> None:
    client = TestClient(_make_app())
    with caplog.at_level(logging.INFO, logger="stitch.core.observability.request"):
        client.get("/things/1", headers={"X-Stitch-Perf-Scenario": "x" * 200})

    assert len(_request_events(caplog)[-1]["scenario"]) == 80


def test_subclass_hooks_add_fields(caplog) -> None:
    finished: list[object] = []

    class WithExtras(RequestContextMiddleware):
        def on_request_start(self, request):
            return {"widgets": 3}

        def request_log_fields(self, state):
            return {"widget_count": state["widgets"]}

        def on_request_finish(self, state):
            finished.append(state)

    client = TestClient(_make_app(WithExtras))
    with caplog.at_level(logging.INFO, logger="stitch.core.observability.request"):
        client.get("/things/7")

    assert _request_events(caplog)[-1]["widget_count"] == 3
    assert finished == [{"widgets": 3}]


def test_context_vars_reset_after_request() -> None:
    client = TestClient(_make_app())
    client.get("/things/1")
    assert mw.request_id_var.get() is None
    assert mw.route_var.get() is None
    assert mw.scenario_var.get() is None


@pytest.mark.parametrize("raising_hook", ["on_request_start", "request_log_fields"])
def test_context_vars_reset_when_a_hook_raises(raising_hook) -> None:
    class Boom(RequestContextMiddleware):
        def on_request_start(self, request):
            if raising_hook == "on_request_start":
                raise RuntimeError("boom")
            return None

        def request_log_fields(self, state):
            if raising_hook == "request_log_fields":
                raise RuntimeError("boom")
            return {}

    client = TestClient(_make_app(Boom))
    with pytest.raises(RuntimeError, match="boom"):
        client.get("/things/1")

    assert mw.request_id_var.get() is None
    assert mw.route_var.get() is None
    assert mw.scenario_var.get() is None


def test_middleware_import_without_starlette_points_at_asgi_extra(monkeypatch) -> None:
    monkeypatch.delitem(sys.modules, "stitch.core.observability.middleware", raising=False)
    monkeypatch.delitem(
        sys.modules, "stitch.core._internal.observability.middleware", raising=False
    )
    for name in list(sys.modules):
        if name == "starlette" or name.startswith("starlette."):
            monkeypatch.delitem(sys.modules, name, raising=False)
    monkeypatch.setitem(sys.modules, "starlette", None)

    with pytest.raises(ModuleNotFoundError, match=r"rmi-stitch-core\[asgi\]"):
        importlib.import_module("stitch.core.observability.middleware")
