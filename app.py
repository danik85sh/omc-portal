"""
OMC Portal — a members' area for an Owners' Management Company.

Access is limited to known members (directors + owners), who sign in with an
email magic-link. Roles:

  * Directors  — full control: post agenda items, schedule meetings, create
    polls (directors-only or all-members), review owner submissions (approve to
    share with owners, or convert into an agenda item), and manage the member
    list.
  * Owners     — read the agenda, meetings and results; submit reports by
    category (private to directors until approved); vote on polls open to them.

Single-file Flask app. Data in PostgreSQL (DATABASE_URL, e.g. Neon) or SQLite
locally. Run with `python app.py` (dev) or `gunicorn app:app` (production).
"""
import os
import secrets
import smtplib
from datetime import datetime, timedelta
from email.message import EmailMessage
from functools import wraps

import requests
from flask import (Flask, g, redirect, render_template, request, session,
                   url_for, flash, abort)

try:
    from dotenv import load_dotenv
    load_dotenv()
except Exception:
    pass

import ai
import database

# ---------------------------------------------------------------- config
app = Flask(__name__)
app.config["SECRET_KEY"] = os.environ.get("SECRET_KEY", "dev-secret-change-me")
BASE_URL = os.environ.get("BASE_URL", "http://127.0.0.1:5000").rstrip("/")
DIRECTOR_EMAILS = {e.strip().lower() for e in
                   os.environ.get("DIRECTOR_EMAILS", "").split(",") if e.strip()}
TOKEN_TTL_MIN = 30

# Report categories owners can submit under. (key, label)
CATEGORIES = [
    ("maintenance", "Maintenance / improvement issue"),
    ("incident", "Incident for Absolute"),
    ("cctv", "CCTV request"),
    ("suggestion", "Suggestion / feedback"),
    ("other", "Other"),
]
CATEGORY_LABELS = dict(CATEGORIES)

# Update/announcement categories directors can post under. (key, label)
UPDATE_CATEGORIES = [
    ("maintenance", "Maintenance"),
    ("improvement", "Improvement"),
    ("upcoming", "Upcoming work"),
    ("general", "General"),
]
UPDATE_LABELS = dict(UPDATE_CATEGORIES)

CCTV_TERMS_DEFAULT = (
    "Replace this text with the OMC's CCTV terms and conditions.\n\n"
    "Owners can request CCTV footage using the button below. Set out here how "
    "requests are handled, who may access footage, how long it is retained, and "
    "any data-protection points relevant to the development. A director can edit "
    "this page at any time using the Edit button."
)

# ---------------------------------------------------------------- database
SCHEMA = """
CREATE TABLE IF NOT EXISTS members (
    id INTEGER PRIMARY KEY,
    email TEXT UNIQUE NOT NULL,
    role TEXT NOT NULL DEFAULT 'owner',
    active INTEGER NOT NULL DEFAULT 1,
    added_by TEXT,
    created_at TEXT NOT NULL,
    last_login TEXT
);
CREATE TABLE IF NOT EXISTS login_tokens (
    token TEXT PRIMARY KEY,
    email TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    used INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS meetings (
    id INTEGER PRIMARY KEY,
    title TEXT NOT NULL,
    scheduled_for TEXT,
    location TEXT,
    notes TEXT,
    status TEXT NOT NULL DEFAULT 'planned',
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS agenda_items (
    id INTEGER PRIMARY KEY,
    meeting_id INTEGER,
    title TEXT NOT NULL,
    body TEXT NOT NULL,
    author_email TEXT,
    is_anonymous INTEGER NOT NULL DEFAULT 0,
    ai_summary TEXT,
    ai_category TEXT,
    ai_priority TEXT,
    ai_point TEXT,
    status TEXT NOT NULL DEFAULT 'open',
    source_submission_id INTEGER,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS submissions (
    id INTEGER PRIMARY KEY,
    category TEXT NOT NULL DEFAULT 'other',
    title TEXT NOT NULL,
    body TEXT NOT NULL,
    author_email TEXT,
    ai_summary TEXT,
    ai_category TEXT,
    ai_priority TEXT,
    ai_point TEXT,
    status TEXT NOT NULL DEFAULT 'pending',
    shared INTEGER NOT NULL DEFAULT 0,
    agenda_item_id INTEGER,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS polls (
    id INTEGER PRIMARY KEY,
    meeting_id INTEGER,
    question TEXT NOT NULL,
    audience TEXT NOT NULL DEFAULT 'all',
    closes_at TEXT,
    is_closed INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS poll_options (
    id INTEGER PRIMARY KEY,
    poll_id INTEGER NOT NULL,
    label TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS votes (
    id INTEGER PRIMARY KEY,
    poll_id INTEGER NOT NULL,
    option_id INTEGER NOT NULL,
    voter_email TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE (poll_id, voter_email)
);
CREATE TABLE IF NOT EXISTS updates (
    id INTEGER PRIMARY KEY,
    title TEXT NOT NULL,
    body TEXT NOT NULL,
    category TEXT NOT NULL DEFAULT 'general',
    author_email TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS pages (
    id INTEGER PRIMARY KEY,
    key TEXT UNIQUE NOT NULL,
    title TEXT NOT NULL,
    body TEXT NOT NULL,
    updated_at TEXT,
    updated_by TEXT
);
"""


def get_db():
    if "db" not in g:
        g.db = database.connect()
    return g.db


@app.teardown_appcontext
def close_db(_exc):
    db = g.pop("db", None)
    if db is not None:
        db.close()


def init_db():
    database.init(SCHEMA)
    database.migrate()
    seed_directors()
    seed_pages()


def seed_pages():
    """Create default editable pages (e.g. CCTV terms) if missing."""
    conn = database.connect()
    row = conn.execute("SELECT id FROM pages WHERE key = ?", ("cctv_terms",)).fetchone()
    if not row:
        conn.execute(
            "INSERT INTO pages (key, title, body, updated_at, updated_by) "
            "VALUES (?,?,?,?,?)",
            ("cctv_terms", "CCTV — Terms & Conditions", CCTV_TERMS_DEFAULT,
             now(), "system"))
        conn.commit()
    conn.close()


def seed_directors():
    """Ensure the configured director emails exist as active directors."""
    if not DIRECTOR_EMAILS:
        return
    conn = database.connect()
    for email in DIRECTOR_EMAILS:
        row = conn.execute("SELECT id FROM members WHERE email = ?", (email,)).fetchone()
        if row:
            conn.execute("UPDATE members SET role='director', active=1 WHERE email=?",
                         (email,))
        else:
            conn.execute(
                "INSERT INTO members (email, role, active, added_by, created_at) "
                "VALUES (?,?,1,?,?)", (email, "director", "system", now()))
    conn.commit()
    conn.close()


# ---------------------------------------------------------------- helpers
def now():
    return datetime.utcnow().isoformat(timespec="seconds")


def current_user():
    email = session.get("email")
    if not email:
        return None
    return get_db().execute(
        "SELECT * FROM members WHERE email = ? AND active = 1", (email,)).fetchone()


@app.context_processor
def inject_user():
    u = current_user()
    pending = 0
    if u and u["role"] == "director":
        pending = get_db().execute(
            "SELECT COUNT(*) c FROM submissions WHERE status='pending'").fetchone()["c"]
    return {"user": u, "pending_count": pending, "category_labels": CATEGORY_LABELS}


def login_required(view):
    @wraps(view)
    def wrapped(*a, **kw):
        if not current_user():
            flash("Please sign in to continue.", "warn")
            return redirect(url_for("login"))
        return view(*a, **kw)
    return wrapped


def director_required(view):
    @wraps(view)
    def wrapped(*a, **kw):
        u = current_user()
        if not u or u["role"] != "director":
            abort(403)
        return view(*a, **kw)
    return wrapped


def active_director_count(conn, exclude_email=None):
    if exclude_email:
        return conn.execute(
            "SELECT COUNT(*) c FROM members WHERE role='director' AND active=1 "
            "AND email != ?", (exclude_email,)).fetchone()["c"]
    return conn.execute(
        "SELECT COUNT(*) c FROM members WHERE role='director' AND active=1"
    ).fetchone()["c"]


def send_login_email(email, link):
    """Send the magic-link email via Brevo HTTP API (works where SMTP is
    blocked, e.g. Render). Falls back to SMTP, then to logging. Never raises."""
    subject = "Your OMC Portal sign-in link"
    text = f"Click to sign in (valid {TOKEN_TTL_MIN} minutes):\n\n{link}\n"
    sender = os.environ.get("SMTP_FROM", "omc-portal@example.com")
    try:
        brevo_key = os.environ.get("BREVO_API_KEY")
        if brevo_key:
            r = requests.post(
                "https://api.brevo.com/v3/smtp/email",
                headers={"api-key": brevo_key,
                         "accept": "application/json",
                         "content-type": "application/json"},
                json={"sender": {"email": sender, "name": "OMC Portal"},
                      "to": [{"email": email}],
                      "subject": subject,
                      "textContent": text},
                timeout=15)
            r.raise_for_status()
            print(f"[mail] Brevo API: sent to {email}")
            return True
        host = os.environ.get("SMTP_HOST")
        if host:
            msg = EmailMessage()
            msg["Subject"] = subject
            msg["From"] = sender
            msg["To"] = email
            msg.set_content(text)
            with smtplib.SMTP(host, int(os.environ.get("SMTP_PORT", 587)),
                              timeout=15) as s:
                s.starttls()
                user = os.environ.get("SMTP_USER")
                if user:
                    s.login(user, os.environ.get("SMTP_PASSWORD", ""))
                s.send_message(msg)
            print(f"[mail] SMTP: sent to {email}")
            return True
    except Exception as exc:  # noqa: BLE001
        print(f"[mail] send failed ({exc}); link logged below.")
    print(f"\n[magic-link] for {email}:\n  {link}\n")
    return False


# ---------------------------------------------------------------- auth
@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        if "@" not in email:
            flash("Please enter a valid email address.", "error")
            return redirect(url_for("login"))
        db = get_db()
        member = db.execute(
            "SELECT * FROM members WHERE email = ? AND active = 1", (email,)).fetchone()
        if not member:
            flash("That email isn't on the members list yet. "
                  "Please ask a director to add you.", "warn")
            return redirect(url_for("login"))
        token = secrets.token_urlsafe(32)
        expires = (datetime.utcnow() + timedelta(minutes=TOKEN_TTL_MIN)).isoformat()
        db.execute("INSERT INTO login_tokens (token, email, expires_at) VALUES (?,?,?)",
                   (token, email, expires))
        db.commit()
        link = f"{BASE_URL}{url_for('magic', token=token)}"
        send_login_email(email, link)
        flash("Check your email for a sign-in link. "
              "(If email isn't configured, the link is in the server log.)", "ok")
        return redirect(url_for("login"))
    return render_template("login.html")


@app.route("/magic/<token>")
def magic(token):
    db = get_db()
    row = db.execute("SELECT * FROM login_tokens WHERE token = ?", (token,)).fetchone()
    if (not row or row["used"]
            or datetime.fromisoformat(row["expires_at"]) < datetime.utcnow()):
        flash("That sign-in link is invalid or has expired.", "error")
        return redirect(url_for("login"))
    db.execute("UPDATE login_tokens SET used = 1 WHERE token = ?", (token,))
    email = row["email"]
    member = db.execute(
        "SELECT * FROM members WHERE email = ? AND active = 1", (email,)).fetchone()
    if not member:
        db.commit()
        flash("Your email isn't on the members list. Please ask a director to add you.",
              "error")
        return redirect(url_for("login"))
    db.execute("UPDATE members SET last_login = ? WHERE email = ?", (now(), email))
    db.commit()
    session["email"] = email
    flash("You're signed in.", "ok")
    return redirect(url_for("index"))


@app.route("/logout")
def logout():
    session.clear()
    flash("Signed out.", "ok")
    return redirect(url_for("index"))


# ---------------------------------------------------------------- health
@app.route("/healthz")
def healthz():
    """Lightweight keep-alive / uptime check. No DB access."""
    return "ok", 200


# ---------------------------------------------------------------- home
@app.route("/")
@login_required
def index():
    db = get_db()
    u = current_user()
    meetings = db.execute(
        "SELECT * FROM meetings WHERE status != 'archived' "
        "ORDER BY COALESCE(scheduled_for, created_at) DESC LIMIT 5").fetchall()
    open_items = db.execute(
        "SELECT * FROM agenda_items WHERE status = 'open' "
        "ORDER BY created_at DESC LIMIT 8").fetchall()
    latest_updates = db.execute(
        "SELECT * FROM updates ORDER BY created_at DESC LIMIT 4").fetchall()
    polls = [p for p in _polls_with_results(db, u)
             if not p["poll"]["is_closed"]]
    return render_template("index.html", meetings=meetings, items=open_items,
                           polls=polls, updates=latest_updates,
                           update_labels=UPDATE_LABELS)


# ---------------------------------------------------------------- agenda
@app.route("/agenda")
@login_required
def agenda():
    items = get_db().execute(
        "SELECT * FROM agenda_items ORDER BY "
        "CASE ai_priority WHEN 'high' THEN 0 WHEN 'medium' THEN 1 ELSE 2 END, "
        "created_at DESC").fetchall()
    return render_template("agenda.html", items=items)


@app.route("/agenda/new", methods=["GET", "POST"])
@director_required
def new_item():
    if request.method == "POST":
        title = request.form.get("title", "").strip()
        body = request.form.get("body", "").strip()
        if not title or not body:
            flash("Please provide both a title and details.", "error")
            return redirect(url_for("new_item"))
        db = get_db()
        db.execute(
            "INSERT INTO agenda_items "
            "(title, body, author_email, status, created_at) "
            "VALUES (?,?,?, 'open', ?)",
            (title, body, session["email"], now()))
        db.commit()
        flash("Agenda item added.", "ok")
        return redirect(url_for("agenda"))
    return render_template("new_item.html")


@app.route("/agenda/<int:item_id>")
@login_required
def item(item_id):
    db = get_db()
    row = db.execute("SELECT * FROM agenda_items WHERE id = ?", (item_id,)).fetchone()
    if not row:
        abort(404)
    source = None
    if row["source_submission_id"] and current_user()["role"] == "director":
        source = db.execute("SELECT * FROM submissions WHERE id = ?",
                            (row["source_submission_id"],)).fetchone()
    return render_template("item.html", item=row, source=source)


@app.route("/agenda/<int:item_id>/status", methods=["POST"])
@director_required
def item_status(item_id):
    new_status = request.form.get("status", "open")
    meeting_id = request.form.get("meeting_id") or None
    db = get_db()
    db.execute("UPDATE agenda_items SET status = ?, meeting_id = ? WHERE id = ?",
               (new_status, meeting_id, item_id))
    db.commit()
    flash("Agenda item updated.", "ok")
    return redirect(url_for("item", item_id=item_id))


# ---------------------------------------------------------------- submissions
@app.route("/submit", methods=["GET", "POST"])
@login_required
def submit():
    if request.method == "POST":
        category = request.form.get("category", "other")
        if category not in CATEGORY_LABELS:
            category = "other"
        title = request.form.get("title", "").strip()
        body = request.form.get("body", "").strip()
        if not title or not body:
            flash("Please provide a short title and some details.", "error")
            return redirect(url_for("submit"))
        analysis = ai.analyze(title, body)
        db = get_db()
        db.execute(
            "INSERT INTO submissions (category, title, body, author_email, "
            "ai_summary, ai_category, ai_priority, ai_point, status, created_at) "
            "VALUES (?,?,?,?,?,?,?,?, 'pending', ?)",
            (category, title, body, session["email"], analysis["summary"],
             analysis["category"], analysis["priority"], analysis["agenda_point"],
             now()))
        db.commit()
        flash("Thank you — your report has been sent to the directors.", "ok")
        return redirect(url_for("reports"))
    preselect = request.args.get("category", "")
    return render_template("submit.html", categories=CATEGORIES,
                           preselect=preselect)


@app.route("/reports")
@login_required
def reports():
    db = get_db()
    u = current_user()
    if u["role"] == "director":
        status = request.args.get("status", "pending")
        if status == "all":
            rows = db.execute(
                "SELECT * FROM submissions ORDER BY created_at DESC").fetchall()
        else:
            rows = db.execute(
                "SELECT * FROM submissions WHERE status = ? ORDER BY created_at DESC",
                (status,)).fetchall()
        return render_template("reports_director.html", rows=rows, status=status)
    # Owner view: own submissions + approved/shared submissions (author hidden).
    mine = db.execute(
        "SELECT * FROM submissions WHERE author_email = ? ORDER BY created_at DESC",
        (u["email"],)).fetchall()
    shared = db.execute(
        "SELECT * FROM submissions WHERE shared = 1 AND author_email != ? "
        "ORDER BY created_at DESC", (u["email"],)).fetchall()
    return render_template("reports_owner.html", mine=mine, shared=shared)


@app.route("/submissions/<int:sid>")
@login_required
def submission(sid):
    db = get_db()
    u = current_user()
    s = db.execute("SELECT * FROM submissions WHERE id = ?", (sid,)).fetchone()
    if not s:
        abort(404)
    is_director = u["role"] == "director"
    is_owner_view = (s["author_email"] == u["email"]) or s["shared"]
    if not is_director and not is_owner_view:
        abort(403)
    # Hide author from owners who aren't the submitter.
    show_author = is_director or (s["author_email"] == u["email"])
    return render_template("submission.html", s=s, show_author=show_author,
                           is_director=is_director)


@app.route("/submissions/<int:sid>/approve", methods=["POST"])
@director_required
def approve_submission(sid):
    db = get_db()
    db.execute("UPDATE submissions SET shared = 1, status = 'approved' WHERE id = ?",
               (sid,))
    db.commit()
    flash("Shared with owners.", "ok")
    return redirect(request.referrer or url_for("reports"))


@app.route("/submissions/<int:sid>/close", methods=["POST"])
@director_required
def close_submission(sid):
    db = get_db()
    db.execute("UPDATE submissions SET status = 'closed' WHERE id = ?", (sid,))
    db.commit()
    flash("Submission closed.", "ok")
    return redirect(request.referrer or url_for("reports"))


@app.route("/submissions/<int:sid>/convert", methods=["POST"])
@director_required
def convert_submission(sid):
    db = get_db()
    s = db.execute("SELECT * FROM submissions WHERE id = ?", (sid,)).fetchone()
    if not s:
        abort(404)
    cur = db.execute(
        "INSERT INTO agenda_items (title, body, author_email, ai_summary, "
        "ai_category, ai_priority, ai_point, status, source_submission_id, created_at) "
        "VALUES (?,?,?,?,?,?,?, 'open', ?, ?) RETURNING id",
        (s["title"], s["body"], None, s["ai_summary"], s["ai_category"],
         s["ai_priority"], s["ai_point"], sid, now()))
    aid = cur.lastrowid
    db.execute("UPDATE submissions SET status='converted', agenda_item_id=? WHERE id=?",
               (aid, sid))
    db.commit()
    flash("Converted to an agenda item.", "ok")
    return redirect(url_for("item", item_id=aid))


# ---------------------------------------------------------------- members
@app.route("/members")
@director_required
def members():
    rows = get_db().execute(
        "SELECT * FROM members ORDER BY role, email").fetchall()
    return render_template("members.html", members=rows)


@app.route("/members/add", methods=["POST"])
@director_required
def add_member():
    email = request.form.get("email", "").strip().lower()
    role = request.form.get("role", "owner")
    if role not in ("owner", "director"):
        role = "owner"
    if "@" not in email:
        flash("Please enter a valid email address.", "error")
        return redirect(url_for("members"))
    db = get_db()
    existing = db.execute("SELECT id FROM members WHERE email = ?", (email,)).fetchone()
    if existing:
        db.execute("UPDATE members SET role = ?, active = 1 WHERE email = ?",
                   (role, email))
        flash(f"{email} updated.", "ok")
    else:
        db.execute(
            "INSERT INTO members (email, role, active, added_by, created_at) "
            "VALUES (?,?,1,?,?)", (email, role, session["email"], now()))
        flash(f"Added {email} as {role}.", "ok")
    db.commit()
    return redirect(url_for("members"))


@app.route("/members/<int:mid>/role", methods=["POST"])
@director_required
def member_role(mid):
    db = get_db()
    m = db.execute("SELECT * FROM members WHERE id = ?", (mid,)).fetchone()
    if not m:
        abort(404)
    new_role = "owner" if m["role"] == "director" else "director"
    if new_role == "owner" and m["active"] and active_director_count(db, m["email"]) == 0:
        flash("You can't demote the last active director.", "error")
        return redirect(url_for("members"))
    db.execute("UPDATE members SET role = ? WHERE id = ?", (new_role, mid))
    db.commit()
    flash(f"{m['email']} is now a {new_role}.", "ok")
    return redirect(url_for("members"))


@app.route("/members/<int:mid>/active", methods=["POST"])
@director_required
def member_active(mid):
    db = get_db()
    m = db.execute("SELECT * FROM members WHERE id = ?", (mid,)).fetchone()
    if not m:
        abort(404)
    new_active = 0 if m["active"] else 1
    if (not new_active and m["role"] == "director"
            and active_director_count(db, m["email"]) == 0):
        flash("You can't deactivate the last active director.", "error")
        return redirect(url_for("members"))
    db.execute("UPDATE members SET active = ? WHERE id = ?", (new_active, mid))
    db.commit()
    flash(f"{m['email']} {'reactivated' if new_active else 'deactivated'}.", "ok")
    return redirect(url_for("members"))


@app.route("/members/<int:mid>/remove", methods=["POST"])
@director_required
def member_remove(mid):
    db = get_db()
    m = db.execute("SELECT * FROM members WHERE id = ?", (mid,)).fetchone()
    if not m:
        abort(404)
    if m["role"] == "director" and m["active"] and active_director_count(db, m["email"]) == 0:
        flash("You can't remove the last active director.", "error")
        return redirect(url_for("members"))
    db.execute("DELETE FROM members WHERE id = ?", (mid,))
    db.commit()
    flash(f"Removed {m['email']}.", "ok")
    return redirect(url_for("members"))


# ---------------------------------------------------------------- updates
@app.route("/updates")
@login_required
def updates():
    rows = get_db().execute(
        "SELECT * FROM updates ORDER BY created_at DESC").fetchall()
    return render_template("updates.html", updates=rows,
                           update_labels=UPDATE_LABELS)


@app.route("/updates/new", methods=["GET", "POST"])
@director_required
def new_update():
    if request.method == "POST":
        title = request.form.get("title", "").strip()
        body = request.form.get("body", "").strip()
        category = request.form.get("category", "general")
        if category not in UPDATE_LABELS:
            category = "general"
        if not title or not body:
            flash("Please provide a title and some details.", "error")
            return redirect(url_for("new_update"))
        db = get_db()
        db.execute(
            "INSERT INTO updates (title, body, category, author_email, created_at) "
            "VALUES (?,?,?,?,?)",
            (title, body, category, session["email"], now()))
        db.commit()
        flash("Update posted.", "ok")
        return redirect(url_for("updates"))
    return render_template("new_update.html", categories=UPDATE_CATEGORIES)


@app.route("/updates/<int:uid>/delete", methods=["POST"])
@director_required
def delete_update(uid):
    db = get_db()
    db.execute("DELETE FROM updates WHERE id = ?", (uid,))
    db.commit()
    flash("Update deleted.", "ok")
    return redirect(url_for("updates"))


# ---------------------------------------------------------------- CCTV page
@app.route("/cctv")
@login_required
def cctv():
    page = get_db().execute(
        "SELECT * FROM pages WHERE key = ?", ("cctv_terms",)).fetchone()
    return render_template("cctv.html", page=page)


@app.route("/cctv/edit", methods=["GET", "POST"])
@director_required
def cctv_edit():
    db = get_db()
    page = db.execute("SELECT * FROM pages WHERE key = ?", ("cctv_terms",)).fetchone()
    if request.method == "POST":
        title = request.form.get("title", "").strip() or "CCTV — Terms & Conditions"
        body = request.form.get("body", "").strip()
        db.execute(
            "UPDATE pages SET title=?, body=?, updated_at=?, updated_by=? WHERE key=?",
            (title, body, now(), session["email"], "cctv_terms"))
        db.commit()
        flash("CCTV terms updated.", "ok")
        return redirect(url_for("cctv"))
    return render_template("edit_page.html", page=page)


# ---------------------------------------------------------------- meetings
@app.route("/meetings")
@login_required
def meetings():
    rows = get_db().execute(
        "SELECT * FROM meetings ORDER BY COALESCE(scheduled_for, created_at) DESC"
    ).fetchall()
    return render_template("meetings.html", meetings=rows)


@app.route("/meetings/new", methods=["GET", "POST"])
@director_required
def new_meeting():
    if request.method == "POST":
        title = request.form.get("title", "").strip()
        scheduled_for = request.form.get("scheduled_for", "").strip() or None
        location = request.form.get("location", "").strip()
        notes = request.form.get("notes", "").strip()
        if not title:
            flash("Please give the meeting a title.", "error")
            return redirect(url_for("new_meeting"))
        db = get_db()
        cur = db.execute(
            "INSERT INTO meetings (title, scheduled_for, location, notes, created_at) "
            "VALUES (?,?,?,?,?) RETURNING id",
            (title, scheduled_for, location, notes, now()))
        db.commit()
        return redirect(url_for("meeting", meeting_id=cur.lastrowid))
    return render_template("new_meeting.html")


@app.route("/meetings/<int:meeting_id>")
@login_required
def meeting(meeting_id):
    db = get_db()
    u = current_user()
    m = db.execute("SELECT * FROM meetings WHERE id = ?", (meeting_id,)).fetchone()
    if not m:
        abort(404)
    items = db.execute(
        "SELECT * FROM agenda_items WHERE meeting_id = ? ORDER BY "
        "CASE ai_priority WHEN 'high' THEN 0 WHEN 'medium' THEN 1 ELSE 2 END",
        (meeting_id,)).fetchall()
    polls = _polls_with_results(db, u, meeting_id=meeting_id)
    unassigned = db.execute(
        "SELECT * FROM agenda_items WHERE meeting_id IS NULL AND status='open' "
        "ORDER BY created_at DESC").fetchall()
    return render_template("meeting.html", meeting=m, items=items,
                           polls=polls, unassigned=unassigned)


# ---------------------------------------------------------------- voting
def _polls_with_results(db, viewer, meeting_id=None):
    """Return polls visible to `viewer` with counts and eligibility.
    Owners only see all-members polls; directors see every poll."""
    if meeting_id is not None:
        polls = db.execute("SELECT * FROM polls WHERE meeting_id = ? "
                           "ORDER BY created_at", (meeting_id,)).fetchall()
    else:
        polls = db.execute("SELECT * FROM polls ORDER BY created_at DESC").fetchall()
    is_director = bool(viewer) and viewer["role"] == "director"
    result = []
    for p in polls:
        if p["audience"] == "directors" and not is_director:
            continue
        options = db.execute("SELECT * FROM poll_options WHERE poll_id = ?",
                             (p["id"],)).fetchall()
        counts, total = [], 0
        for o in options:
            n = db.execute("SELECT COUNT(*) c FROM votes WHERE option_id = ?",
                           (o["id"],)).fetchone()["c"]
            total += n
            counts.append({"id": o["id"], "label": o["label"], "count": n})
        for c in counts:
            c["pct"] = round(100 * c["count"] / total) if total else 0
        my_vote = None
        if viewer:
            mv = db.execute(
                "SELECT option_id FROM votes WHERE poll_id=? AND voter_email=?",
                (p["id"], viewer["email"])).fetchone()
            my_vote = mv["option_id"] if mv else None
        eligible = bool(viewer) and (p["audience"] == "all" or is_director)
        result.append({"poll": p, "options": counts, "total": total,
                       "my_vote": my_vote, "eligible": eligible})
    return result


@app.route("/polls")
@login_required
def polls():
    return render_template("polls.html",
                           polls=_polls_with_results(get_db(), current_user()))


@app.route("/polls/new", methods=["GET", "POST"])
@director_required
def new_poll():
    if request.method == "POST":
        question = request.form.get("question", "").strip()
        audience = request.form.get("audience", "all")
        if audience not in ("all", "directors"):
            audience = "all"
        meeting_id = request.form.get("meeting_id") or None
        closes_at = request.form.get("closes_at", "").strip() or None
        options = [o.strip() for o in request.form.getlist("options") if o.strip()]
        if not question or len(options) < 2:
            flash("A poll needs a question and at least two options.", "error")
            return redirect(url_for("new_poll"))
        db = get_db()
        cur = db.execute(
            "INSERT INTO polls (meeting_id, question, audience, closes_at, created_at) "
            "VALUES (?,?,?,?,?) RETURNING id",
            (meeting_id, question, audience, closes_at, now()))
        pid = cur.lastrowid
        for label in options:
            db.execute("INSERT INTO poll_options (poll_id, label) VALUES (?,?)",
                       (pid, label))
        db.commit()
        flash("Poll created.", "ok")
        return redirect(url_for("polls"))
    meetings_list = get_db().execute(
        "SELECT id, title FROM meetings ORDER BY created_at DESC").fetchall()
    return render_template("new_poll.html", meetings=meetings_list)


@app.route("/polls/<int:poll_id>/vote", methods=["POST"])
@login_required
def vote(poll_id):
    db = get_db()
    u = current_user()
    poll = db.execute("SELECT * FROM polls WHERE id = ?", (poll_id,)).fetchone()
    if not poll:
        abort(404)
    if poll["audience"] == "directors" and u["role"] != "director":
        abort(403)
    if poll["is_closed"]:
        flash("This poll is closed.", "error")
        return redirect(request.referrer or url_for("polls"))
    option_id = request.form.get("option_id")
    opt = db.execute("SELECT * FROM poll_options WHERE id=? AND poll_id=?",
                     (option_id, poll_id)).fetchone()
    if not opt:
        flash("Please choose an option.", "error")
        return redirect(request.referrer or url_for("polls"))
    voter = u["email"]
    existing = db.execute("SELECT id FROM votes WHERE poll_id=? AND voter_email=?",
                          (poll_id, voter)).fetchone()
    if existing:
        db.execute("UPDATE votes SET option_id=?, created_at=? WHERE id=?",
                   (option_id, now(), existing["id"]))
    else:
        db.execute("INSERT INTO votes (poll_id, option_id, voter_email, created_at) "
                   "VALUES (?,?,?,?)", (poll_id, option_id, voter, now()))
    db.commit()
    flash("Your vote has been recorded.", "ok")
    return redirect(request.referrer or url_for("polls"))


@app.route("/polls/<int:poll_id>/close", methods=["POST"])
@director_required
def close_poll(poll_id):
    db = get_db()
    db.execute("UPDATE polls SET is_closed = 1 WHERE id = ?", (poll_id,))
    db.commit()
    flash("Poll closed.", "ok")
    return redirect(request.referrer or url_for("polls"))


# ---------------------------------------------------------------- boot
init_db()

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port, debug=True)
