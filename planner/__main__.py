"""python -m planner [--base URL] [--outage S2:480] [--prebuild] [--json]
Drafts today's production plan, validates it by dry run, prints the result. Leaves the day open."""
import argparse
import json
import sys

from app.settings import load_project_env, simulator_url

from . import ApiClient, plan_day


def main(argv=None):
    load_project_env()
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--base", default=simulator_url())
    ap.add_argument("--outage", action="append", default=[], help="confirmed outage STATION[:MINUTES_LOST] (default full day)")
    ap.add_argument("--prebuild", action="store_true", help="allow upstream work that feeds a down station")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    outages = {}
    for x in a.outage:
        s, _, mins = x.partition(":")
        outages[s] = int(mins) if mins else 10 ** 6
    r = plan_day(ApiClient.http(a.base), outages=outages or None, allow_prebuild=a.prebuild)
    if a.json:
        print(json.dumps(r, indent=1)); return 0 if r["ok"] else 1
    if "draft" not in r:
        print("ERROR:", r.get("error")); return 1
    v = r["validation"]
    print(f"Day {r['day']} draft — dry run {'OK' if r['ok'] else 'FAILED: ' + v.get('error', '')} after {len(v['attempts'])} attempt(s). Day left open; nothing submitted.")
    for run in r["plan"]["runs"]:
        print(f"  {run['station']} {run['order']} x{run['qty']}")
    if r["plan"].get("overtime"):
        print("  overtime:", r["plan"]["overtime"])
    print("Why:")
    for w in r["draft"]["explanations"] + v.get("changes", []):
        print("  -", w)
    return 0 if r["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
