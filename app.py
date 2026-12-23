"""Mobile dashboard and single-process paper-trader service."""
import csv
import io
import logging
import os
import secrets
import signal
import time
from collections import deque
from contextlib import closing
import sqlite3
from datetime import datetime, timedelta, timezone
from threading import Event, Lock, Thread

from flask import Flask, Response, abort, redirect, render_template, request, session, url_for
from waitress import serve

import learner
from lab import EXPERIMENTS, INDEX_ACCOUNT, StrategyLab, lab_path
from engine import START, UNIT, Store, Trader
from market import Kalshi

POLL = 30
WINDOW = 90 * 86400


def performance(db, started, now):
    cutoff = max(started, now - WINDOW)
    # Buckets are keyed by their start time. The first bucket starts up to
    # four minutes before the service's first actual observation.
    earliest_bucket = cutoff // 300 * 300
    data = list(db.execute("SELECT * FROM snapshots WHERE ts>=? ORDER BY ts", (earliest_bucket,)))
    baseline = data[0]["equity"] if data and cutoff > started else START
    peak = baseline
    drawdown = 0
    marks = []
    for row in data:
        if row["stale"]:
            continue
        equity = row["equity"]
        peak = max(peak, equity)
        if peak:
            drawdown = max(drawdown, (peak - equity) / peak)
        marks.append((row["ts"], equity))
    current = data[-1]["equity"] if data else START
    totals = db.execute(
        "SELECT COUNT(*) AS closed, COALESCE(SUM(pnl>0),0) AS wins FROM closed WHERE ts>=?",
        (cutoff,)).fetchone()
    fills = db.execute(
        "SELECT COALESCE(SUM(fee),0) AS fees,COALESCE(SUM(pnl),0) AS realized"
        " FROM trades WHERE ts>=?", (cutoff,)).fetchone()
    return dict(days=min(90, (now - started) / 86400), equity=current,
                pnl=current - baseline, return_pct=(current / baseline - 1) * 100 if baseline else 0,
                drawdown=drawdown * 100, wins=totals["wins"], closed=totals["closed"],
                fees=fills["fees"], realized=fills["realized"], marks=marks)


def lab_results(main_path, now, experiments=EXPERIMENTS):
    results = []
    for name, (label, _) in experiments.items():
        path = lab_path(main_path, name)
        if not path.is_file():
            continue
        try:
            with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db, db:
                db.row_factory = sqlite3.Row
                db.execute("BEGIN")
                account = db.execute("SELECT * FROM account").fetchone()
                report = performance(db, account["started"], now)
                results.append(dict(label=label, report=report, halted=account["halted"],
                                    daily_halt=account["day_halt"],
                                    delayed=now - account["heartbeat"] > 120,
                                    started=account["started"],
                                    watch=list(db.execute("SELECT * FROM watch ORDER BY asset"))))
        except sqlite3.Error:
            logging.exception("Could not read strategy experiment: %s", name)
    return results


def create_app(store, password, secret, secure=True):
    if len(password) < 20 or len(secret) < 32 or password == secret:
        raise ValueError("Set separate ONYX_PASSWORD (20+ characters) and ONYX_SESSION_KEY (32+).")
    app = Flask(__name__)
    app.config.update(SECRET_KEY=secret, SESSION_COOKIE_NAME="onyx_dashboard",
                      SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SECURE=secure,
                      SESSION_COOKIE_SAMESITE="Strict", PERMANENT_SESSION_LIFETIME=timedelta(hours=12),
                      SESSION_REFRESH_EACH_REQUEST=False, MAX_CONTENT_LENGTH=4096)
    boot = time.time()
    failed = deque()
    login_lock = Lock()

    @app.template_filter("usd")
    def usd(value):
        return f"${value / UNIT:,.2f}" if value >= 0 else f"-${abs(value) / UNIT:,.2f}"

    @app.template_filter("utc")
    def utc(value):
        return datetime.fromtimestamp(value, timezone.utc).strftime("%b %d, %H:%M UTC") if value else "—"

    @app.before_request
    def protect():
        if request.endpoint in {"health", "login", "static"}:
            return None
        if not session.get("owner"):
            return redirect(url_for("login"))
        return None

    @app.after_request
    def headers(response):
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Content-Security-Policy"] = (
            "default-src 'none'; style-src 'self'; script-src 'self'; "
            "img-src 'self'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'")
        if secure:
            response.headers["Strict-Transport-Security"] = "max-age=31536000"
        return response

    def check_csrf():
        posted = request.form.get("csrf", "")
        expected = session.get("csrf", "")
        if not expected or not secrets.compare_digest(posted.encode(), expected.encode()):
            abort(403)

    @app.route("/login", methods=["GET", "POST"])
    def login():
        if request.method == "GET":
            if session.get("owner"):
                return redirect(url_for("dashboard"))
            session.setdefault("csrf", secrets.token_urlsafe(24))
            return render_template("login.html")
        check_csrf()
        now = time.monotonic()
        with login_lock:
            while failed and now - failed[0] > 60:
                failed.popleft()
            if len(failed) >= 20:
                return render_template("login.html", error="Too many attempts. Try again in a minute."), 429
            if not secrets.compare_digest(request.form.get("password", "").encode(), password.encode()):
                failed.append(now)
                return render_template("login.html", error="Incorrect dashboard password."), 401
        session.clear()
        session.update(owner=True, csrf=secrets.token_urlsafe(24))
        session.permanent = True
        return redirect(url_for("dashboard"))

    @app.post("/logout")
    def logout():
        check_csrf()
        session.clear()
        return redirect(url_for("login"))

    @app.get("/healthz")
    def health():
        with closing(store.connect()) as db:
            account = db.execute("SELECT started,heartbeat FROM account").fetchone()
        now = int(time.time())
        if now - max(account["heartbeat"], boot) > 180:
            return {"status": "worker delayed"}, 503
        return {"status": "ok"}

    @app.get("/")
    def dashboard():
        now = int(time.time())
        with closing(store.connect()) as db, db:
            db.execute("BEGIN")
            account = db.execute("SELECT * FROM account").fetchone()
            portfolio = list(db.execute("SELECT * FROM positions ORDER BY asset"))
            watch = list(db.execute("SELECT * FROM watch ORDER BY asset"))
            fills = list(db.execute("SELECT * FROM trades ORDER BY id DESC LIMIT 30"))
            perf = performance(db, account["started"], now)
            model = learner.load(db)
            reduced_count = db.execute(
                "SELECT COUNT(*) FROM learning_trades WHERE reduced=1").fetchone()[0]
        status = "Running"
        if not account["heartbeat"] or now - account["heartbeat"] > 120:
            status = "Awaiting feed" if not account["heartbeat"] else "Worker delayed"
        elif account["halted"] or account["day_halt"]:
            status = "Drawdown halt" if account["halted"] else "Daily loss halt"
        elif any(now - row["mark_at"] > 90 for row in portfolio):
            status = "Exposure data delayed"
        return render_template("dashboard.html", account=account, positions=portfolio,
                               watch=watch, fills=fills, perf=perf, status=status,
                               model=model, reduced_count=reduced_count,
                               experiments=lab_results(store.path, now),
                               indices=lab_results(store.path, now,
                                                   {INDEX_ACCOUNT: ("Stock-index hybrid", None)}))

    @app.get("/performance.csv")
    def export():
        cutoff = (int(time.time()) - WINDOW) // 300 * 300
        with closing(store.connect()) as db:
            rows = list(db.execute("SELECT * FROM snapshots WHERE ts>=? ORDER BY ts", (cutoff,)))
        output = io.StringIO()
        writer = csv.writer(output)
        writer.writerow(["bucket_utc", "cash_usd", "equity_usd", "stale_positions"])
        for row in rows:
            writer.writerow([datetime.fromtimestamp(row["ts"], timezone.utc).isoformat(),
                             f"{row['cash'] / UNIT:.4f}", f"{row['equity'] / UNIT:.4f}", row["stale"]])
        return Response(output.getvalue(), mimetype="text/csv",
                        headers={"Content-Disposition": 'attachment; filename="onyx-performance.csv"'})

    return app


def run_worker(trader, stop):
    while not stop.is_set():
        began = time.monotonic()
        try:
            trader.tick()
        except Exception:
            logging.exception("Paper-trading cycle failed")
        stop.wait(max(2, POLL - (time.monotonic() - began)))


def main():
    logging.basicConfig(level=logging.INFO)
    hosted = os.getenv("RENDER") == "true"
    path = os.getenv("ONYX_DB", "data/onyx.sqlite")
    if hosted and (not path.startswith("/var/data/") or not os.path.ismount("/var/data")):
        raise RuntimeError("Render requires a persistent disk mounted at /var/data.")
    store = Store(path)
    app = create_app(store, os.environ["ONYX_PASSWORD"], os.environ["ONYX_SESSION_KEY"], secure=hosted)
    stop = Event()
    worker = Thread(target=run_worker, args=(StrategyLab(Trader(store, Kalshi())), stop), daemon=True)
    worker.start()
    def shutdown(*_):
        stop.set()
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, shutdown)
    try:
        serve(app, host="0.0.0.0" if hosted else "127.0.0.1",
              port=int(os.getenv("PORT", "8080")), threads=4, max_request_body_size=4096)
    finally:
        stop.set()
        worker.join(timeout=8)


if __name__ == "__main__":
    main()
