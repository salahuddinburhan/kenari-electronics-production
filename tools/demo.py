"""Demo helper for the live simulator (practice controls must be on: ALLOW_RESET=1).
  prepare  : reset to practice1 without its Day 6 S2 event, replay the baseline to Day 6 (S2 healthy)
  breakdown: inject the S2 reflow-oven breakdown (same loss and message as practice1 E046)
  delay    : inject a KL Trade delivery delay hitting today's arrivals
Usage: .venv/bin/python tools/demo.py prepare|breakdown|delay [--sim http://localhost:8090]"""
import argparse, io, json, os, runpy, sys, urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from app.settings import load_project_env, simulator_http_timeout, simulator_url

DEMO = "practice1_s2_demo.json"
EVENTS = {
    "breakdown": {"type": "breakdown", "station": "S2", "loss": {"6": 480, "7": 480, "8": 240},
                  "message": {"text": "S2 reflow oven: heater zone 3 fault overnight. Technician thinks about 2 days, waiting for spare part from supplier. Will update. Oven is DOWN.", "from": "Maintenance", "channel": "MES alert"}},
    "delay": {"type": "supplier_delay", "supplier": "KLTRADE", "arr_from": 6, "arr_to": 6, "delay_days": 2,
              "message": {"text": "KL Trade: lorry broke down on the highway. All deliveries due Day 6 will arrive Day 8. Sorry!", "from": "Purchasing inbox", "channel": "Email"}},
}


def call(base, path, body=None):
    req = urllib.request.Request(base + path, data=json.dumps(body).encode() if body is not None else None, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=simulator_http_timeout()) as response:
        return json.load(response)


def prepare(base, day=6):
    src = json.load(open(os.path.join(ROOT, "scenarios", "practice1.json")))
    src["events"] = [e for e in src["events"] if e["id"] != "E046"]
    src["name"] += " (demo: S2 breakdown injected live)"
    json.dump(src, open(os.path.join(ROOT, "scenarios", DEMO), "w"))
    call(base, "/reset", {"scenario": DEMO})

    class Stop(Exception): pass
    real = urllib.request.urlopen
    def guarded(req, *a, **k):
        r = real(req, *a, **k)
        if req.full_url.endswith("/briefing"):
            data = json.load(r)
            if data["day"] >= day: raise Stop()
            return io.BytesIO(json.dumps(data).encode())
        return r
    urllib.request.urlopen = guarded
    sys.argv = ["baseline_client.py", base]
    try:
        runpy.run_path(os.path.join(ROOT, "baseline_client.py"))
    except Stop:
        pass
    finally:
        urllib.request.urlopen = real
    print("simulator at day", call(base, "/briefing")["day"])


if __name__ == "__main__":
    load_project_env()
    ap = argparse.ArgumentParser()
    ap.add_argument("step", choices=["prepare", "breakdown", "delay"])
    ap.add_argument("--sim", default=simulator_url())
    a = ap.parse_args()
    if a.step == "prepare":
        prepare(a.sim)
    else:
        print(call(a.sim, "/inject", EVENTS[a.step]))
