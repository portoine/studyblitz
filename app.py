"""
StudyBlitz — a modern flashcard & study platform.
Flask backend with SQLite persistence.
"""

import os
import json
import uuid
import sqlite3
import random
import smtplib
import logging
import hmac
import hashlib
import time
import io
import re
import html
import base64
from concurrent.futures import ThreadPoolExecutor
from email.message import EmailMessage
from datetime import datetime, timedelta
from pathlib import Path
from functools import wraps
from flask import (
    Flask, request, jsonify, render_template,
    session, redirect, url_for, g, abort
)
from werkzeug.security import generate_password_hash, check_password_hash
import anthropic

# Load .env file if present
_env_path = Path(__file__).parent / ".env"
if _env_path.exists():
    for line in _env_path.read_text().strip().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip())

app = Flask(__name__)
MAX_UPLOAD_MB = int(os.environ.get("MAX_UPLOAD_MB", 25))
app.config["MAX_CONTENT_LENGTH"] = MAX_UPLOAD_MB * 1024 * 1024
IS_PRODUCTION = os.environ.get("FLASK_ENV") == "production"
app.secret_key = os.environ.get("SECRET_KEY")
if not app.secret_key:
    if IS_PRODUCTION:
        raise RuntimeError("SECRET_KEY must be set in production")
    app.secret_key = os.urandom(32).hex()
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=IS_PRODUCTION,
    PERMANENT_SESSION_LIFETIME=timedelta(days=30),
)

# Claude AI client
ai_client = None
ANTHROPIC_API_KEY = os.environ.get("ANTHROPIC_API_KEY")
if ANTHROPIC_API_KEY:
    ai_client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY)
AI_MODEL = os.environ.get("AI_MODEL", "claude-haiku-5-5")

DB_PATH = Path(os.environ.get("DB_PATH", Path(__file__).parent / "studyblitz.db"))

# Admins & plan limits
ADMIN_EMAILS = {
    e.strip().lower()
    for e in os.environ.get("ADMIN_EMAILS", "portoine@gmail.com").split(",")
    if e.strip()
}
FREE_MAGIC_PER_MONTH = int(os.environ.get("FREE_MAGIC_PER_MONTH", 2))
PRO_MAGIC_PER_YEAR = int(os.environ.get("PRO_MAGIC_PER_YEAR", 150))
PRO_PRICE = os.environ.get("PRO_PRICE", "$10/year")
MAX_NOTES_CHARS = int(os.environ.get("MAX_NOTES_CHARS", 30000))
FREE_TUTOR_PER_MONTH = int(os.environ.get("FREE_TUTOR_PER_MONTH", 30))
PRO_TUTOR_PER_MONTH = int(os.environ.get("PRO_TUTOR_PER_MONTH", 300))
MAX_CHAT_CHARS = int(os.environ.get("MAX_CHAT_CHARS", 4000))

# Stripe (optional): a Payment Link plus webhook for automatic Pro activation
STRIPE_PAYMENT_LINK = os.environ.get("STRIPE_PAYMENT_LINK", "")
STRIPE_WEBHOOK_SECRET = os.environ.get("STRIPE_WEBHOOK_SECRET", "")


# ── Database helpers ──────────────────────────────────────────────────────────

def get_db():
    if "db" not in g:
        g.db = sqlite3.connect(str(DB_PATH))
        g.db.row_factory = sqlite3.Row
        g.db.execute("PRAGMA journal_mode=WAL")
        g.db.execute("PRAGMA foreign_keys=ON")
    return g.db


@app.teardown_appcontext
def close_db(exc):
    db = g.pop("db", None)
    if db:
        db.close()


def init_db():
    db = sqlite3.connect(str(DB_PATH))
    db.executescript("""
    CREATE TABLE IF NOT EXISTS users (
        id          TEXT PRIMARY KEY,
        username    TEXT UNIQUE NOT NULL,
        email       TEXT UNIQUE NOT NULL,
        pw_hash     TEXT NOT NULL,
        created_at  TEXT NOT NULL DEFAULT (datetime('now')),
        streak_days INTEGER NOT NULL DEFAULT 0,
        last_study  TEXT
    );
    CREATE TABLE IF NOT EXISTS sets (
        id          TEXT PRIMARY KEY,
        user_id     TEXT NOT NULL REFERENCES users(id),
        title       TEXT NOT NULL,
        description TEXT NOT NULL DEFAULT '',
        is_public   INTEGER NOT NULL DEFAULT 1,
        created_at  TEXT NOT NULL DEFAULT (datetime('now')),
        updated_at  TEXT NOT NULL DEFAULT (datetime('now'))
    );
    CREATE TABLE IF NOT EXISTS cards (
        id          TEXT PRIMARY KEY,
        set_id      TEXT NOT NULL REFERENCES sets(id) ON DELETE CASCADE,
        term        TEXT NOT NULL,
        definition  TEXT NOT NULL,
        position    INTEGER NOT NULL DEFAULT 0
    );
    CREATE TABLE IF NOT EXISTS progress (
        id          TEXT PRIMARY KEY,
        user_id     TEXT NOT NULL REFERENCES users(id),
        card_id     TEXT NOT NULL REFERENCES cards(id) ON DELETE CASCADE,
        box         INTEGER NOT NULL DEFAULT 0,
        next_review TEXT NOT NULL DEFAULT (datetime('now')),
        correct     INTEGER NOT NULL DEFAULT 0,
        incorrect   INTEGER NOT NULL DEFAULT 0,
        UNIQUE(user_id, card_id)
    );
    CREATE TABLE IF NOT EXISTS scores (
        id          TEXT PRIMARY KEY,
        user_id     TEXT NOT NULL REFERENCES users(id),
        set_id      TEXT NOT NULL REFERENCES sets(id) ON DELETE CASCADE,
        mode        TEXT NOT NULL,
        score       REAL NOT NULL,
        total       INTEGER NOT NULL,
        time_secs   REAL,
        created_at  TEXT NOT NULL DEFAULT (datetime('now'))
    );
    CREATE TABLE IF NOT EXISTS ai_usage (
        id          TEXT PRIMARY KEY,
        user_id     TEXT NOT NULL REFERENCES users(id),
        kind        TEXT NOT NULL,
        created_at  TEXT NOT NULL DEFAULT (datetime('now'))
    );
    CREATE TABLE IF NOT EXISTS upgrade_requests (
        id          TEXT PRIMARY KEY,
        user_id     TEXT NOT NULL REFERENCES users(id),
        created_at  TEXT NOT NULL DEFAULT (datetime('now'))
    );
    CREATE INDEX IF NOT EXISTS idx_ai_usage_user ON ai_usage(user_id, created_at);
    CREATE INDEX IF NOT EXISTS idx_cards_set ON cards(set_id);
    CREATE INDEX IF NOT EXISTS idx_progress_user ON progress(user_id);
    CREATE INDEX IF NOT EXISTS idx_scores_user_set ON scores(user_id, set_id);
    """)
    # migrations for columns added after launch
    cols = {r[1] for r in db.execute("PRAGMA table_info(users)")}
    if "plan" not in cols:
        db.execute("ALTER TABLE users ADD COLUMN plan TEXT NOT NULL DEFAULT 'free'")
    if "plan_expires" not in cols:
        db.execute("ALTER TABLE users ADD COLUMN plan_expires TEXT")
    db.commit()
    db.close()


init_db()


# ── Auth helpers ──────────────────────────────────────────────────────────────

def current_user():
    uid = session.get("user_id")
    if not uid:
        return None
    return get_db().execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()


def login_required(f):
    @wraps(f)
    def wrapped(*args, **kwargs):
        if not session.get("user_id"):
            if request.is_json or request.path.startswith("/api/"):
                return jsonify(error="Not authenticated"), 401
            return redirect(url_for("login_page"))
        return f(*args, **kwargs)
    return wrapped


def is_admin(user):
    return bool(user) and user["email"].lower() in ADMIN_EMAILS


def admin_required(f):
    @wraps(f)
    def wrapped(*args, **kwargs):
        if not is_admin(current_user()):
            return jsonify(error="Not found"), 404
        return f(*args, **kwargs)
    return wrapped


# ── Plans & Magic Notes quota ─────────────────────────────────────────────────

def is_pro(user):
    return user["plan"] == "pro" and (
        not user["plan_expires"] or user["plan_expires"] > datetime.utcnow().isoformat()
    )


def magic_quota(user):
    """Return (used, limit, period) for the user's current Magic Notes period."""
    if is_pro(user):
        if user["plan_expires"]:
            start = (datetime.fromisoformat(user["plan_expires"]) - timedelta(days=365)).isoformat()
        else:
            start = (datetime.utcnow() - timedelta(days=365)).isoformat()
        limit, period = PRO_MAGIC_PER_YEAR, "year"
    else:
        start = datetime.utcnow().strftime("%Y-%m-01")
        limit, period = FREE_MAGIC_PER_MONTH, "month"
    return count_usage(user["id"], "magic", start), limit, period


def tutor_quota(user):
    """Return (used, limit) of AI Tutor / Explain calls this calendar month."""
    limit = PRO_TUTOR_PER_MONTH if is_pro(user) else FREE_TUTOR_PER_MONTH
    return count_usage(user["id"], "tutor", datetime.utcnow().strftime("%Y-%m-01")), limit


def count_usage(uid, kind, start):
    return get_db().execute(
        "SELECT COUNT(*) FROM ai_usage WHERE user_id=? AND kind=? AND created_at >= ?",
        (uid, kind, start.replace("T", " ")),
    ).fetchone()[0]


def magic_quota_info(user):
    used, limit, period = magic_quota(user)
    return {"used": used, "limit": limit, "period": period,
            "remaining": max(limit - used, 0)}


def tutor_quota_info(user):
    used, limit = tutor_quota(user)
    return {"used": used, "limit": limit, "period": "month",
            "remaining": max(limit - used, 0)}


def require_magic_quota(f):
    @wraps(f)
    def wrapped(*args, **kwargs):
        user = current_user()
        used, limit, period = magic_quota(user)
        if used >= limit and not is_admin(user):
            if is_pro(user):
                msg = f"You've used all {limit} Magic Notes for this year."
            else:
                msg = f"You've used your {limit} free Magic Notes this month. Upgrade to keep going."
            return jsonify(error=msg, quota_exceeded=True, plan=user["plan"]), 402
        return f(*args, **kwargs)
    return wrapped


def require_tutor_quota(f):
    @wraps(f)
    def wrapped(*args, **kwargs):
        user = current_user()
        used, limit = tutor_quota(user)
        if used >= limit and not is_admin(user):
            if is_pro(user):
                msg = f"You've used all {limit} AI Tutor questions this month. They reset on the 1st."
            else:
                msg = f"You've used your {limit} free AI Tutor questions this month. Upgrade to keep going."
            return jsonify(error=msg, quota_exceeded=True, plan=user["plan"]), 402
        return f(*args, **kwargs)
    return wrapped


def record_usage(kind):
    db = get_db()
    db.execute(
        "INSERT INTO ai_usage(id,user_id,kind) VALUES(?,?,?)",
        (uuid.uuid4().hex[:12], session["user_id"], kind),
    )
    db.commit()


def activate_pro(uid):
    expires = (datetime.utcnow() + timedelta(days=365)).isoformat()
    db = get_db()
    db.execute("UPDATE users SET plan='pro', plan_expires=? WHERE id=?", (expires, uid))
    db.execute("DELETE FROM upgrade_requests WHERE user_id=?", (uid,))
    db.commit()
    return expires


def send_admin_email(subject, body):
    """Email the admins via SMTP. Returns True if sent."""
    host = os.environ.get("SMTP_HOST")
    if not host:
        logging.warning("SMTP not configured; email not sent: %s", subject)
        return False
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = os.environ.get("SMTP_FROM") or os.environ.get("SMTP_USER")
    msg["To"] = ", ".join(sorted(ADMIN_EMAILS))
    msg.set_content(body)
    try:
        with smtplib.SMTP(host, int(os.environ.get("SMTP_PORT", 587)), timeout=10) as smtp:
            smtp.starttls()
            if os.environ.get("SMTP_USER"):
                smtp.login(os.environ["SMTP_USER"], os.environ.get("SMTP_PASSWORD", ""))
            smtp.send_message(msg)
        return True
    except Exception:
        logging.exception("Failed to send admin email")
        return False


# ── Page routes ───────────────────────────────────────────────────────────────

@app.route("/")
def index():
    if session.get("user_id"):
        return redirect(url_for("dashboard"))
    return redirect(url_for("login_page"))


@app.route("/login")
def login_page():
    if session.get("user_id"):
        return redirect(url_for("dashboard"))
    return render_template("login.html")


@app.route("/signup")
def signup_page():
    if session.get("user_id"):
        return redirect(url_for("dashboard"))
    return render_template("signup.html")


@app.route("/dashboard")
@login_required
def dashboard():
    return render_template("app.html")


@app.route("/study/<set_id>/<mode>")
@login_required
def study_page(set_id, mode):
    return render_template("app.html")


# ── Auth API ──────────────────────────────────────────────────────────────────

@app.route("/api/signup", methods=["POST"])
def api_signup():
    d = request.get_json(force=True)
    username = (d.get("username") or "").strip()
    email = (d.get("email") or "").strip().lower()
    password = d.get("password") or ""
    if len(username) < 2:
        return jsonify(error="Username must be at least 2 characters"), 400
    if "@" not in email:
        return jsonify(error="Invalid email"), 400
    if len(password) < 6:
        return jsonify(error="Password must be at least 6 characters"), 400
    db = get_db()
    if db.execute("SELECT 1 FROM users WHERE username=?", (username,)).fetchone():
        return jsonify(error="Username taken"), 409
    if db.execute("SELECT 1 FROM users WHERE email=?", (email,)).fetchone():
        return jsonify(error="Email already registered"), 409
    uid = uuid.uuid4().hex[:16]
    db.execute(
        "INSERT INTO users(id,username,email,pw_hash) VALUES(?,?,?,?)",
        (uid, username, email, generate_password_hash(password)),
    )
    db.commit()
    session.permanent = True
    session["user_id"] = uid
    return jsonify(ok=True, user={"id": uid, "username": username})


@app.route("/api/login", methods=["POST"])
def api_login():
    d = request.get_json(force=True)
    ident = (d.get("username") or "").strip()
    password = d.get("password") or ""
    db = get_db()
    user = db.execute(
        "SELECT * FROM users WHERE username=? OR email=?", (ident, ident.lower())
    ).fetchone()
    if not user or not check_password_hash(user["pw_hash"], password):
        return jsonify(error="Invalid credentials"), 401
    session.permanent = True
    session["user_id"] = user["id"]
    return jsonify(ok=True, user={"id": user["id"], "username": user["username"]})


@app.route("/api/logout", methods=["POST"])
def api_logout():
    session.clear()
    return jsonify(ok=True)


@app.route("/api/me")
@login_required
def api_me():
    u = current_user()
    pending = get_db().execute(
        "SELECT 1 FROM upgrade_requests WHERE user_id=?", (u["id"],)
    ).fetchone()
    return jsonify(
        id=u["id"], username=u["username"], streak_days=u["streak_days"],
        is_admin=is_admin(u), plan="pro" if is_pro(u) else "free",
        plan_expires=u["plan_expires"], upgrade_requested=bool(pending),
        magic=magic_quota_info(u), tutor=tutor_quota_info(u), pro_price=PRO_PRICE,
        pro_magic_per_year=PRO_MAGIC_PER_YEAR, pro_tutor_per_month=PRO_TUTOR_PER_MONTH,
        payment_link=STRIPE_PAYMENT_LINK,
    )


@app.route("/api/upgrade-request", methods=["POST"])
@login_required
def api_upgrade_request():
    u = current_user()
    db = get_db()
    if db.execute("SELECT 1 FROM upgrade_requests WHERE user_id=?", (u["id"],)).fetchone():
        return jsonify(ok=True)
    db.execute(
        "INSERT INTO upgrade_requests(id,user_id) VALUES(?,?)",
        (uuid.uuid4().hex[:12], u["id"]),
    )
    db.commit()
    used, limit, period = magic_quota(u)
    send_admin_email(
        f"StudyBlitz upgrade request: {u['username']}",
        f"{u['username']} <{u['email']}> wants to upgrade to Pro ({PRO_PRICE}).\n\n"
        f"Signed up: {u['created_at']}\n"
        f"Magic Notes used this {period}: {used}/{limit}\n\n"
        f"Activate them from the Admin page once payment is sorted.",
    )
    return jsonify(ok=True)


# ── Admin API ─────────────────────────────────────────────────────────────────

@app.route("/api/admin/users")
@login_required
@admin_required
def api_admin_users():
    db = get_db()
    month_start = datetime.utcnow().strftime("%Y-%m-01")
    rows = db.execute(
        """SELECT u.id, u.username, u.email, u.created_at, u.last_study, u.streak_days,
                  u.plan, u.plan_expires,
                  (SELECT COUNT(*) FROM sets s WHERE s.user_id=u.id) AS set_count,
                  (SELECT COUNT(*) FROM ai_usage a WHERE a.user_id=u.id AND a.kind='magic') AS magic_total,
                  (SELECT COUNT(*) FROM ai_usage a WHERE a.user_id=u.id AND a.kind='magic'
                      AND a.created_at >= ?) AS magic_month,
                  (SELECT COUNT(*) FROM ai_usage a WHERE a.user_id=u.id AND a.kind='tutor'
                      AND a.created_at >= ?) AS tutor_month,
                  (SELECT MAX(r.created_at) FROM upgrade_requests r WHERE r.user_id=u.id) AS upgrade_requested_at
           FROM users u ORDER BY u.created_at DESC""",
        (month_start, month_start),
    ).fetchall()
    return jsonify([dict(r) for r in rows])


@app.route("/api/admin/users/<uid>/plan", methods=["POST"])
@login_required
@admin_required
def api_admin_set_plan(uid):
    d = request.get_json(force=True)
    plan = d.get("plan")
    if plan not in ("free", "pro", "comp"):
        return jsonify(error="Invalid plan"), 400
    if plan == "pro":
        expires = activate_pro(uid)
    elif plan == "comp":
        # Complimentary access: Pro with no expiry, no payment needed
        expires = None
        db = get_db()
        db.execute("UPDATE users SET plan='pro', plan_expires=NULL WHERE id=?", (uid,))
        db.execute("DELETE FROM upgrade_requests WHERE user_id=?", (uid,))
        db.commit()
        plan = "pro"
    else:
        expires = None
        db = get_db()
        db.execute("UPDATE users SET plan='free', plan_expires=NULL WHERE id=?", (uid,))
        db.commit()
    return jsonify(ok=True, plan=plan, plan_expires=expires)


# ── Stripe webhook ────────────────────────────────────────────────────────────

def verify_stripe_signature(payload, header, secret, tolerance=300):
    pairs = [p.split("=", 1) for p in header.split(",") if "=" in p]
    ts = next((v for k, v in pairs if k == "t"), "")
    sigs = [v for k, v in pairs if k == "v1"]
    if not ts.isdigit() or abs(time.time() - int(ts)) > tolerance:
        return False
    expected = hmac.new(secret.encode(), f"{ts}.".encode() + payload, hashlib.sha256).hexdigest()
    return any(hmac.compare_digest(expected, s) for s in sigs)


@app.route("/api/stripe-webhook", methods=["POST"])
def api_stripe_webhook():
    """Activate Pro when a Stripe Payment Link checkout completes."""
    if not STRIPE_WEBHOOK_SECRET:
        return jsonify(error="Not configured"), 404
    payload = request.get_data()
    if not verify_stripe_signature(payload, request.headers.get("Stripe-Signature", ""), STRIPE_WEBHOOK_SECRET):
        return jsonify(error="Bad signature"), 400
    event = json.loads(payload)
    if event.get("type") != "checkout.session.completed":
        return jsonify(ok=True)
    obj = event["data"]["object"]
    db = get_db()
    user = None
    if obj.get("client_reference_id"):
        user = db.execute("SELECT * FROM users WHERE id=?", (obj["client_reference_id"],)).fetchone()
    email = ((obj.get("customer_details") or {}).get("email") or "").lower()
    if not user and email:
        user = db.execute("SELECT * FROM users WHERE email=?", (email,)).fetchone()
    if not user:
        send_admin_email("StudyBlitz payment with no matching user",
                         f"A Stripe payment completed but no user matched.\nEmail: {email}\nSession: {obj.get('id')}")
        return jsonify(ok=True)
    activate_pro(user["id"])
    send_admin_email(f"StudyBlitz: {user['username']} upgraded to Pro",
                     f"{user['username']} <{user['email']}> paid via Stripe and was upgraded automatically.")
    return jsonify(ok=True)


# ── Sets API ──────────────────────────────────────────────────────────────────

@app.route("/api/sets", methods=["GET"])
@login_required
def api_list_sets():
    uid = session["user_id"]
    rows = get_db().execute(
        """SELECT s.*, COUNT(c.id) as card_count,
           (SELECT MAX(sc.created_at) FROM scores sc WHERE sc.set_id=s.id AND sc.user_id=?) as last_studied
           FROM sets s LEFT JOIN cards c ON c.set_id=s.id
           WHERE s.user_id=?
           GROUP BY s.id ORDER BY s.updated_at DESC""",
        (uid, uid),
    ).fetchall()
    return jsonify([dict(r) for r in rows])


@app.route("/api/sets", methods=["POST"])
@login_required
def api_create_set():
    d = request.get_json(force=True)
    title = (d.get("title") or "").strip()
    if not title:
        return jsonify(error="Title required"), 400
    cards = d.get("cards", [])
    if len(cards) < 1:
        return jsonify(error="Add at least one card"), 400
    db = get_db()
    sid = uuid.uuid4().hex[:12]
    db.execute(
        "INSERT INTO sets(id,user_id,title,description) VALUES(?,?,?,?)",
        (sid, session["user_id"], title, d.get("description", "")),
    )
    for i, c in enumerate(cards):
        term = (c.get("term") or "").strip()
        defn = (c.get("definition") or "").strip()
        if term and defn:
            db.execute(
                "INSERT INTO cards(id,set_id,term,definition,position) VALUES(?,?,?,?,?)",
                (uuid.uuid4().hex[:12], sid, term, defn, i),
            )
    db.commit()
    return jsonify(ok=True, id=sid)


@app.route("/api/sets/<sid>", methods=["GET"])
@login_required
def api_get_set(sid):
    db = get_db()
    s = db.execute("SELECT * FROM sets WHERE id=?", (sid,)).fetchone()
    if not s:
        return jsonify(error="Not found"), 404
    cards = db.execute(
        "SELECT * FROM cards WHERE set_id=? ORDER BY position", (sid,)
    ).fetchall()
    # get progress for current user
    uid = session["user_id"]
    prog = {}
    for row in db.execute(
        "SELECT card_id, box, correct, incorrect FROM progress WHERE user_id=? AND card_id IN (SELECT id FROM cards WHERE set_id=?)",
        (uid, sid),
    ).fetchall():
        prog[row["card_id"]] = dict(row)
    result = dict(s)
    result["cards"] = []
    for c in cards:
        cd = dict(c)
        cd["progress"] = prog.get(c["id"], {"box": 0, "correct": 0, "incorrect": 0})
        result["cards"].append(cd)
    # recent scores
    scores = db.execute(
        "SELECT mode, score, total, time_secs, created_at FROM scores WHERE user_id=? AND set_id=? ORDER BY created_at DESC LIMIT 20",
        (uid, sid),
    ).fetchall()
    result["scores"] = [dict(r) for r in scores]
    return jsonify(result)


@app.route("/api/sets/<sid>", methods=["PUT"])
@login_required
def api_update_set(sid):
    db = get_db()
    s = db.execute("SELECT * FROM sets WHERE id=? AND user_id=?", (sid, session["user_id"])).fetchone()
    if not s:
        return jsonify(error="Not found"), 404
    d = request.get_json(force=True)
    title = (d.get("title") or "").strip() or s["title"]
    desc = d.get("description", s["description"])
    cards = d.get("cards", [])
    db.execute("UPDATE sets SET title=?, description=?, updated_at=datetime('now') WHERE id=?", (title, desc, sid))
    # replace cards
    if cards:
        db.execute("DELETE FROM cards WHERE set_id=?", (sid,))
        for i, c in enumerate(cards):
            term = (c.get("term") or "").strip()
            defn = (c.get("definition") or "").strip()
            if term and defn:
                db.execute(
                    "INSERT INTO cards(id,set_id,term,definition,position) VALUES(?,?,?,?,?)",
                    (c.get("id", uuid.uuid4().hex[:12]), sid, term, defn, i),
                )
    db.commit()
    return jsonify(ok=True)


@app.route("/api/sets/<sid>", methods=["DELETE"])
@login_required
def api_delete_set(sid):
    db = get_db()
    db.execute("DELETE FROM sets WHERE id=? AND user_id=?", (sid, session["user_id"]))
    db.commit()
    return jsonify(ok=True)


# ── Study / Progress API ─────────────────────────────────────────────────────

@app.route("/api/progress", methods=["POST"])
@login_required
def api_update_progress():
    """Record a study attempt for a card. Implements spaced repetition (Leitner boxes)."""
    d = request.get_json(force=True)
    card_id = d.get("card_id")
    correct = d.get("correct", False)
    uid = session["user_id"]
    db = get_db()
    row = db.execute("SELECT * FROM progress WHERE user_id=? AND card_id=?", (uid, card_id)).fetchone()
    if row:
        box = row["box"]
        if correct:
            box = min(box + 1, 5)
        else:
            box = max(box - 1, 0)
        intervals = [0, 1, 3, 7, 14, 30]  # days per box
        next_rev = (datetime.utcnow() + timedelta(days=intervals[box])).isoformat()
        col = "correct" if correct else "incorrect"
        db.execute(
            f"UPDATE progress SET box=?, next_review=?, {col}={col}+1 WHERE id=?",
            (box, next_rev, row["id"]),
        )
    else:
        box = 1 if correct else 0
        intervals = [0, 1, 3, 7, 14, 30]
        next_rev = (datetime.utcnow() + timedelta(days=intervals[box])).isoformat()
        pid = uuid.uuid4().hex[:12]
        db.execute(
            "INSERT INTO progress(id,user_id,card_id,box,next_review,correct,incorrect) VALUES(?,?,?,?,?,?,?)",
            (pid, uid, card_id, box, next_rev, 1 if correct else 0, 0 if correct else 1),
        )
    # update streak
    today = datetime.utcnow().strftime("%Y-%m-%d")
    user = db.execute("SELECT last_study, streak_days FROM users WHERE id=?", (uid,)).fetchone()
    if user["last_study"] != today:
        yesterday = (datetime.utcnow() - timedelta(days=1)).strftime("%Y-%m-%d")
        streak = (user["streak_days"] + 1) if user["last_study"] == yesterday else 1
        db.execute("UPDATE users SET last_study=?, streak_days=? WHERE id=?", (today, streak, uid))
    db.commit()
    return jsonify(ok=True, box=box)


@app.route("/api/scores", methods=["POST"])
@login_required
def api_save_score():
    d = request.get_json(force=True)
    db = get_db()
    db.execute(
        "INSERT INTO scores(id,user_id,set_id,mode,score,total,time_secs) VALUES(?,?,?,?,?,?,?)",
        (uuid.uuid4().hex[:12], session["user_id"], d["set_id"], d["mode"],
         d["score"], d["total"], d.get("time_secs")),
    )
    db.commit()
    return jsonify(ok=True)


@app.route("/api/sets/<sid>/learn")
@login_required
def api_learn_cards(sid):
    """Return cards prioritized by spaced repetition — due cards first, then unseen."""
    uid = session["user_id"]
    db = get_db()
    cards = db.execute("SELECT * FROM cards WHERE set_id=? ORDER BY position", (sid,)).fetchall()
    prog = {}
    for row in db.execute(
        "SELECT * FROM progress WHERE user_id=? AND card_id IN (SELECT id FROM cards WHERE set_id=?)",
        (uid, sid),
    ).fetchall():
        prog[row["card_id"]] = dict(row)
    now = datetime.utcnow().isoformat()
    due, unseen, mastered = [], [], []
    for c in cards:
        cd = dict(c)
        p = prog.get(c["id"])
        if not p:
            cd["status"] = "new"
            unseen.append(cd)
        elif p["next_review"] <= now:
            cd["status"] = "due"
            cd["box"] = p["box"]
            due.append(cd)
        else:
            cd["status"] = "mastered" if p["box"] >= 4 else "learning"
            cd["box"] = p["box"]
            mastered.append(cd)
    return jsonify(due=due, unseen=unseen, mastered=mastered)


# ── Explore / public sets ─────────────────────────────────────────────────────

@app.route("/api/explore")
@login_required
def api_explore():
    q = request.args.get("q", "").strip()
    db = get_db()
    if q:
        rows = db.execute(
            """SELECT s.*, u.username, COUNT(c.id) as card_count
               FROM sets s JOIN users u ON u.id=s.user_id LEFT JOIN cards c ON c.set_id=s.id
               WHERE s.is_public=1 AND (s.title LIKE ? OR s.description LIKE ?)
               GROUP BY s.id ORDER BY s.created_at DESC LIMIT 50""",
            (f"%{q}%", f"%{q}%"),
        ).fetchall()
    else:
        rows = db.execute(
            """SELECT s.*, u.username, COUNT(c.id) as card_count
               FROM sets s JOIN users u ON u.id=s.user_id LEFT JOIN cards c ON c.set_id=s.id
               WHERE s.is_public=1
               GROUP BY s.id ORDER BY s.created_at DESC LIMIT 50""",
        ).fetchall()
    return jsonify([dict(r) for r in rows])


@app.route("/api/sets/<sid>/copy", methods=["POST"])
@login_required
def api_copy_set(sid):
    db = get_db()
    s = db.execute("SELECT * FROM sets WHERE id=? AND is_public=1", (sid,)).fetchone()
    if not s:
        return jsonify(error="Not found"), 404
    new_id = uuid.uuid4().hex[:12]
    db.execute(
        "INSERT INTO sets(id,user_id,title,description) VALUES(?,?,?,?)",
        (new_id, session["user_id"], s["title"], s["description"]),
    )
    cards = db.execute("SELECT * FROM cards WHERE set_id=? ORDER BY position", (sid,)).fetchall()
    for i, c in enumerate(cards):
        db.execute(
            "INSERT INTO cards(id,set_id,term,definition,position) VALUES(?,?,?,?,?)",
            (uuid.uuid4().hex[:12], new_id, c["term"], c["definition"], i),
        )
    db.commit()
    return jsonify(ok=True, id=new_id)


# ── AI Features ───────────────────────────────────────────────────────────────

def require_ai(f):
    @wraps(f)
    def wrapped(*args, **kwargs):
        if not ai_client:
            return jsonify(error="AI features not configured. Set ANTHROPIC_API_KEY."), 503
        return f(*args, **kwargs)
    return wrapped


class AIRefusal(Exception):
    pass


def ai_text(**kwargs):
    """Call Claude and return the response text (thinking blocks are skipped)."""
    msg = ai_client.messages.create(model=AI_MODEL, output_config={"effort": "low"}, **kwargs)
    if msg.stop_reason == "refusal":
        raise AIRefusal()
    return "".join(b.text for b in msg.content if b.type == "text").strip()


@app.errorhandler(AIRefusal)
def handle_ai_refusal(e):
    return jsonify(error="The AI couldn't help with that request. Try rephrasing it."), 422


@app.errorhandler(anthropic.APIError)
def handle_ai_error(e):
    logging.exception("Anthropic API error")
    return jsonify(error="The AI service is busy right now. Please try again in a moment."), 503


CARDS_PROMPT = """You are a study assistant. Create exactly {num} flashcards from these notes.
Each flashcard should test one key concept, term, or fact.

Return ONLY a JSON array of objects with "term" and "definition" keys. No other text.
Keep terms concise (1-8 words). Keep definitions clear and complete but brief (1-2 sentences).

Notes:
{notes}"""

SUMMARY_PROMPT = """Create concise study notes from this material. Format it with:
- A brief overview (2-3 sentences)
- Key concepts as bullet points with bold terms
- Important relationships or connections between concepts
- Quick-review questions at the end (3-5 questions)

Use markdown formatting. Be thorough but concise.

Notes:
{notes}"""

TEST_PROMPT = """You are a teacher writing a multiple-choice practice test. Write exactly {num} questions based only on these notes.

- Cover the most important concepts, spread across the whole of the notes.
- Mix recall questions with ones that test understanding or application.
- Each question has exactly 4 options and one clearly correct answer.
- Wrong options should be plausible to someone who hasn't studied, but clearly wrong to someone who has. Avoid "all of the above" and "none of the above".
- Options should be similar in length and style so the answer isn't obvious from its form.
- The explanation (1-2 sentences) says why the correct answer is right.

Return ONLY a JSON array, no other text. Each item:
{{"question": "...", "options": ["...", "...", "...", "..."], "answer": <index 0-3 of the correct option>, "explanation": "..."}}

Notes:
{notes}"""


def parse_ai_json(text):
    if text.startswith("```"):
        text = text.split("\n", 1)[1].rsplit("```", 1)[0].strip()
    return json.loads(text)


def make_cards(notes, num):
    """Ask the AI for flashcards; raises ValueError on bad output."""
    text = ai_text(max_tokens=10000, messages=[{"role": "user", "content": CARDS_PROMPT.format(num=num, notes=notes)}])
    try:
        cards = parse_ai_json(text)
    except Exception:
        raise ValueError("bad json")
    if not isinstance(cards, list):
        raise ValueError("Not a list")
    cards = [
        {"term": str(c["term"]).strip(), "definition": str(c["definition"]).strip()}
        for c in cards if isinstance(c, dict) and c.get("term") and c.get("definition")
    ]
    if not cards:
        raise ValueError("No cards")
    return cards


def make_summary(notes):
    return ai_text(max_tokens=8000, messages=[{"role": "user", "content": SUMMARY_PROMPT.format(notes=notes)}])


def make_test(notes, num):
    text = ai_text(max_tokens=12000, messages=[{"role": "user", "content": TEST_PROMPT.format(num=num, notes=notes)}])
    try:
        raw = parse_ai_json(text)
    except Exception:
        raise ValueError("bad json")
    return clean_test_questions(raw)


def save_card_set(title, cards, description="Generated from notes with AI"):
    db = get_db()
    sid = uuid.uuid4().hex[:12]
    db.execute(
        "INSERT INTO sets(id,user_id,title,description) VALUES(?,?,?,?)",
        (sid, session["user_id"], title, description),
    )
    for i, c in enumerate(cards):
        db.execute(
            "INSERT INTO cards(id,set_id,term,definition,position) VALUES(?,?,?,?,?)",
            (uuid.uuid4().hex[:12], sid, c["term"], c["definition"], i),
        )
    db.commit()
    return sid


def notes_error(notes):
    if not notes or len(notes) < 20:
        return "Paste at least a few sentences of notes."
    if len(notes) > MAX_NOTES_CHARS:
        return f"Notes are too long — keep them under {MAX_NOTES_CHARS:,} characters."
    return None


def clamp_int(value, default, lo, hi):
    try:
        return max(lo, min(int(value), hi))
    except (TypeError, ValueError):
        return default


@app.route("/api/generate-cards", methods=["POST"])
@login_required
@require_ai
@require_magic_quota
def api_generate_cards():
    """Magic Notes: paste notes/text and AI generates flashcards."""
    d = request.get_json(force=True)
    notes = (d.get("notes") or "").strip()
    title = (d.get("title") or "").strip()
    num_cards = clamp_int(d.get("num_cards"), 20, 5, 50)
    if err := notes_error(notes):
        return jsonify(error=err), 400
    try:
        cards = make_cards(notes, num_cards)
    except ValueError:
        return jsonify(error="AI returned invalid format. Try again."), 500
    record_usage("magic")
    if title:
        return jsonify(ok=True, id=save_card_set(title, cards), cards=cards)
    return jsonify(ok=True, cards=cards)


@app.route("/api/generate-summary", methods=["POST"])
@login_required
@require_ai
@require_magic_quota
def api_generate_summary():
    """Generate a study guide summary from notes."""
    d = request.get_json(force=True)
    notes = (d.get("notes") or "").strip()
    if err := notes_error(notes):
        return jsonify(error=err), 400
    summary = make_summary(notes)
    record_usage("magic")
    return jsonify(ok=True, summary=summary)


def clean_test_questions(raw):
    """Validate AI output into [{question, options[4], answer, explanation}] with shuffled options."""
    if not isinstance(raw, list):
        raise ValueError("Not a list")
    questions = []
    for q in raw:
        if not isinstance(q, dict):
            continue
        prompt = str(q.get("question") or "").strip()
        options = q.get("options")
        answer = q.get("answer")
        if not prompt or not isinstance(options, list) or len(options) != 4:
            continue
        options = [str(o).strip() for o in options]
        if not all(options) or len(set(o.lower() for o in options)) != 4:
            continue
        if isinstance(answer, bool) or not isinstance(answer, int) or not 0 <= answer < 4:
            continue
        correct = options[answer]
        random.shuffle(options)  # models tend to favour one answer position
        questions.append({
            "question": prompt,
            "options": options,
            "answer": options.index(correct),
            "explanation": str(q.get("explanation") or "").strip(),
        })
    if not questions:
        raise ValueError("No questions")
    return questions


@app.route("/api/generate-test", methods=["POST"])
@login_required
@require_ai
@require_magic_quota
def api_generate_test():
    """Magic Notes: generate a multiple-choice practice test from notes."""
    d = request.get_json(force=True)
    notes = (d.get("notes") or "").strip()
    num = clamp_int(d.get("num_questions"), 10, 5, 30)
    if err := notes_error(notes):
        return jsonify(error=err), 400
    try:
        questions = make_test(notes, num)
    except ValueError:
        return jsonify(error="AI returned invalid format. Try again."), 500
    record_usage("magic")
    return jsonify(ok=True, questions=questions)


@app.route("/api/generate-all", methods=["POST"])
@login_required
@require_ai
@require_magic_quota
def api_generate_all():
    """Magic Notes: study notes + flashcard set + practice test in one go (one Magic Notes use)."""
    d = request.get_json(force=True)
    notes = (d.get("notes") or "").strip()
    title = (d.get("title") or "").strip() or "Magic Notes"
    num_cards = clamp_int(d.get("num_cards"), 20, 5, 50)
    num_q = clamp_int(d.get("num_questions"), 10, 5, 30)
    if err := notes_error(notes):
        return jsonify(error=err), 400

    with ThreadPoolExecutor(max_workers=3) as pool:
        jobs = {
            "summary": pool.submit(make_summary, notes),
            "cards": pool.submit(make_cards, notes, num_cards),
            "questions": pool.submit(make_test, notes, num_q),
        }
        results, failed = {}, []
        for key, fut in jobs.items():
            try:
                results[key] = fut.result()
            except AIRefusal:
                raise
            except (ValueError, anthropic.APIError):
                logging.exception("generate-all: %s failed", key)
                failed.append(key)
    if len(failed) == 3:
        return jsonify(error="The AI couldn't process this material. Try again."), 500

    record_usage("magic")
    out = {"ok": True, "failed": failed, "summary": results.get("summary"),
           "questions": results.get("questions"), "cards": results.get("cards")}
    if "cards" in results:
        out["set_id"] = save_card_set(title, results["cards"], "Generated from an uploaded file with AI")
    return jsonify(out)


@app.errorhandler(413)
def handle_too_large(e):
    return jsonify(error=f"That file is too big — the limit is {MAX_UPLOAD_MB} MB."), 413


# ── File upload → text ───────────────────────────────────────────────────────

TEXT_EXTS = {".txt", ".md", ".markdown", ".csv", ".tsv", ".html", ".htm", ".rtf", ".json", ".tex"}
IMAGE_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
               ".webp": "image/webp", ".gif": "image/gif"}
LEGACY_EXTS = {".doc": ".docx", ".ppt": ".pptx", ".xls": ".xlsx"}
MEDIA_EXTS = {".mp3", ".m4a", ".wav", ".mp4", ".mov", ".webm", ".ogg", ".aac"}


def extract_pdf(data):
    from pypdf import PdfReader
    reader = PdfReader(io.BytesIO(data))
    return "\n\n".join((page.extract_text() or "").strip() for page in reader.pages)


def extract_docx(data):
    import docx
    doc = docx.Document(io.BytesIO(data))
    parts = [p.text for p in doc.paragraphs if p.text.strip()]
    for table in doc.tables:
        for row in table.rows:
            cells = [c.text.strip() for c in row.cells if c.text.strip()]
            if cells:
                parts.append(" | ".join(cells))
    return "\n".join(parts)


def extract_pptx(data):
    from pptx import Presentation
    prs = Presentation(io.BytesIO(data))
    slides = []
    for i, slide in enumerate(prs.slides, 1):
        lines = []
        for shape in slide.shapes:
            if shape.has_text_frame:
                lines += [p.text for p in shape.text_frame.paragraphs if p.text.strip()]
            elif getattr(shape, "has_table", False) and shape.has_table:
                for row in shape.table.rows:
                    cells = [c.text.strip() for c in row.cells if c.text.strip()]
                    if cells:
                        lines.append(" | ".join(cells))
        if slide.has_notes_slide:
            note = slide.notes_slide.notes_text_frame.text.strip()
            if note:
                lines.append(f"Speaker notes: {note}")
        if lines:
            slides.append(f"Slide {i}:\n" + "\n".join(lines))
    return "\n\n".join(slides)


def extract_xlsx(data):
    from openpyxl import load_workbook
    wb = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    parts = []
    for ws in wb.worksheets:
        rows = [" | ".join(str(v) for v in row if v is not None) for row in ws.iter_rows(values_only=True)]
        rows = [r for r in rows if r.strip()]
        if rows:
            parts.append(f"Sheet {ws.title}:\n" + "\n".join(rows))
    return "\n\n".join(parts)


def extract_plain(data, ext):
    text = data.decode("utf-8", errors="replace")
    if ext in (".html", ".htm"):
        text = re.sub(r"(?is)<(script|style).*?</\1>", " ", text)
        text = html.unescape(re.sub(r"<[^>]+>", " ", text))
    elif ext == ".rtf":
        text = re.sub(r"\\'[0-9a-f]{2}|\\[a-z]+-?\d* ?|[{}]", "", text)
    return text


def ai_transcribe(block):
    """Use Claude to read a scanned PDF or a photo of notes."""
    return ai_text(max_tokens=8000, messages=[{"role": "user", "content": [
        block,
        {"type": "text", "text": "Transcribe all the study content in this file as plain text "
                                 "(headings, bullet points, tables as simple rows, diagram labels). "
                                 "Output only the transcription."},
    ]}])


@app.route("/api/extract-text", methods=["POST"])
@login_required
def api_extract_text():
    """Turn an uploaded lecture file (PDF, PowerPoint, Word, image, text...) into notes text."""
    f = request.files.get("file")
    if not f or not f.filename:
        return jsonify(error="Choose a file to upload."), 400
    ext = Path(f.filename).suffix.lower()
    data = f.read()
    if not data:
        return jsonify(error="That file is empty."), 400

    if ext in LEGACY_EXTS:
        return jsonify(error=f"Old {ext} files aren't supported. Save it as {LEGACY_EXTS[ext]} and upload that."), 400
    if ext in MEDIA_EXTS:
        return jsonify(error="Audio and video recordings aren't supported yet. Upload the slides, "
                             "a transcript or your notes instead."), 400
    try:
        if ext == ".pdf":
            text = extract_pdf(data)
            if len(text.strip()) < 100:  # probably scanned — let the AI read it
                if not ai_client:
                    return jsonify(error="This PDF looks scanned and has no readable text."), 400
                text = ai_transcribe({"type": "document", "source": {
                    "type": "base64", "media_type": "application/pdf",
                    "data": base64.b64encode(data).decode()}})
        elif ext == ".docx":
            text = extract_docx(data)
        elif ext == ".pptx":
            text = extract_pptx(data)
        elif ext == ".xlsx":
            text = extract_xlsx(data)
        elif ext in IMAGE_TYPES:
            if not ai_client:
                return jsonify(error="Reading images needs the AI to be configured."), 503
            if len(data) > 5 * 1024 * 1024:
                return jsonify(error="Images must be under 5 MB."), 400
            text = ai_transcribe({"type": "image", "source": {
                "type": "base64", "media_type": IMAGE_TYPES[ext],
                "data": base64.b64encode(data).decode()}})
        elif ext in TEXT_EXTS or not ext:
            text = extract_plain(data, ext)
        else:
            return jsonify(error=f"{ext} files aren't supported. Try PDF, PowerPoint, Word, Excel, "
                                 "an image, or a text file."), 400
    except (AIRefusal, anthropic.APIError):
        raise
    except Exception:
        logging.exception("Failed to read upload %s", f.filename)
        return jsonify(error="Couldn't read that file. Is it damaged or password-protected?"), 400

    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n\s*\n\s*\n+", "\n\n", text).strip()
    if len(text) < 20:
        return jsonify(error="Couldn't find any text in that file."), 400
    truncated = len(text) > MAX_NOTES_CHARS
    if truncated:
        text = text[:MAX_NOTES_CHARS]
    return jsonify(ok=True, text=text, truncated=truncated, filename=f.filename,
                   title=Path(f.filename).stem.replace("_", " ").strip())


@app.route("/api/chat", methods=["POST"])
@login_required
@require_ai
@require_tutor_quota
def api_chat():
    """AI homework help / Q-Chat: ask questions, get explanations."""
    d = request.get_json(force=True)
    messages = d.get("messages", [])
    context = d.get("context", "")

    system_prompt = "You are StudyBlitz AI, a friendly and knowledgeable study tutor. Help students understand concepts, solve problems, and learn effectively. Give clear, step-by-step explanations. Use examples when helpful. If a student is wrong, gently guide them to the right answer rather than just giving it away."
    if context:
        system_prompt += f"\n\nThe student is currently studying this set:\n{str(context)[:MAX_NOTES_CHARS]}"

    api_messages = []
    for m in messages[-20:]:  # keep last 20 messages
        if m.get("role") in ("user", "assistant") and isinstance(m.get("content"), str):
            api_messages.append({"role": m["role"], "content": m["content"][:MAX_CHAT_CHARS]})

    if not api_messages or api_messages[-1]["role"] != "user":
        return jsonify(error="Ask a question first."), 400

    reply = ai_text(
        max_tokens=4000,
        system=system_prompt,
        messages=api_messages,
    )
    record_usage("tutor")
    return jsonify(ok=True, reply=reply, tutor=tutor_quota_info(current_user()))


@app.route("/api/explain-card", methods=["POST"])
@login_required
@require_ai
@require_tutor_quota
def api_explain_card():
    """Get a detailed explanation of a flashcard term."""
    d = request.get_json(force=True)
    term = str(d.get("term", ""))[:500]
    definition = str(d.get("definition", ""))[:2000]

    explanation = ai_text(
        max_tokens=4000,
        messages=[{"role": "user", "content": f"""Explain this concept in a way that helps a student deeply understand it:

Term: {term}
Definition: {definition}

Provide:
1. A simple explanation in everyday language
2. An example or analogy
3. Why it matters / how it connects to related concepts
4. A memory trick or mnemonic if applicable

Keep it concise but thorough."""}],
    )
    record_usage("tutor")
    return jsonify(ok=True, explanation=explanation, tutor=tutor_quota_info(current_user()))


if __name__ == "__main__":
    debug = not IS_PRODUCTION
    port = int(os.environ.get("PORT", 5055))
    app.run(debug=debug, host="0.0.0.0", port=port)
