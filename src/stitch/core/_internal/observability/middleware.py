import logging
from contextvars import ContextVar
from time import perf_counter
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from opentelemetry import trace

try:
    from starlette.middleware.base import BaseHTTPMiddleware
    from starlette.routing import Match, Mount
except ModuleNotFoundError as exc:
    raise ModuleNotFoundError(
        "stitch.core.observability.middleware requires Starlette; "
        "install it via the extra: rmi-stitch-core[asgi]"
    ) from exc

# FastAPI is optional: the `asgi` extra needs only Starlette. Since FastAPI 0.137,
# `include_router` adds one path-less node to `app.routes`; `iter_route_contexts`
# (public since 0.137.2) expands it into matchable routes with their full paths.
try:
    from fastapi.routing import iter_route_contexts
except ImportError:
    iter_route_contexts = None

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

    from starlette.requests import Request
    from starlette.responses import Response
    from starlette.routing import BaseRoute
    from starlette.types import Scope

_request_logger = logging.getLogger("stitch.core.observability.request")

REQUEST_ID_HEADER = "X-Request-ID"
SCENARIO_HEADER = "X-Stitch-Perf-Scenario"
_SCENARIO_MAX_CHARS = 80

request_id_var: ContextVar[str | None] = ContextVar("stitch_request_id", default=None)
route_var: ContextVar[str | None] = ContextVar("stitch_route", default=None)
scenario_var: ContextVar[str | None] = ContextVar("stitch_scenario", default=None)


def _route_template(request: "Request") -> str:
    return _match_routes(request.app.routes, request.scope, "") or request.url.path


def _matchable_routes(routes: "Sequence[BaseRoute]") -> "Iterable[Any]":
    if iter_route_contexts is None:
        return routes
    return iter_route_contexts(routes)


def _match_routes(routes: "Sequence[BaseRoute]", scope: "Scope", prefix: str) -> str | None:
    for route in _matchable_routes(routes):
        match, child_scope = route.matches(scope)
        if match != Match.FULL:
            continue
        # `iter_route_contexts` wraps every route, mounts included; the wrapper keeps
        # the real route as `original_route` and reports the effective `path`.
        original = getattr(route, "original_route", route)
        if isinstance(original, Mount):
            mount_prefix = prefix + route.path
            inner = _match_routes(original.routes, {**scope, **child_scope}, mount_prefix)
            return inner or mount_prefix
        path = getattr(route, "path", None)
        return prefix + path if path is not None else None
    return None


class RequestContextMiddleware(BaseHTTPMiddleware):
    def on_request_start(self, request: "Request") -> object:
        return None

    def request_log_fields(self, state: object) -> dict:
        return {}

    def on_request_finish(self, state: object) -> None:
        pass

    async def dispatch(self, request: "Request", call_next) -> "Response":
        request_id = uuid4().hex
        route = _route_template(request)
        scenario = request.headers.get(SCENARIO_HEADER)
        if scenario:
            scenario = scenario[:_SCENARIO_MAX_CHARS]

        id_token = request_id_var.set(request_id)
        route_token = route_var.set(route)
        scenario_token = scenario_var.set(scenario)
        try:
            state = self.on_request_start(request)

            span = trace.get_current_span()
            span.set_attribute("stitch.request_id", request_id)
            if scenario:
                span.set_attribute("stitch.scenario", scenario)

            start = perf_counter()
            status_code = 500
            try:
                response = await call_next(request)
                status_code = response.status_code
                response.headers[REQUEST_ID_HEADER] = request_id
                return response
            finally:
                try:
                    event = {
                        "request_id": request_id,
                        "method": request.method,
                        "route": route,
                        "status_code": status_code,
                        "duration_ms": round((perf_counter() - start) * 1000.0, 2),
                        "scenario": scenario,
                    }
                    event.update(self.request_log_fields(state))
                    _request_logger.info("request", extra={"event": event})
                finally:
                    self.on_request_finish(state)
        finally:
            request_id_var.reset(id_token)
            route_var.reset(route_token)
            scenario_var.reset(scenario_token)
