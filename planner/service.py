"""Event-driven planning service (Milestone 2).

simulator events -> refresh /briefing -> extract facts from new messages (AI, validated, with fallback)
-> planning inputs -> plan_day (draft + dry run) -> revision for review -> planner approves -> live /plan.
"""
import concurrent.futures as cf
import hashlib
import json
import math
import queue
import threading
import time
import urllib.request

from . import plan_day
from .client import ApiClient
from .production import build_draft
from .extract import FactExtractor

STATIONS = ["S1", "S2", "S3", "S4", "S5", "S6"]


def _sig(obj):
    return hashlib.sha256(json.dumps(obj, sort_keys=True, default=str).encode()).hexdigest()[:16]


class PlanningService:
    def __init__(self, transport, base_url=None, extractor=None, model_call=None, refresh_every=15):
        self.call = transport
        self.client = ApiClient(transport)
        self.base_url = base_url
        self.lock = threading.RLock()
        self.q = queue.Queue(maxsize=32)          # bounded: bursts coalesce into one refresh
        self.listeners = []
        self.refresh_every = refresh_every
        self.master = self.client.master()
        self.extractor = extractor or FactExtractor(self.master, model_call=model_call)
        self.pool = cf.ThreadPoolExecutor(max_workers=4)
        self.version = 0
        self.history = None  # None = history/ files; tests may pass their own statistics
        self._reset()

    # ------------------------------------------------------------------ state
    def _reset(self):
        self.day = None
        self.messages, self.extractions, self.issues = {}, {}, {}
        self.revisions, self.rejections, self.later_warnings, self.order_changes = [], [], [], []
        self.submission = None
        self.submitting = False
        self.status, self.status_text = "idle", "Waiting for the simulator."
        self.prev_orders, self.day_result, self.last_missed = None, None, None
        self.briefing = None
        self.previous_submission = None

    def latest(self):
        return self.revisions[-1] if self.revisions else None

    # ------------------------------------------------------------------ events
    def notify(self, event, data=None, received_at=None):
        try:
            self.q.put_nowait((event, data or {}, received_at or time.time()))
        except queue.Full:
            pass  # a refresh is already pending; it will read the latest briefing

    def start(self):
        threading.Thread(target=self._worker, daemon=True).start()
        if self.base_url:
            threading.Thread(target=self._listen, daemon=True).start()
        self.notify("startup")

    def _listen(self):
        """Follow the simulator's server-sent events; reconnect and reconcile on failure."""
        backoff = 1
        while True:
            try:
                with urllib.request.urlopen(self.base_url.rstrip("/") + "/events/stream", timeout=60) as r:
                    backoff, ev, data = 1, None, ""
                    self.notify("reconnect")
                    for raw in r:
                        line = raw.decode().rstrip("\n")
                        if line.startswith("event:"):
                            ev = line[6:].strip()
                        elif line.startswith("data:"):
                            data = line[5:].strip()
                        elif line == "" and ev:
                            if ev != "hello":
                                self.notify(ev, json.loads(data or "{}"))
                            ev, data = None, ""
            except Exception:
                time.sleep(backoff)
                backoff = min(backoff * 2, 10)

    def _worker(self):
        while True:
            try:
                item = self.q.get(timeout=self.refresh_every)
            except queue.Empty:
                item = ("poll", {}, time.time())
            items = [item]
            while True:
                try:
                    items.append(self.q.get_nowait())
                except queue.Empty:
                    break
            try:
                self.process(items)
            except Exception as e:  # keep the service alive; surface the failure
                with self.lock:
                    self.status, self.status_text = "failed", f"Plan could not be verified: {type(e).__name__}: {e}"
                    self.publish()

    def process(self, items):
        """Handle a batch of simulator notifications with one briefing refresh."""
        names = [i[0] for i in items]
        t0 = min(i[2] for i in items)
        if "reset" in names:
            with self.lock:
                self._reset()
        if "plan_missed" in names:
            self.last_missed = next(i[1] for i in items if i[0] == "plan_missed")
        self.refresh(reason=",".join(sorted(set(names))), event_at=t0)

    # ------------------------------------------------------------------ refresh
    def refresh(self, reason="manual", event_at=None):
        event_at = event_at or time.time()
        b = self.client.briefing()
        with self.lock:
            self.briefing = b
            if b.get("finished"):
                self.status, self.status_text = "finished", "Scenario finished."
                self.day = b["day"]; self.publish(); return
            if self.day is not None and b["day"] != self.day:
                self._close_day(b)
            self.day = b["day"]
            new = [m for m in b.get("inbox", []) if m["id"] not in self.messages]
            for m in new:
                self.messages[m["id"]] = dict(m, seen_day=b["day"], received_at=event_at)
            if self.latest() and self.status in ("ready", "rejected"):
                self.status, self.status_text = "recalculating", "New update received. Checking the revised plan."
                self.publish()
        self._extract(new, b)
        with self.lock:
            self._order_book(b)
            self._build_issues(b)
            inputs = self._inputs(b)
            bought = {p["material"] for p in inputs["purchases"]}
            for it in self.issues.values():  # a delay drives today's draft if it removes an arrival expected today or forces a purchase
                if it["kind"] == "supplier_delay":
                    ids = {x["id"] for x in it["sources"]}
                    it["drives"] = any(set(p["sources"]) & ids and (p["promised_arrival"] == b["day"] and p["expected"] != b["day"] or p["material"] in bought)
                                       for p in inputs["pos"].values())
                elif it["kind"] in ("ecn", "quality_hold"):
                    m = (it.get("fact") or {}).get("material")
                    it["drives"] = it["drives"] or (m in bought) or (it["kind"] == "ecn" and bool(inputs["bom"]))
            sig = _sig([b["day"], b["orders"], b["stock"], b["station_status"], b["purchase_orders"], inputs["planning"]])
            last = self.latest()
            if self.submission and self.submission["day"] == b["day"]:
                if sig != self.submission["sig"]:
                    self._after_submission(b, inputs, sig)
                self.status = "submitted"; self.publish(); return
            if last and last["sig"] == sig and last["ok"] and not last.get("stale") and self._still_valid(last):
                before = (self.status, len(self.issues))
                self.status = "rejected" if last.get("rejected") else "ready"
                self.status_text = "" if self.status == "ready" else "This draft was not submitted."
                if reason != "poll" or before != (self.status, len(self.issues)):
                    self.publish()
                return  # only warnings changed: approval is not interrupted
        self._new_revision(b, inputs, sig, event_at, reason)

    def _extract(self, new, b):
        futs = {self.pool.submit(self.extractor.extract, m, b["day"], b["last_day"]): m["id"] for m in new}
        if not futs:
            return
        done, _ = cf.wait(futs, timeout=self.extractor.cfg["timeout"] + 2)
        with self.lock:
            for f, mid in futs.items():
                self.extractions[mid] = f.result() if f in done else dict(facts=[], outcome="timeout", problems=["extraction exceeded the time limit"])

    def _close_day(self, b):
        prev = self.day
        if self.submission and self.submission["day"] == prev:
            self.day_result = f"Day {prev} ran the submitted plan (revision {self.submission['revision']})."
        elif self.last_missed:
            self.day_result = f"Day {prev} ran idle: no plan was submitted before cutoff."
        else:
            self.day_result = f"Day {prev} closed."
        self.revisions, self.later_warnings, self.order_changes, self.last_missed = [], [], [], None
        self.previous_submission = self.submission
        self.submission = None

    # ------------------------------------------------------------------ order book
    def _order_book(self, b):
        cur = {o["id"]: o for o in b["orders"]}
        if self.prev_orders is None:
            for o in b["orders"]:
                if o["received_day"] == b["day"]:
                    self.order_changes.append(dict(order=o["id"], kind="rush" if o["rush"] else "new", text=f"{'Rush' if o['rush'] else 'New'} order {o['id']}: {o['qty']} {o['product']} due day {o['due']} (RM {o['penalty_per_day']}/day late)."))
        else:
            for oid, o in cur.items():
                p = self.prev_orders.get(oid)
                if p is None:
                    self.order_changes.append(dict(order=oid, kind="rush" if o["rush"] else "new", text=f"{'Rush' if o['rush'] else 'New'} order {oid}: {o['qty']} {o['product']} due day {o['due']} (RM {o['penalty_per_day']}/day late)."))
                elif (p["qty"], p["due"]) != (o["qty"], o["due"]):
                    self.order_changes.append(dict(order=oid, kind="change", text=f"{oid} changed: qty {p['qty']}→{o['qty']}, due day {p['due']}→{o['due']}."))
            for oid, p in self.prev_orders.items():
                if oid not in cur and b["day"] == self.day:
                    last = sorted(p["wip"])[-1]
                    if p["wip"][last] < p["qty"]:
                        self.order_changes.append(dict(order=oid, kind="cancel", text=f"{oid} cancelled or closed before completion."))
        self.prev_orders = cur

    # ------------------------------------------------------------------ issues and planning inputs
    def _facts(self):
        for mid, ex in self.extractions.items():
            for f in ex.get("facts", []):
                yield self.messages[mid], f

    @staticmethod
    def _applies(f, msg, day):
        if f.get("affected_days"):
            return day in f["affected_days"]
        if f.get("restart_confirmed") or f.get("station_state") == "up":
            return False
        est = f.get("estimated_days")
        start = msg["day"]
        return start <= day < start + max(1, math.ceil(est)) if est else day == start

    def _material_facts(self, b):
        """Normalise validated message facts for materials: delay notices, quality holds (dated once), ECNs, and
        outages / scrap by future day."""
        day = b["day"]
        delays, holds, ecns = [], [], []
        for msg, f in self._facts():
            unc = list(f.get("uncertain") or [])
            if f["kind"] == "supplier_delay":
                delays.append(dict(source=msg["id"], msg_day=msg["day"], supplier=f.get("supplier"), material=f.get("material"),
                                   lo=f.get("arrival_from_day"), hi=f.get("arrival_to_day"), delay_days=f.get("delay_days"), uncertain=unc))
            elif f["kind"] == "quality_hold" and f.get("material") and f.get("qty"):
                holds.append(dict(source=msg["id"], material=f["material"], qty=int(f["qty"]), day=f.get("effective_day") or msg["day"], uncertain=unc))
            elif f["kind"] == "ecn" and f.get("product") and (f.get("material") or f.get("replaces_material")):
                prod_bom = {l["material"]: l for l in self.master["products"][f["product"]]["bom"]}
                rem = f.get("replaces_material")
                if rem is None and f.get("material") in prod_bom:
                    rem = f["material"]  # same part, new quantity
                qty = f.get("qty") or (prod_bom.get(rem, {}).get("qty") if rem else None)
                if f.get("material") and not f.get("qty"):
                    unc.append(f"Quantity per unit not stated: assumed {qty or 1}.")
                eff = f.get("effective_day")
                if eff is None:
                    eff = msg["day"]; unc.append("Effective day not stated: assumed the message day.")
                ecns.append(dict(source=msg["id"], product=f["product"], remove=rem, add=f.get("material"), qty=qty or (1 if f.get("material") else None),
                                 station=f.get("station"), effective_day=eff, uncertain=unc))
        horizon = range(day, min(b.get("last_day", day + 20), day + 20) + 1)
        cap = self.master["stations"]
        outages_by_day, scrap_by_day = {}, {}
        for t in horizon:
            for msg, f in self._facts():
                if f["kind"] == "breakdown" and t > day and self._applies(f, msg, t):
                    frac = 1.0 if f.get("station_state") == "down" else (f.get("capacity_fraction_lost") or None)
                    if frac:
                        o = outages_by_day.setdefault(t, {})
                        o[f["station"]] = max(o.get(f["station"], 0), int(round(frac * cap[f["station"]]["capacity_min_per_day"])))
                elif f["kind"] == "yield_drop" and f.get("scrap_rate") and f.get("station") and self._applies(f, msg, t):
                    scrap_by_day.setdefault(t, {})[(f["station"], f["product"]) if f.get("product") else f["station"]] = f["scrap_rate"]
        return dict(delays=delays, holds=holds, ecns=ecns, outages_by_day=outages_by_day, scrap_by_day=scrap_by_day)

    def _material_plan(self, b, mf, outages, scrap):
        """Cached: recomputed only when the briefing state or the parsed facts change."""
        from .materials import material_plan
        obd, sbd = dict(mf["outages_by_day"]), dict(mf["scrap_by_day"])
        if outages:
            obd[b["day"]] = outages
        if scrap:
            sbd[b["day"]] = scrap
        f = dict(mf, outages_by_day=obd, scrap_by_day=sbd)
        key = _sig([id(self.history), b["day"], b.get("last_day"), b["orders"], b["stock"], b["station_status"], b["purchase_orders"],
                    b.get("last_product_on_station"), {k: v for k, v in f.items() if k not in ("outages_by_day", "scrap_by_day")},
                    {str(k): {str(a): c for a, c in v.items()} for k, v in f["outages_by_day"].items()},
                    {str(k): {str(a): c for a, c in v.items()} for k, v in f["scrap_by_day"].items()}])
        hit = getattr(self, "_mp_cache", None)
        if hit and hit[0] == key:
            return hit[1]
        t0 = time.time()
        mp = material_plan(self.master, b, f, hist=self.history)
        mp["compute_s"] = round(time.time() - t0, 3)
        self._mp_cache = (key, mp)
        return mp

    def _inputs(self, b):
        from .materials import bom_today, revise_pos
        from . import history
        day, cap = b["day"], self.master["stations"]
        outages, scrap, arrivals, needs_review = {}, {}, {}, []
        for msg, f in self._facts():
            if f["kind"] == "breakdown" and self._applies(f, msg, day):
                frac = 1.0 if f.get("station_state") == "down" else (f.get("capacity_fraction_lost") or None)
                if frac:
                    outages[f["station"]] = max(outages.get(f["station"], 0), int(round(frac * cap[f["station"]]["capacity_min_per_day"])))
            elif f["kind"] == "yield_drop" and f.get("scrap_rate") and f.get("station") and self._applies(f, msg, day):
                scrap[(f["station"], f["product"]) if f.get("product") else f["station"]] = f["scrap_rate"]
        mf = self._material_facts(b)
        for h in mf["holds"]:
            if h["day"] == day:  # removed by the simulator today, after arrivals; an earlier hold is already in the stock
                arrivals[h["material"]] = arrivals.get(h["material"], 0) - h["qty"]
        revised = revise_pos(self.master, b.get("purchase_orders", []), mf["delays"], day, history.load()["suppliers"])
        pos = {}
        for po in b.get("purchase_orders", []):
            r = revised[po["id"]]
            pos[po["id"]] = dict(po, expected=r["expected"], source=(r["sources"][-1] if r["sources"] else None), sources=r["sources"],
                                 uncertain=r["uncertain"], revised=r["revised"])
            if r["expected"] == day:  # promised today, or revised ETA (from a delay message) is today
                arrivals[po["material"]] = arrivals.get(po["material"], 0) + po["qty"]
            elif po["promised_arrival"] == day and r["expected"] is None and r["sources"]:
                needs_review.append(po["id"])
        bom = bom_today(self.master, mf["ecns"], day)
        mp = self._material_plan(b, mf, outages, scrap) if "orders" in b else None
        purchases = [dict(material=p["material"], supplier=p["supplier"], qty=p["qty"], expedite=p["expedite"], arrival_day=p["arrival_day"])
                     for p in (mp or {}).get("purchases", [])]
        caps = (mp or {}).get("run_caps", {})
        planning = dict(outages=outages, scrap={str(k): v for k, v in scrap.items()}, arrivals=arrivals,
                        bom={k: v for k, v in sorted(bom.items())}, purchases=purchases, caps=sorted(f"{a}|{b_}|{c}" for (a, b_), c in caps.items()))
        return dict(planning=planning, outages=outages, scrap=scrap, arrivals=arrivals, pos=pos, needs_review=needs_review,
                    bom=bom, materials=mp, purchases=purchases, run_caps=caps, mfacts=mf)

    def _build_issues(self, b):
        day = b["day"]
        issues = {}

        def add(key, **kw):
            it = issues.setdefault(key, dict(key=key, sources=[], uncertain=[], drives=False, ai=[]))
            for k, v in kw.items():
                if k in ("sources", "uncertain", "ai"):
                    it[k] += [x for x in v if x not in it[k]]
                elif k == "drives":
                    it["drives"] = it["drives"] or v
                else:
                    it[k] = v
            return it

        for mid, msg in sorted(self.messages.items()):
            ex = self.extractions.get(mid, dict(facts=[], outcome="pending", problems=[]))
            src = dict(id=mid, sender=msg.get("from_"), channel=msg.get("channel"), day=msg["day"], text=msg["text"])
            ai = dict(message=mid, outcome=ex["outcome"], problems=ex.get("problems", []), model=ex.get("model"), prompt_version=ex.get("prompt_version"), latency_ms=ex.get("latency_ms"))
            if not ex["facts"]:
                orders = [c["order"] for c in self.order_changes if c["order"] in msg["text"]]
                if orders:  # the order book already holds the structured change; keep the message as its source
                    for oid in orders:
                        add(("order", oid), kind="order", order=oid, sources=[src], ai=[ai], drives=True)
                    continue
                linked = [st for st in STATIONS if st in msg["text"] and b["station_status"].get(st) != "UP"]
                if linked and ex["outcome"] not in ("ok", "partial"):
                    # not parsed, but it names a station the simulator confirms is affected: show it there
                    for st in linked:
                        add(("station", st), kind="breakdown", station=st, sources=[src], ai=[ai], drives=True,
                            uncertain=["Repair estimate unknown: message not parsed."])
                    continue
                if msg["day"] == day:
                    add(("msg", mid), kind="message", title="Message not converted to facts" if ex["outcome"] != "ok" else "Message with no planning facts",
                        impact=("AI unavailable: read the message; confirmed simulator status is used." if ex["outcome"] not in ("ok", "partial")
                                else "No planning change."), sources=[src], ai=[ai], drives=False)
                continue
            for f in ex["facts"]:
                unc = list(f.get("uncertain") or [])
                if f["kind"] == "breakdown":
                    s = f["station"]
                    est = f.get("estimated_days")
                    if est and not f.get("restart_confirmed"):
                        unc.append(f"Repair estimated at about {est:g} day(s); restart time unconfirmed.")
                    add(("station", s), kind="breakdown", station=s, fact=f, sources=[src], uncertain=unc, ai=[ai],
                        drives=self._applies(f, msg, day) or b["station_status"].get(s) != "UP")
                elif f["kind"] == "supplier_delay":
                    add(("supplier", f.get("supplier"), f.get("material")), kind="supplier_delay", fact=f, sources=[src], uncertain=unc, ai=[ai])
                elif f["kind"] in ("ecn", "quality_hold", "yield_drop"):
                    drives = (self._applies(f, msg, day) if f["kind"] == "yield_drop"
                              else f["kind"] == "quality_hold" and f.get("effective_day") in (None, day))
                    add((f["kind"], f.get("material") or f.get("station"), f.get("product")), kind=f["kind"], fact=f, sources=[src],
                        uncertain=unc, ai=[ai], drives=drives)
                elif f["kind"] == "order_change":
                    add(("ordermsg", mid), kind="order_message", fact=f, sources=[src], uncertain=unc, ai=[ai], drives=False)
        for s in STATIONS:  # confirmed simulator status, independent of AI
            st = b["station_status"].get(s)
            if st != "UP":
                add(("station", s), kind="breakdown", station=s, confirmed=st, drives=True)
        for ch in self.order_changes:
            add(("order", ch["order"]), kind="order", order=ch["order"], order_change=ch["kind"],
                text=ch["text"], drives=True, confirmed="order book")
        self.issues = issues

    # ------------------------------------------------------------------ revisions
    def _new_revision(self, b, inputs, sig, event_at, reason):
        prev = self.latest()
        if prev and prev["ok"]:
            original = {(r["order"], r["station"]): r["requested"] for r in prev["runs"]}
            orig_buy = [dict(p) for p in prev["plan"].get("purchases", [])]
            label = f"Revision {prev['id']}"
        else:  # first draft of the day: same inputs with stations up and no message facts
            up = dict(b, station_status={s: "UP" for s in STATIONS})
            d = build_draft(self.master, up)
            original = {(r["order"], r["station"]): r["qty"] for r in d["plan"]["runs"]}
            orig_buy = []
            label = "Before today's updates"
        r = plan_day(self.client, outages=inputs["outages"] or None, scrap=inputs["scrap"] or None,
                     arrivals=inputs["arrivals"] or None, master=self.master, briefing=b, bom=inputs["bom"] or None,
                     purchases=inputs["purchases"] or None, run_caps=inputs["run_caps"] or None)
        with self.lock:
            rid = (prev["id"] + 1) if prev else 1
            rev = dict(id=rid, day=b["day"], sig=sig, ok=r["ok"], plan=r["plan"], runs=r.get("runs", []), draft=r.get("draft"),
                       validation=r.get("validation", {}), original=original, original_label=label, inputs=inputs,
                       reason=reason, event_at=event_at, ready_at=time.time(), rendered_at=None, issue_keys=[k for k, i in self.issues.items() if i["drives"]],
                       materials=inputs["materials"], purchases=r.get("validation", {}).get("purchases", []), original_purchases=orig_buy)
            self.revisions.append(rev)
            self.revisions = self.revisions[-10:]
            if r["ok"]:
                self.status, self.status_text = "ready", ""
            else:
                self.status = "failed"
                self.status_text = "Plan could not be verified: " + (r.get("error") or r.get("validation", {}).get("error", "unknown"))
            self.publish()

    def _still_valid(self, rev):
        return self._final_check(rev)[0]

    def _final_check(self, rev):
        """Re-run the dry run: a change the briefing does not show (e.g. an unparsed delay) still invalidates the draft.
        Returns (valid, state_seq): the simulator state the check ran against, used as the submit precondition."""
        from .validate import _check_result, run_outcomes
        res = self.client.dry_run(rev["plan"])
        if not isinstance(res, dict) or res.get("error") or _check_result(rev["plan"], res):
            return False, None
        now = [(o["order"], o["station"], o["processed"], o["good"]) for o in run_outcomes(rev["plan"], res)]
        return now == [(o["order"], o["station"], o["processed"], o["good"]) for o in rev["runs"]], res.get("state_seq")

    def _stale(self, rev, text):
        with self.lock:
            rev["stale"] = True  # never approvable again: a fresh draft must be reviewed
            self.status, self.status_text = "recalculating", text
        self.notify("approval_check")

    def _after_submission(self, b, inputs, sig):
        res = self.client.dry_run(self.submission["plan"])
        from .validate import run_outcomes
        hit = [o for o in run_outcomes(self.submission["plan"], res) if o["processed"] < o["requested"]] if "runs" in res else []
        text = "Conditions changed after submission. " + (
            "; ".join(f"{o['order']} {o['station']} would process {o['processed']} of {o['requested']}" for o in hit) if hit else "The submitted plan still runs as planned.")
        self.later_warnings.append(dict(at=time.time(), text=text))
        self.submission["sig"] = sig

    # ------------------------------------------------------------------ decisions
    def approve(self, rev_id, day, user):
        if not user or user.get("role") != "planner":
            return 403, dict(error="Only an authorised planner can approve.")
        with self.lock:
            last = self.latest()
            if self.submitting:
                return 409, dict(error="An approval is already being submitted.")
            if self.submission and self.submission["day"] == day:
                return 409, dict(error=f"Day {day} plan was already submitted.")
            if not last or last["id"] != rev_id or last["day"] != day or last.get("stale"):
                return 409, dict(error="This draft is outdated. Review the latest revision.")
            if self.status != "ready" or not last["ok"]:
                return 409, dict(error=f"Draft is not ready for approval ({self.status}).")
            self.submitting, self.status, self.status_text = True, "submitting", "Submitting the approved plan…"
            self.publish()
        try:
            b = self.client.briefing()
            unseen = [m for m in b.get("inbox", []) if m["id"] not in self.messages]
            inputs = self._inputs(b)
            sig = _sig([b["day"], b["orders"], b["stock"], b["station_status"], b["purchase_orders"], inputs["planning"]])
            valid, seq = self._final_check(last) if b["day"] == day else (False, None)
            if b["day"] != day or unseen or sig != last["sig"] or not valid:
                self._stale(last, "New update received. Checking the revised plan.")
                return 409, dict(error="Plan inputs changed during review; a new revision is being checked.")
            if b.get("state_seq") != seq:
                # something changed between the briefing checked above and the final dry run
                self._stale(last, "New update received during approval. Review the fresh draft.")
                return 409, dict(error="The simulator changed during the approval check; nothing was submitted. Review the fresh draft.")
            # the simulator accepts the plan only if nothing changed since the final dry run (checked under its lock)
            path = "/plan" if seq is None else f"/plan?if_state_seq={seq}"
            res = self.call("POST", path, last["plan"])
            if isinstance(res, dict) and res.get("conflict") == "state_changed":
                self._stale(last, "New update received after the final check. Review the fresh draft.")
                return 409, dict(error="The simulator changed after the final check; nothing was submitted. Review the fresh draft.")
            if not isinstance(res, dict) or res.get("error"):
                with self.lock:
                    self.status, self.status_text = "failed", f"Submission failed: {(res or {}).get('error')}"
                return 502, dict(error=self.status_text)
            with self.lock:
                self.submission = dict(day=day, revision=rev_id, plan=last["plan"], at=time.time(), by=user["name"], sig=sig, atomic=seq is not None,
                                       mode=(b.get("clock") or {}).get("mode", "manual"), result=res)
                self.status = "submitted"
                self.status_text = "Submitted. It runs at cutoff." if res.get("accepted") else f"Submitted and executed for day {day}."
            self.notify("submitted")
            return 200, dict(ok=True, status=self.status_text)
        finally:
            with self.lock:
                self.submitting = False
                self.publish()

    def reject(self, rev_id, day, user, reason=""):
        if not user or user.get("role") != "planner":
            return 403, dict(error="Only an authorised planner can reject.")
        with self.lock:
            last = self.latest()
            if self.submitting or (self.submission and self.submission["day"] == day):
                return 409, dict(error=f"Day {day} plan was already submitted; it stays Submitted.")
            if not last or last["id"] != rev_id or last["day"] != day or last.get("stale"):
                return 409, dict(error="This draft is outdated.")
            if self.status != "ready" or not last["ok"]:
                return 409, dict(error=f"Only a draft that is ready for review can be rejected ({self.status}).")
            last["rejected"] = dict(by=user["name"], reason=reason[:300], at=time.time())
            self.rejections.append(dict(revision=rev_id, day=last["day"], **last["rejected"]))
            self.status, self.status_text = "rejected", "This draft was not submitted."
            self.publish()
            return 200, dict(ok=True)

    def rendered(self, rev_id, at):
        with self.lock:
            for r in self.revisions:
                if r["id"] == rev_id and r["rendered_at"] is None:
                    r["rendered_at"] = at
                    self.publish()

    # ------------------------------------------------------------------ publishing
    def subscribe(self):
        q = queue.Queue(maxsize=8)
        with self.lock:
            self.listeners.append(q)
        return q

    def unsubscribe(self, q):
        with self.lock:
            self.listeners.remove(q)

    def publish(self):
        self.version += 1
        for q in list(self.listeners):
            try:
                q.put_nowait(self.version)
            except queue.Full:
                pass

    def snapshot(self):
        from .views import snapshot
        with self.lock:
            cached = getattr(self, "_snapshot_cache", None)
            if not cached or cached[0] != self.version or cached[1] is not self.briefing:
                cached = self._snapshot_cache = (self.version, self.briefing, snapshot(self))
            return dict(cached[2], now=time.time())
