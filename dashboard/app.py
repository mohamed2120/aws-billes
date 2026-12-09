"""ServiceAMX AWS billing dashboard.

Env:
  ADMIN_USER, ADMIN_PASSWORD   login (required)
  SECRET_KEY                   session key (generated and kept in DATA_DIR if unset)
  DATA_DIR                     database + secret (default ./data)
  INVOICES_DIR                 invoice PDFs (default ./invoices)
  SCHEDULE_ENABLED             "true" to generate invoices monthly (default true)
  SCHEDULE_DAY, SCHEDULE_HOUR  default 5 and 9 (container local time, set TZ)
  AWS_ACCESS_KEY_ID / AWS_SECRET_ACCESS_KEY  billing read-only keys
"""
import csv
import hmac
import io
import os
import secrets
import sys
import threading
import time
from datetime import date
from functools import wraps
from pathlib import Path

from flask import (Flask, Response, abort, flash, redirect, render_template, request,
                   send_file, session, url_for)

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import generate_invoices as gen  # noqa: E402

from . import db  # noqa: E402
from .statement import build_statement  # noqa: E402
from . import charts as ch  # noqa: E402

INVOICES_DIR = gen.INVOICES_DIR
ADMIN_USER = os.environ.get("ADMIN_USER", "admin")
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "")


def secret_key():
    if os.environ.get("SECRET_KEY"):
        return os.environ["SECRET_KEY"]
    f = db.DATA_DIR / "secret_key"
    if not f.exists():
        db.DATA_DIR.mkdir(parents=True, exist_ok=True)
        f.write_text(secrets.token_hex(32))
        f.chmod(0o600)
    return f.read_text().strip()


app = Flask(__name__)
app.config.update(SECRET_KEY=secret_key(), SESSION_COOKIE_HTTPONLY=True,
                  SESSION_COOKIE_SAMESITE="Lax",
                  SESSION_COOKIE_SECURE=os.environ.get("COOKIE_SECURE", "false") == "true",
                  PERMANENT_SESSION_LIFETIME=12 * 3600)
db.init()
db.sync_from_reports(INVOICES_DIR)
gen_lock = threading.Lock()


# ---------- helpers ----------
@app.template_filter("money")
def money_filter(cents):
    return f"{(cents or 0) / 100:,.2f}"


@app.template_filter("month_name")
def month_name(ym):
    y, m = map(int, ym.split("-"))
    return date(y, m, 1).strftime("%b %Y")


def currency():
    try:
        return gen.load_config().get("currency", "USD")
    except Exception:
        return "USD"


@app.context_processor
def inject():
    if "csrf" not in session:
        session["csrf"] = secrets.token_hex(16)
    return {"csrf": session["csrf"], "currency": currency(), "user": session.get("user")}


# ---------- auth ----------
FAILED = {}  # ip -> (count, first_fail_ts)
MAX_FAILS, LOCK_SECS = 5, 300


def login_required(view):
    @wraps(view)
    def wrapper(*a, **kw):
        if not session.get("user"):
            return redirect(url_for("login", next=request.path))
        return view(*a, **kw)
    return wrapper


@app.before_request
def csrf_protect():
    if request.method == "POST" and request.endpoint != "login":
        token = session.get("csrf")
        if not token or not hmac.compare_digest(request.form.get("csrf", ""), token):
            abort(400, "Invalid form token, reload the page and try again.")


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        ip = request.headers.get("X-Forwarded-For", request.remote_addr).split(",")[0].strip()
        count, first = FAILED.get(ip, (0, time.time()))
        if count >= MAX_FAILS and time.time() - first < LOCK_SECS:
            flash("Too many failed attempts. Try again in a few minutes.", "error")
            return render_template("login.html"), 429
        ok_user = hmac.compare_digest(request.form.get("username", ""), ADMIN_USER)
        ok_pass = bool(ADMIN_PASSWORD) and hmac.compare_digest(
            request.form.get("password", ""), ADMIN_PASSWORD)
        if ok_user and ok_pass:
            FAILED.pop(ip, None)
            session.clear()
            session.permanent = True
            session["user"] = ADMIN_USER
            nxt = request.args.get("next", "")
            return redirect(nxt if nxt.startswith("/") and not nxt.startswith("//") else url_for("invoices"))
        FAILED[ip] = (count + 1 if time.time() - first < LOCK_SECS else 1,
                      first if time.time() - first < LOCK_SECS else time.time())
        flash("Wrong username or password.", "error")
    return render_template("login.html")


@app.route("/logout", methods=["POST"])
def logout():
    session.clear()
    return redirect(url_for("login"))


# ---------- invoice queries ----------
def filters_from_request():
    a = request.args
    return {k: a.get(k, "") for k in ("month_from", "month_to", "client", "group", "status")}


def query_invoices(f):
    sql = "SELECT * FROM invoices WHERE 1=1"
    p = []
    if f.get("month_from"):
        sql += " AND month >= ?"; p.append(f["month_from"])
    if f.get("month_to"):
        sql += " AND month <= ?"; p.append(f["month_to"])
    if f.get("client"):
        sql += " AND client_tag = ?"; p.append(f["client"])
    if f.get("group"):
        sql += " AND client_tag IN (SELECT client_tag FROM group_members WHERE group_id = ?)"
        p.append(f["group"])
    if f.get("status") == "paid":
        sql += " AND paid = 1"
    elif f.get("status") == "unpaid":
        sql += " AND paid = 0"
    sql += " ORDER BY month DESC, client_name"
    with db.connect() as con:
        return con.execute(sql, p).fetchall()


def totals(rows):
    t = sum(r["total_cents"] for r in rows)
    paid = sum(r["total_cents"] for r in rows if r["paid"])
    return {"count": len(rows), "total": t, "paid": paid, "unpaid": t - paid,
            "unpaid_count": sum(1 for r in rows if not r["paid"])}


def lookups():
    with db.connect() as con:
        months = [r[0] for r in con.execute("SELECT DISTINCT month FROM invoices ORDER BY month DESC")]
        clients = con.execute(
            "SELECT client_tag, MAX(client_name) AS client_name FROM invoices "
            "GROUP BY client_tag ORDER BY client_name").fetchall()
        groups = con.execute("SELECT * FROM groups ORDER BY name").fetchall()
    return months, clients, groups


# ---------- pages ----------
@app.route("/")
@login_required
def invoices():
    f = filters_from_request()
    rows = query_invoices(f)
    months, clients, groups = lookups()
    return render_template("invoices.html", rows=rows, t=totals(rows), f=f,
                           months=months, clients=clients, groups=groups)


@app.route("/invoices/pay", methods=["POST"])
@login_required
def set_paid():
    nos = request.form.getlist("invoice_no")
    paid = request.form.get("paid") == "1"
    paid_date = request.form.get("paid_date") or date.today().isoformat()
    note = request.form.get("note")
    with db.connect() as con:
        for no in nos:
            if paid:
                if note is not None:
                    con.execute("UPDATE invoices SET paid=1, paid_date=?, note=?, updated_at=? "
                                "WHERE invoice_no=?", (paid_date, note.strip() or None, db.now(), no))
                else:
                    con.execute("UPDATE invoices SET paid=1, paid_date=?, updated_at=? "
                                "WHERE invoice_no=?", (paid_date, db.now(), no))
            else:
                con.execute("UPDATE invoices SET paid=0, paid_date=NULL, updated_at=? "
                            "WHERE invoice_no=?", (db.now(), no))
    flash(f"{len(nos)} invoice(s) marked {'paid' if paid else 'unpaid'}.", "ok")
    return redirect(request.form.get("back") or url_for("invoices"))


@app.route("/invoices/<invoice_no>/note", methods=["POST"])
@login_required
def set_note(invoice_no):
    with db.connect() as con:
        con.execute("UPDATE invoices SET note=?, updated_at=? WHERE invoice_no=?",
                    (request.form.get("note", "").strip() or None, db.now(), invoice_no))
    return redirect(request.form.get("back") or url_for("invoices"))


@app.route("/invoices/<invoice_no>.pdf")
@login_required
def invoice_pdf(invoice_no):
    with db.connect() as con:
        row = con.execute("SELECT file FROM invoices WHERE invoice_no=?", (invoice_no,)).fetchone()
    if not row:
        abort(404)
    path = (INVOICES_DIR / row["file"]).resolve()
    if INVOICES_DIR.resolve() not in path.parents or not path.exists():
        abort(404)
    return send_file(path, mimetype="application/pdf",
                     as_attachment=request.args.get("download") == "1",
                     download_name=f"{invoice_no}.pdf")


@app.route("/export.csv")
@login_required
def export_csv():
    rows = query_invoices(filters_from_request())
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["month", "invoice_no", "client", "amount", "paid", "paid_date", "note"])
    for r in rows:
        w.writerow([r["month"], r["invoice_no"], r["client_name"], f"{r['total_cents']/100:.2f}",
                    "yes" if r["paid"] else "no", r["paid_date"] or "", r["note"] or ""])
    return Response(buf.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": "attachment; filename=invoices.csv"})


@app.route("/clients")
@login_required
def clients():
    with db.connect() as con:
        rows = con.execute("""
            SELECT i.client_tag, MAX(i.client_name) AS client_name, COUNT(*) AS n,
                   SUM(i.total_cents) AS total,
                   SUM(CASE WHEN i.paid THEN i.total_cents ELSE 0 END) AS paid,
                   SUM(CASE WHEN i.paid THEN 0 ELSE 1 END) AS unpaid_count,
                   MAX(i.month) AS last_month,
                   (SELECT GROUP_CONCAT(g.name, ', ') FROM group_members m
                      JOIN groups g ON g.id = m.group_id WHERE m.client_tag = i.client_tag) AS groups
            FROM invoices i GROUP BY i.client_tag ORDER BY client_name""").fetchall()
    grand = {"total": sum(r["total"] for r in rows), "paid": sum(r["paid"] for r in rows)}
    return render_template("clients.html", rows=rows, grand=grand)


# ---------- charts ----------
PAID_C, UNPAID_C = "#257de0", "#f47230"          # categorical slots 1-2 (validated pair)
BILLED_C = "#00b894"                             # slot 3
# AWS bill chart stacks slots 3-8 in palette order (validated as an adjacent set)
PROJECT_SERIES = [  # (key in untagged_by_project.csv, legend name, colour)
    ("(no project tag)", "No project tag", "#f2a600"),   # slot 4
    ("pschola", "pschola", "#ee7fac"),                   # slot 5
    ("flowx", "flowx", "#008a17"),                       # slot 6
    ("serviceamx", "serviceamx", "#6a4ce2"),             # slot 7
    ("_other", "Other projects", "#ec4647"),             # slot 8
]


def short_month(ym):
    y, m = map(int, ym.split("-"))
    return date(y, m, 1).strftime("%b %y")


def untagged_by_month():
    """{month: {project_key: amount}} of not-invoiced cost. Uses the per-project
    report when present, else the month's total as "(no project tag)"."""
    known = {k for k, _, _ in PROJECT_SERIES}
    out = {}
    for d in sorted(p for p in (INVOICES_DIR / "_reports").iterdir() if p.is_dir()):
        byp, tot = d / "untagged_by_project.csv", d / "untagged_costs.csv"
        parts = {}
        if byp.exists():
            with open(byp, newline="") as fh:
                for row in list(csv.reader(fh))[1:]:
                    if row and row[0] != "TOTAL UNTAGGED":
                        key = row[0] if row[0] in known else "_other"
                        parts[key] = parts.get(key, 0) + float(row[1])
        elif tot.exists():
            with open(tot, newline="") as fh:
                for row in csv.reader(fh):
                    if row and row[0] == "TOTAL UNTAGGED":
                        parts["(no project tag)"] = float(row[1])
        if parts:
            out[d.name] = parts
    return out


@app.route("/charts")
@login_required
def charts():
    f = {k: request.args.get(k, "") for k in ("client", "group")}
    rows = query_invoices(f)
    t = totals(rows)
    _, clients, groups = lookups()

    months = sorted({r["month"] for r in rows})
    paid_m = [sum(r["total_cents"] for r in rows if r["month"] == m and r["paid"]) / 100 for m in months]
    unpaid_m = [sum(r["total_cents"] for r in rows if r["month"] == m and not r["paid"]) / 100 for m in months]
    month_chart = ch.stacked_columns([short_month(m) for m in months],
                                     [("Paid", PAID_C, paid_m), ("Unpaid", UNPAID_C, unpaid_m)],
                                     "Invoiced per month, paid and unpaid", currency())
    month_table = list(zip([month_name(m) for m in months], paid_m, unpaid_m))

    comp = {}
    for r in rows:
        c = comp.setdefault(r["client_tag"], {"name": r["client_name"], "paid": 0, "unpaid": 0})
        c["paid" if r["paid"] else "unpaid"] += r["total_cents"] / 100
    comp = sorted(comp.values(), key=lambda c: -(c["paid"] + c["unpaid"]))
    company_chart = ch.stacked_bars([c["name"] for c in comp],
                                    [("Paid", PAID_C, [c["paid"] for c in comp]),
                                     ("Unpaid", UNPAID_C, [c["unpaid"] for c in comp])],
                                    "Invoiced per company, paid and unpaid", currency())

    aws_chart = aws_table = None
    aws_series, aws_cols = [], []
    if not f["client"] and not f["group"]:
        untagged = untagged_by_month()
        all_rows = query_invoices({})
        ms = sorted(untagged)
        billed = [sum(r["total_cents"] for r in all_rows
                      if r["month"] == m and r["invoice_no"].startswith("AWS-")) / 100 for m in ms]
        series = [("Client invoices", BILLED_C, billed)]
        project_cols = []
        for key, name, colour in PROJECT_SERIES:
            vals = [untagged[m].get(key, 0.0) for m in ms]
            if any(v >= 0.005 for v in vals):
                series.append((name, colour, vals))
                project_cols.append((name, colour, vals))
        aws_chart = ch.stacked_columns([short_month(m) for m in ms], series,
                                       "AWS bill per month: client invoices and ServiceAMX cost by project",
                                       currency())
        aws_table = []
        for i, m in enumerate(ms):
            parts = [v[i] for _, _, v in project_cols]
            tot = billed[i] + sum(parts)
            aws_table.append((month_name(m), billed[i], parts, tot, (billed[i] / tot * 100) if tot else 0))
        aws_series = [(n, c) for n, c, _ in series]
        aws_cols = [n for n, _, _ in project_cols]

    return render_template("charts.html", f=f, t=t, clients=clients, groups=groups,
                           month_chart=month_chart, month_table=month_table,
                           company_chart=company_chart, comp=comp,
                           aws_chart=aws_chart, aws_table=aws_table,
                           aws_series=aws_series, aws_cols=aws_cols,
                           colors={"paid": PAID_C, "unpaid": UNPAID_C})


# ---------- groups ----------
def group_rows():
    with db.connect() as con:
        groups = con.execute("SELECT * FROM groups ORDER BY name").fetchall()
        out = []
        for g in groups:
            members = con.execute(
                "SELECT m.client_tag, (SELECT MAX(client_name) FROM invoices i "
                " WHERE i.client_tag = m.client_tag) AS client_name "
                "FROM group_members m WHERE m.group_id=? ORDER BY 2", (g["id"],)).fetchall()
            out.append({"g": g, "members": members,
                        "t": totals(query_invoices({"group": str(g["id"])}))})
    return out


@app.route("/groups")
@login_required
def groups():
    months, clients, _ = lookups()
    return render_template("groups.html", groups=group_rows(), clients=clients)


@app.route("/groups/save", methods=["POST"])
@login_required
def save_group():
    gid = request.form.get("id")
    name = request.form.get("name", "").strip()
    members = request.form.getlist("members")
    if not name:
        flash("Give the group a name.", "error")
        return redirect(url_for("groups"))
    with db.connect() as con:
        try:
            if gid:
                con.execute("UPDATE groups SET name=? WHERE id=?", (name, gid))
            else:
                gid = con.execute("INSERT INTO groups (name) VALUES (?)", (name,)).lastrowid
        except db.sqlite3.IntegrityError:
            flash(f"A group called “{name}” already exists.", "error")
            return redirect(url_for("groups"))
        con.execute("DELETE FROM group_members WHERE group_id=?", (gid,))
        con.executemany("INSERT INTO group_members (group_id, client_tag) VALUES (?,?)",
                        [(gid, c) for c in members])
    flash(f"Group “{name}” saved with {len(members)} companies.", "ok")
    return redirect(url_for("groups"))


@app.route("/groups/<int:gid>/delete", methods=["POST"])
@login_required
def delete_group(gid):
    with db.connect() as con:
        con.execute("DELETE FROM groups WHERE id=?", (gid,))
    flash("Group deleted. Its invoices are not affected.", "ok")
    return redirect(url_for("groups"))


@app.route("/groups/<int:gid>/statement.pdf")
@login_required
def group_statement(gid):
    with db.connect() as con:
        g = con.execute("SELECT * FROM groups WHERE id=?", (gid,)).fetchone()
    if not g:
        abort(404)
    f = filters_from_request()
    f["group"] = str(gid)
    rows = query_invoices(f)
    pdf = build_statement(gen.load_config(), g["name"], rows, f)
    name = "".join(c if c.isalnum() else "-" for c in g["name"]).strip("-")
    return send_file(io.BytesIO(pdf), mimetype="application/pdf",
                     download_name=f"Statement-{name}.pdf",
                     as_attachment=request.args.get("download") == "1")


@app.route("/invoices/statement.pdf", methods=["POST"])
@login_required
def selected_statement():
    """Statement PDF for the invoices ticked on the Invoices page."""
    nos = request.form.getlist("invoice_no")
    if not nos:
        abort(400, "Tick at least one invoice first.")
    with db.connect() as con:
        rows = con.execute(f"SELECT * FROM invoices WHERE invoice_no IN ({','.join('?' * len(nos))})",
                           nos).fetchall()
    if not rows:
        abort(404)
    tags = {r["client_tag"] for r in rows}
    account = None
    if len(tags) == 1:
        account = rows[0]["client_name"]
    else:  # a group holding exactly these companies names the account
        with db.connect() as con:
            for g in con.execute("SELECT * FROM groups ORDER BY name"):
                members = {m[0] for m in con.execute(
                    "SELECT client_tag FROM group_members WHERE group_id=?", (g["id"],))}
                if members and tags <= members:
                    account = g["name"]
                    break
    if not account:
        names = sorted({r["client_name"] for r in rows})
        account = ", ".join(names) if len(names) <= 3 else "Selected invoices"
    pdf = build_statement(gen.load_config(), account, rows, {})
    name = "".join(c if c.isalnum() else "-" for c in account).strip("-")[:60]
    return send_file(io.BytesIO(pdf), mimetype="application/pdf",
                     download_name=f"Statement-{name}.pdf")


# ---------- generation ----------
def run_generation(month, trigger):
    if not gen_lock.acquire(blocking=False):
        return False, "Another run is already in progress."
    try:
        res = gen.generate(month)
        db.sync_from_reports(INVOICES_DIR)
        msg = (f"{len(res['invoices'])} invoices, "
               f"{sum(i['total'] for i in res['invoices']):.2f} invoiced, "
               f"{res['untagged_total']:.2f} untagged"
               + (" (AWS marks figures as estimated)" if res["estimated"] else ""))
        status, ok = "ok", True
    except Exception as e:  # report AWS/credential errors in the UI
        msg, status, ok = f"{type(e).__name__}: {e}", "error", False
    finally:
        gen_lock.release()
    with db.connect() as con:
        con.execute("INSERT INTO runs (started_at, month, trigger, status, message) VALUES (?,?,?,?,?)",
                    (db.now(), month or gen.month_bounds(None)[0].strftime("%Y-%m"), trigger, status, msg))
    return ok, msg


@app.route("/generate", methods=["GET", "POST"])
@login_required
def generate():
    if request.method == "POST":
        month = request.form.get("month") or None
        ok, msg = run_generation(month, "manual")
        flash(("Done: " if ok else "Failed: ") + msg, "ok" if ok else "error")
        return redirect(url_for("generate"))
    with db.connect() as con:
        runs = con.execute("SELECT * FROM runs ORDER BY id DESC LIMIT 30").fetchall()
    last_month = gen.month_bounds(None)[0].strftime("%Y-%m")
    return render_template("generate.html", runs=runs, last_month=last_month,
                           schedule=SCHEDULE_TEXT, aws_ready=bool(os.environ.get("AWS_ACCESS_KEY_ID")
                                                                  or os.environ.get("AWS_PROFILE")))


@app.route("/sync", methods=["POST"])
@login_required
def sync():
    n = db.sync_from_reports(INVOICES_DIR)
    flash(f"Re-read {n} invoices from the invoices folder.", "ok")
    return redirect(url_for("generate"))


@app.route("/logo.svg")
def logo():
    return send_file(gen.ROOT / gen.load_config()["seller"].get("logo", "assets/serviceamx-logo.svg"),
                     mimetype="image/svg+xml", max_age=86400)


@app.route("/healthz")
def healthz():
    return "ok"


# ---------- schedule ----------
SCHEDULE_TEXT = "off"
if os.environ.get("SCHEDULE_ENABLED", "true").lower() == "true":
    from apscheduler.schedulers.background import BackgroundScheduler

    day = int(os.environ.get("SCHEDULE_DAY", 5))
    hour = int(os.environ.get("SCHEDULE_HOUR", 9))
    sched = BackgroundScheduler(timezone=os.environ.get("TZ", "UTC"))
    sched.add_job(lambda: run_generation(None, "schedule"), "cron", day=day, hour=hour,
                  minute=0, misfire_grace_time=6 * 3600, coalesce=True)
    sched.start()
    SCHEDULE_TEXT = f"day {day} of each month at {hour:02d}:00 ({os.environ.get('TZ', 'UTC')})"
