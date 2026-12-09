"""Read-and-dry-run client for the simulator API.

Milestone 1 deliberately has no method that submits a live plan: `/plan` is only
ever called with `?dry_run=1`, so the simulator day stays open for review.
"""
import json
import urllib.error
import urllib.request

from app.settings import simulator_http_timeout

def http_transport(base, timeout=10):
    base = base.rstrip("/")

    def call(method, path, body=None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(base + path, data=data, method=method, headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            try:
                return json.load(e)
            except Exception:
                return {"error": f"HTTP {e.code} on {method} {path}"}

    return call


def flask_transport(app):
    """In-process transport over a Flask app's test client (used by tests)."""
    tc = app.test_client()

    def call(method, path, body=None):
        r = tc.open(path, method=method, json=body)
        return r.get_json()

    return call


class ApiClient:
    def __init__(self, transport):
        self._call = transport

    @classmethod
    def http(cls, base="http://localhost:8090"):
        return cls(http_transport(base, timeout=simulator_http_timeout(default=10)))

    def master(self):
        return self._call("GET", "/master")

    def briefing(self):
        return self._call("GET", "/briefing")

    def dry_run(self, plan):
        return self._call("POST", "/plan?dry_run=1", plan)
