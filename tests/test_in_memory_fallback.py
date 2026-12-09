import itertools
import threading

from fastapi import FastAPI
from starlette.requests import Request
from starlette.responses import PlainTextResponse
from starlette.testclient import TestClient

from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from slowapi.middleware import SlowAPIASGIMiddleware, SlowAPIMiddleware
from slowapi.util import get_remote_address


def _limiter(**kwargs):
    kwargs.setdefault("key_func", get_remote_address)
    kwargs.setdefault("storage_uri", "memory://")
    kwargs.setdefault("in_memory_fallback_enabled", True)
    return Limiter(**kwargs)


def _hanging_primary_hit(limiter):
    """First primary hit blocks, then every primary hit fails. Fallback is untouched."""
    first_call_waiting = threading.Event()
    release_first_call = threading.Event()
    calls = itertools.count()

    def hit(*args, **kwargs):
        if next(calls) == 0:
            first_call_waiting.set()
            release_first_call.wait(5)
        raise ConnectionError("Redis is unreachable")

    limiter._limiter.hit = hit
    # The stand-in never comes back. Without this, a slow run can treat the
    # memory storage as recovered and send the in-flight request to it again.
    limiter._storage.check = lambda: False
    return first_call_waiting, release_first_call


def _statuses_for_racing_requests(app):
    first_call_waiting, release_first_call = _hanging_primary_hit(app.state.limiter)
    results = {}

    def request(name):
        with TestClient(app, raise_server_exceptions=False) as client:
            results[name] = client.get("/").status_code

    in_flight = threading.Thread(target=request, args=("in_flight",))
    in_flight.start()
    assert first_call_waiting.wait(5)
    request("later")
    release_first_call.set()
    in_flight.join(5)
    assert not in_flight.is_alive()
    return results


def _decorated_app():
    limiter = _limiter()
    app = FastAPI()
    app.state.limiter = limiter
    app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)

    @app.get("/")
    @limiter.limit("10/minute")
    def index(request: Request):
        return PlainTextResponse("ok")

    return app


def _middleware_app(middleware):
    limiter = _limiter(default_limits=["10/minute"])
    app = FastAPI()
    app.state.limiter = limiter
    app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)
    app.add_middleware(middleware)

    @app.get("/")
    def index():
        return PlainTextResponse("ok")

    return app


def test_in_flight_decorator_request_falls_back():
    results = _statuses_for_racing_requests(_decorated_app())

    assert results["later"] == 200
    assert results["in_flight"] == 200


def test_in_flight_middleware_request_falls_back():
    results = _statuses_for_racing_requests(_middleware_app(SlowAPIMiddleware))

    assert results["later"] == 200
    assert results["in_flight"] == 200


def test_in_flight_asgi_middleware_request_falls_back():
    results = _statuses_for_racing_requests(_middleware_app(SlowAPIASGIMiddleware))

    assert results["later"] == 200
    assert results["in_flight"] == 200


def test_fallback_storage_failure_is_reraised():
    app = _decorated_app()
    limiter = app.state.limiter

    def hit(*args, **kwargs):
        raise ConnectionError("Redis is unreachable")

    limiter._limiter.hit = hit
    limiter._fallback_limiter.hit = hit

    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.get("/")

    assert response.status_code == 500


def test_fallback_storage_failure_can_be_swallowed():
    limiter = _limiter(swallow_errors=True)
    app = FastAPI()
    app.state.limiter = limiter
    app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)

    @app.get("/")
    @limiter.limit("10/minute")
    def index(request: Request):
        return PlainTextResponse("ok")

    def hit(*args, **kwargs):
        raise ConnectionError("Redis is unreachable")

    limiter._limiter.hit = hit
    limiter._fallback_limiter.hit = hit

    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.get("/")

    assert response.status_code == 200


def test_one_check_keeps_using_the_storage_it_started_on():
    limiter = _limiter()
    app = FastAPI()
    app.state.limiter = limiter
    app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)

    @app.get("/")
    @limiter.limit("10/minute")
    @limiter.limit("20/minute")
    def index(request: Request):
        return PlainTextResponse("ok")

    primary_hits = []

    def hit(*args, **kwargs):
        primary_hits.append("primary")
        # A peer notices the outage between the two limits of this request.
        limiter._storage_dead = True
        return True

    limiter._limiter.hit = hit

    with TestClient(app) as client:
        response = client.get("/")

    assert response.status_code == 200
    assert primary_hits == ["primary", "primary"]


def test_header_lookup_falls_back_when_primary_fails_after_peer():
    limiter = _limiter(headers_enabled=True)
    app = FastAPI()
    app.state.limiter = limiter
    app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)

    @app.get("/")
    @limiter.limit("10/minute")
    def index(request: Request):
        return PlainTextResponse("ok")

    def get_window_stats(*args, **kwargs):
        limiter._storage_dead = True
        raise ConnectionError("Redis is unreachable")

    limiter._limiter.get_window_stats = get_window_stats

    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.get("/")

    assert response.status_code == 200
    assert response.headers["X-RateLimit-Limit"] == "10"
