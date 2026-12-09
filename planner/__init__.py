"""Kenari production planner. Milestone 2 entry point: plan_day()."""
from .client import ApiClient
from .production import build_draft
from .validate import validate


def plan_day(client, outages=None, scrap=None, allow_prebuild=False, max_attempts=3, arrivals=None, master=None, briefing=None,
             bom=None, purchases=None, run_caps=None):
    """Read /master and /briefing, build a draft for the open day and validate it by dry run.
    outages: {station: minutes lost today} from a confirmed source (e.g. a parsed message).
    bom: effective BOM today (ECNs); purchases: proposed purchases (Milestone 3) dry-run with the runs;
    run_caps: {(order, station): max qty} e.g. work deferred to protect scarce material.
    Returns draft (with explanations) and validation; never submits a live plan."""
    master = master or client.master()
    briefing = briefing or client.briefing()
    if briefing.get("finished"):
        return dict(ok=False, error="scenario finished", day=briefing.get("day"))
    draft = build_draft(master, briefing, outages=outages, scrap=scrap, allow_prebuild=allow_prebuild, arrivals=arrivals, bom=bom, run_caps=run_caps)
    if purchases:
        draft["plan"]["purchases"] = [dict(material=p["material"], supplier=p["supplier"], qty=p["qty"], expedite=bool(p["expedite"]),
                                            **({"arrival_day": p["arrival_day"]} if p.get("arrival_day") is not None else {})) for p in purchases]
    check = validate(client, draft["plan"], max_attempts=max_attempts)
    # runs = what the dashboard shows: final validated plan with dry-run requested/processed/good per run
    return dict(ok=check["ok"], day=briefing["day"], draft=draft, validation=check, plan=check["plan"],
                runs=check.get("outcomes", []) if check["ok"] else [])


__all__ = ["ApiClient", "build_draft", "validate", "plan_day"]
