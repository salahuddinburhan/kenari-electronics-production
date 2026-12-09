"""Test harness: in-process simulator API, and a replay of the unmodified baseline client up to a day.
The baseline submits live plans for the replayed days only; the planner itself never does."""
import io
import json
import os
import runpy
import sys
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "app"))
sys.path.insert(0, ROOT)
os.environ.setdefault("ALLOW_RESET", "1")
os.environ.setdefault("MODE", "manual")

import server  # noqa: E402  (app/server.py)
from planner import ApiClient  # noqa: E402
from planner.client import flask_transport  # noqa: E402


class _Stop(Exception):
    pass


def fresh(scenario="practice1.json"):
    tc = server.app.test_client()
    if isinstance(scenario, dict):  # an in-memory scenario variant (tests only)
        import copy
        from sim import Sim
        with server.lock:
            server.state.update(sim=Sim(copy.deepcopy(scenario)), submitted=False, mode="manual")
            server.state.pop("pending", None)
    else:
        assert tc.post("/reset", json={"scenario": scenario}).get_json()["ok"]
    server.state["mode"] = "manual"
    return ApiClient(flask_transport(server.app))


def replay_baseline_to(day, scenario="practice1.json"):
    """Reset, then let baseline_client.py plan live until the briefing reaches `day`."""
    client = fresh(scenario)
    tc = server.app.test_client()
    real = urllib.request.urlopen

    def fake(req, *a, **k):
        path = req.full_url.split("localhost:8090", 1)[1]
        body = json.loads(req.data) if req.data else None
        r = tc.open(path, method="POST" if req.data else "GET", json=body)
        data = r.get_json()
        if path == "/briefing" and data["day"] >= day:
            raise _Stop()
        return io.BytesIO(json.dumps(data).encode())

    urllib.request.urlopen = fake
    argv = sys.argv
    try:
        sys.argv = ["baseline_client.py", "http://localhost:8090"]
        runpy.run_path(os.path.join(ROOT, "baseline_client.py"))
    except _Stop:
        pass
    finally:
        urllib.request.urlopen, sys.argv = real, argv
    return client
