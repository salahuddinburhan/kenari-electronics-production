"""Exercise authenticated live updates against an isolated, threaded localhost dashboard."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from http.cookiejar import CookieJar
import json
import logging
import math
import secrets
from threading import Barrier, Thread
import time
from urllib.error import HTTPError
from urllib.request import HTTPCookieProcessor, Request, build_opener

from evaluate_milestone4 import FactExtractor, PlanningService, SAMPLE, config, flask_transport, replay_baseline_to, server
from dashboard.server import create_app
from werkzeug.serving import make_server


def run(viewer_count):
    replay_baseline_to(6)
    transport = flask_transport(server.app)
    cfg = dict(config(), enabled=True, trace="")

    def timed_out_model(system, text):
        time.sleep(0.1)  # simulated failure during the burst, with no provider traffic
        raise TimeoutError("benchmark timeout")

    svc = PlanningService(transport, extractor=FactExtractor(transport("GET", "/master"), model_call=timed_out_model, cfg=cfg))
    svc.refresh()
    previous = svc.latest()["id"]
    token = secrets.token_urlsafe(24)
    users = {f"viewer-{i}": dict(name=f"viewer-{i}", role="viewer", token=token) for i in range(viewer_count)}
    users.update({f"planner-{i}": dict(name=f"planner-{i}", role="planner", token=token) for i in range(2)})
    logging.getLogger("werkzeug").setLevel(logging.ERROR)
    http = make_server("127.0.0.1", 0, create_app(svc, users=users), threaded=True)
    thread = Thread(target=http.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{http.server_port}"
    ready = Barrier(viewer_count + 1, timeout=12)
    decision_barrier = Barrier(2, timeout=5)
    start = None

    def request(opener, path, data=None):
        req = Request(base + path, data=None if data is None else json.dumps(data).encode(),
                      headers={"Content-Type": "application/json"})
        with opener.open(req, timeout=12) as response:
            return json.load(response)

    def login(name):
        opener = build_opener(HTTPCookieProcessor(CookieJar()))
        request(opener, "/api/login", {"name": name, "token": token})
        return opener

    def view(i):
        opener = login(f"viewer-{i}")
        with opener.open(base + "/api/stream", timeout=12) as stream:
            assert stream.readline().startswith(b"event: state")
            ready.wait()
            for line in stream:
                if line.startswith(b"data:"):
                    state = request(opener, "/api/state")
                    review = state["review"]
                    if state["status"] == "ready" and review["ok"] and review["revision"] > previous:
                        return (time.perf_counter() - start) * 1000
            raise RuntimeError("Viewer disconnected before receiving the revised draft.")

    def approve(i):
        opener = login(f"planner-{i}")
        revision = request(opener, "/api/state")["review"]
        decision_barrier.wait()
        try:
            request(opener, "/api/approve", {"revision": revision["revision"], "day": revision["day"]})
            return 200
        except HTTPError as error:
            return error.code

    simulator = server.app.test_client()
    events = [
        {"type": "supplier_delay", "supplier": "KLTRADE", "arr_from": 6, "arr_to": 6, "delay_days": 2,
         "message": {"text": SAMPLE[1][1], "from": "Purchasing", "channel": "email"}},
        {"type": "breakdown", "station": "S5", "loss": {"6": 720},
         "message": {"text": "S5 is down after a test fixture fault.", "from": "Maintenance", "channel": "email"}},
        *({"type": "new_order", "order": {"id": f"LOAD-{i}", "product": "SA700", "qty": 40,
                                         "due": 6, "penalty": 900, "rush": True}} for i in range(4)),
    ]
    try:
        with ThreadPoolExecutor(max_workers=viewer_count) as pool:
            sessions = [pool.submit(view, i) for i in range(viewer_count)]
            ready.wait()
            start = time.perf_counter()
            notices = []
            for event in events:
                reply = simulator.post("/inject", json=event)
                assert reply.status_code == 200, reply.get_json()
                notices.append(("event_injected", reply.get_json(), time.time()))
            svc.process(notices)
            times = sorted(session.result(timeout=12) for session in sessions)
        with ThreadPoolExecutor(max_workers=2) as pool:
            approvals = sorted(pool.map(approve, range(2)))
        assert approvals == [200, 409], approvals
        assert transport("GET", "/briefing")["day"] == 7
        fallback = [e for e in svc.extractions.values() if e.get("ai_outcome") == "timeout"]
        assert any(e["outcome"] == "rules" for e in fallback)
        return {
            "endpoint": "Event burst to each signed-in client's verified /api/state over localhost SSE and HTTP",
            "viewers": viewer_count, "burst_events": len(events), "revisions_created": svc.latest()["id"] - previous,
            "p95_ms": round(times[math.ceil(0.95 * viewer_count) - 1], 1),
            "max_ms": round(times[-1], 1), "within_10_seconds": sum(t <= 10000 for t in times),
            "rules_fallback_messages": len(fallback), "concurrent_approval_http": approvals,
        }
    finally:
        http.shutdown()
        http.server_close()
        thread.join()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--viewers", type=int, default=24)
    args = parser.parse_args()
    if args.viewers < 1:
        parser.error("--viewers must be positive")
    print(json.dumps(run(args.viewers), indent=2))
