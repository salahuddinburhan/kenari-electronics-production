"""Kenari planner dashboard (Approval First). Run: .venv/bin/python dashboard/server.py
Env: SIM_URL (simulator, default http://127.0.0.1:8090), DASHBOARD_PORT (default 8100),
KENARI_USERS="name:role:token,..." (role planner can approve; others view), KENARI_SECRET (session key),
plus the AI settings in planner/extract.py. No secrets live in source."""
import hmac
import json
import os
import queue
import secrets
import sys
import time

from flask import Flask, Response, jsonify, request, send_from_directory, session

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from app.settings import load_project_env, project_path, simulator_http_timeout, simulator_url  # noqa: E402
from planner.client import http_transport  # noqa: E402
from planner.service import PlanningService  # noqa: E402

STATIC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")


def users_from_env():
    """KENARI_USERS, or the local (untracked) file named by KENARI_USERS_FILE (default config/users.local)."""
    raw = os.getenv("KENARI_USERS")
    path = project_path(os.getenv("KENARI_USERS_FILE") or "config/users.local")
    if not raw and path.is_file():
        raw = ",".join(line for line in map(str.strip, path.read_text().splitlines()) if line and not line.startswith("#"))
    out = {}
    for item in filter(None, (raw or "").split(",")):
        name, role, token = item.strip().split(":", 2)
        out[name] = dict(name=name, role=role, token=token)
    return out


def create_app(service, users=None):
    app = Flask(__name__, static_folder=None)
    app.secret_key = os.getenv("KENARI_SECRET") or secrets.token_hex(32)
    app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Strict")
    users = users if users is not None else users_from_env()

    def me():
        u = users.get(session.get("user"))
        return dict(name=u["name"], role=u["role"]) if u else None

    @app.before_request
    def protect_planning_data():
        if request.endpoint in {"state", "stream", "rendered"} and not me():
            return jsonify(error="Sign in to view the planning dashboard."), 401

    @app.after_request
    def prevent_api_caching(response):
        if request.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.get("/")
    def index():
        return send_from_directory(STATIC, "index.html")

    @app.get("/static/<path:p>")
    def static_files(p):
        return send_from_directory(STATIC, p)

    @app.get("/api/state")
    def state():
        return jsonify(dict(service.snapshot(), user=me(), planners_configured=any(u["role"] == "planner" for u in users.values())))

    @app.get("/api/stream")
    def stream():
        q = service.subscribe()

        def gen():
            try:
                yield f"event: state\ndata: {service.version}\n\n"
                while True:
                    try:
                        v = q.get(timeout=15)
                        yield f"event: state\ndata: {v}\n\n"
                    except queue.Empty:
                        yield ": keepalive\n\n"
            finally:
                service.unsubscribe(q)
        return Response(gen(), mimetype="text/event-stream", headers={"Cache-Control": "no-cache"})

    @app.post("/api/login")
    def login():
        b = request.get_json(silent=True) or {}
        u = users.get(str(b.get("name", "")))
        if not u or not hmac.compare_digest(u["token"].encode(), str(b.get("token", "")).encode()):
            return jsonify(error="Sign-in failed."), 401
        session.clear()
        session["user"] = u["name"]
        return jsonify(user=me())

    @app.post("/api/logout")
    def logout():
        session.clear()
        return jsonify(ok=True)

    @app.post("/api/approve")
    def approve():
        b = request.get_json(silent=True) or {}
        code, body = service.approve(int(b.get("revision", -1)), int(b.get("day", -1)), me())
        return jsonify(body), code

    @app.post("/api/reject")
    def reject():
        b = request.get_json(silent=True) or {}
        code, body = service.reject(int(b.get("revision", -1)), int(b.get("day", -1)), me(), str(b.get("reason", "")))
        return jsonify(body), code

    @app.post("/api/retry")
    def retry():
        if (me() or {}).get("role") != "planner":
            return jsonify(error="Only an authorised planner can retry validation."), 403
        service.notify("retry")
        return jsonify(ok=True)

    @app.post("/api/rendered")
    def rendered():
        b = request.get_json(silent=True) or {}
        service.rendered(int(b.get("revision", -1)), time.time())  # server time when the browser reports the draft on screen
        return jsonify(ok=True)

    return app


if __name__ == "__main__":
    load_project_env()
    sim = simulator_url()
    svc = PlanningService(http_transport(sim, timeout=simulator_http_timeout()), base_url=sim,
                          refresh_every=float(os.getenv("KENARI_REFRESH_EVERY", "15")))
    svc.start()
    create_app(svc).run(host=os.getenv("DASHBOARD_HOST", "127.0.0.1"),
                        port=int(os.getenv("DASHBOARD_PORT") or os.getenv("PORT", "8100")), threaded=True,
                        load_dotenv=False)
