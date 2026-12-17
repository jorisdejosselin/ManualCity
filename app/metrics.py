"""Prometheus metrics: how the server is used. Served on METRICS_PORT, a port of its own that the
public web server never exposes. Counters live here, once per process; app.main hands in a snapshot
function for the numbers that are read from disk at scrape time."""

import time
from typing import Callable

from prometheus_client import REGISTRY, Counter, disable_created_metrics, generate_latest, start_http_server
from prometheus_client.core import GaugeMetricFamily

disable_created_metrics()

SIGNUPS = Counter("manualcity_signups", "New accounts.", ["provider"])
SIGNINS = Counter("manualcity_signins", "Sign-ins to an existing account.", ["provider"])
SIGNUPS_REFUSED = Counter("manualcity_signups_refused", "Sign-ups turned away by the daily cap.")
DELETIONS = Counter("manualcity_account_deletions", "Accounts deleted by their owner.")
UPLOADS = Counter("manualcity_uploads", "Manuals added.", ["kind"])  # pdf, url, scan
SEARCHES = Counter("manualcity_searches", "Searches.", ["via"])  # web, mcp
MCP_CALLS = Counter("manualcity_mcp_tool_calls", "MCP tool calls.", ["tool"])
RESPONSES = Counter("manualcity_http_responses", "HTTP responses.", ["area", "status"])  # status: 2xx..5xx

SNAPSHOT_TTL = 300
_snapshot: Callable[[], dict[str, float]] | None = None
_cache: tuple[float, dict[str, float]] = (0.0, {})

GAUGES = {
    "users": "Accounts.",
    "active_users_1d": "Accounts that used the server in the last day.",
    "active_users_7d": "Accounts that used the server in the last 7 days.",
    "active_users_30d": "Accounts that used the server in the last 30 days.",
    "manuals": "Manuals stored, over all libraries.",
    "stored_bytes": "Bytes on disk, over all libraries.",
}


def set_snapshot(fn: Callable[[], dict[str, float]]) -> None:
    global _snapshot, _cache
    _snapshot, _cache = fn, (0.0, {})


class _Snapshot:
    def collect(self):
        global _cache
        if _snapshot is None:
            return
        if time.monotonic() - _cache[0] > SNAPSHOT_TTL or not _cache[1]:
            _cache = (time.monotonic(), _snapshot())
        for name, value in _cache[1].items():
            yield GaugeMetricFamily(f"manualcity_{name}", GAUGES[name], value=value)


REGISTRY.register(_Snapshot())
_server_port: int | None = None


def serve(port: int) -> None:
    """Start the metrics HTTP server once per process."""
    global _server_port
    if _server_port is None:
        start_http_server(port)
        _server_port = port


def render() -> str:
    return generate_latest(REGISTRY).decode()


def area(path: str) -> str:
    if path.startswith("/mcp"):
        return "mcp"
    if path.startswith("/api/"):
        return "api"
    if path.startswith(("/auth/", "/login", "/logout", "/authorize", "/token", "/register", "/revoke", "/.well-known/")):
        return "auth"
    return "web"
