"""Worker liveness via Redis heartbeats.

A worker that has hung (deadlocked, stuck on a dead connection) still looks
"running" to Docker/ECS. Each long-running service calls `beat("name")` from
its main loop; the key expires if the loop stops, and the container
healthcheck (`python -m reo_common.heartbeat check name`) fails, so the
orchestrator restarts it."""

from __future__ import annotations

import sys
import time

from .config import get_settings

KEY = "reo:heartbeat:{name}"
TTL_SECONDS = 120
_MIN_INTERVAL = 5.0
_last: dict[str, float] = {}
_client = None


def _redis():
    global _client
    if _client is None:
        import redis

        _client = redis.from_url(get_settings().redis_url, socket_connect_timeout=2, socket_timeout=2)
    return _client


def beat(name: str) -> None:
    """Cheap to call every loop iteration: writes at most once per 5 seconds
    and never raises (a Redis hiccup must not take a worker down)."""
    now = time.monotonic()
    if now - _last.get(name, 0.0) < _MIN_INTERVAL:
        return
    _last[name] = now
    try:
        _redis().set(KEY.format(name=name), str(int(time.time())), ex=TTL_SECONDS)
    except Exception:
        pass


def is_alive(name: str) -> bool:
    try:
        return bool(_redis().exists(KEY.format(name=name)))
    except Exception:
        return False


def start_worker_health_server(port_env: str = "PORT", default_port: int = 8080) -> None:
    """Starts a lightweight background HTTP health server.
    
    Required for Google Cloud Run (and Kubernetes HTTP probes), which verifies
    liveness by probing the container's bound port. Never blocks or interferes
    with the worker's own event loop."""
    import http.server
    import os
    import threading

    raw_port = os.environ.get(port_env, str(default_port))
    try:
        port = int(raw_port)
    except ValueError:
        port = default_port

    class _HealthHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.end_headers()
            self.wfile.write(b"OK\n")

        def log_message(self, format, *args):
            pass

    def _serve():
        try:
            server = http.server.HTTPServer(("0.0.0.0", port), _HealthHandler)
            server.serve_forever()
        except Exception:
            pass

    t = threading.Thread(target=_serve, daemon=True, name="worker-health-server")
    t.start()



if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "check":
        sys.exit(0 if is_alive(sys.argv[2]) else 1)
    print("usage: python -m reo_common.heartbeat check <service-name>")
    sys.exit(2)
