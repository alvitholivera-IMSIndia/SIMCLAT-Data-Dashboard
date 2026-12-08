import base64
import csv
import importlib.util
import io
import os
import re
import secrets
from datetime import date, datetime, timedelta, timezone
from functools import wraps

from flask import (Flask, Response, abort, flash, redirect, render_template,
                   request, send_file, session, url_for)
from sqlalchemy import desc, func, inspect, text
from werkzeug.security import check_password_hash, generate_password_hash

import ingest

try:
    from logo_data import LOGO_B64          # optional: the site still works if this file is missing
except Exception:
    LOGO_B64 = ""
from models import LoginAttempt, Meta, Result, SECTIONS, User, db

PAGE_SIZE = 100
FAIL_LIMIT, FAIL_WINDOW = 10, timedelta(minutes=15)
GOOD_PCT = 80            # section bar turns green at or above this percentage


def test_key(name):
    """Orders tests by year, then number: SimCLAT 01 (2028) is newer than SimCLAT 41 (2027), and 41 is newer than 9."""
    y = re.search(r"\((\d{4})\)", name or "")
    n = re.search(r"\d+", re.sub(r"\(\d{4}\)", "", name or ""))
    return (int(y.group(1)) if y else 0, int(n.group()) if n else -1, name or "")


def _now():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def create_app():
    app = Flask(__name__, template_folder=os.path.dirname(os.path.abspath(__file__)))
    app.config["SECRET_KEY"] = os.environ.get("SECRET_KEY", "dev-only-change-me")
    uri = os.environ.get("DATABASE_URL") or os.environ.get("POSTGRES_URL")
    if uri:
        driver = "psycopg2" if importlib.util.find_spec("psycopg2") else "psycopg"
        uri = re.sub(r"^postgres(ql)?(\+\w+)?://", f"postgresql+{driver}://", uri)
        uri = uri.replace("&channel_binding=require", "").replace("channel_binding=require&", "")
    else:
        path = "/tmp/results.db" if os.environ.get("VERCEL") else os.path.join(os.path.dirname(__file__), "results.db")
        uri = "sqlite:///" + path
    app.config.update(SQLALCHEMY_DATABASE_URI=uri, SQLALCHEMY_ENGINE_OPTIONS={"pool_pre_ping": True},
                      MAX_CONTENT_LENGTH=4 * 1024 * 1024, SESSION_COOKIE_HTTPONLY=True,
                      SESSION_COOKIE_SAMESITE="Lax", SESSION_COOKIE_SECURE=bool(os.environ.get("VERCEL")))
    db.init_app(app)
    state = {"ready": False}

    def ensure_admin():
        email = (os.environ.get("ADMIN_EMAIL") or "").strip().lower()
        pw = os.environ.get("ADMIN_PASSWORD") or ""
        if email and pw and not User.query.filter_by(email=email).first():
            db.session.add(User(email=email, name="Admin", is_admin=True, centers="*",
                                password_hash=generate_password_hash(pw)))
            db.session.commit()

    @app.before_request
    def _init():
        if not state["ready"]:
            db.create_all()
            try:                                  # existing databases: add the email column once
                if "email" not in {c["name"] for c in inspect(db.engine).get_columns("results")}:
                    db.session.execute(text("ALTER TABLE results ADD COLUMN email VARCHAR(255) DEFAULT ''"))
                    db.session.commit()
            except Exception as e:
                db.session.rollback()
                app.logger.warning("Email column migration skipped: %s", e)
            try:
                ensure_admin()
            except Exception as e:
                db.session.rollback()
                app.logger.warning("Admin setup skipped: %s", e)
            state["ready"] = True

    @app.after_request
    def _headers(resp):
        if request.endpoint != "logo":
            resp.headers["Cache-Control"] = "no-store"      # results are personal data
        resp.headers["X-Robots-Tag"] = "noindex, nofollow"
        resp.headers["X-Frame-Options"] = "DENY"
        resp.headers["Referrer-Policy"] = "same-origin"
        return resp

    # ---------- helpers ----------
    def csrf():
        if "csrf" not in session:
            session["csrf"] = secrets.token_hex(16)
        return session["csrf"]

    app.jinja_env.globals["csrf"] = csrf

    @app.template_filter("initials")
    def initials(name):
        parts = [p for p in re.split(r"\s+", name or "") if p]
        return "".join(p[0] for p in parts[:2]).upper() or "?"

    @app.template_filter("n")
    def fmt_num(x):
        if x is None:
            return "–"
        x = float(x)
        return str(int(x)) if x.is_integer() else f"{x:.2f}".rstrip("0").rstrip(".")

    @app.before_request
    def _csrf_check():
        if request.method == "POST" and request.form.get("csrf") != session.get("csrf"):
            abort(400, "Bad CSRF token, reload the page")

    def client_key(prefix):
        ip = (request.headers.get("X-Forwarded-For", "").split(",")[0].strip() or request.remote_addr or "?")
        return f"{prefix}:{ip}"

    def too_many(key):
        return LoginAttempt.query.filter(LoginAttempt.key == key,
                                         LoginAttempt.at > _now() - FAIL_WINDOW).count() >= FAIL_LIMIT

    def record_fail(key):
        LoginAttempt.query.filter(LoginAttempt.at < _now() - timedelta(days=1)).delete()
        db.session.add(LoginAttempt(key=key, at=_now()))
        db.session.commit()

    def setting(key, default):
        m = db.session.get(Meta, key)
        return m.value if m else default

    def student_login_on():
        return setting("student_login", "on") == "on"

    def current_user():
        uid = session.get("uid")
        u = db.session.get(User, uid) if uid else None
        return u if u and u.active else None

    def staff_required(admin=False):
        def deco(f):
            @wraps(f)
            def wrapper(*a, **kw):
                u = current_user()
                if not u:
                    return redirect(url_for("staff_login"))
                if admin and not u.is_admin:
                    abort(403)
                return f(u, *a, **kw)
            return wrapper
        return deco

    def scoped(u):
        q = Result.query
        if u.sees_all:
            return q
        return q.filter(func.lower(Result.center).in_([c.lower() for c in u.center_list] or ["\0"]))

    def view(r):
        secs = []
        for key, label, short in SECTIONS:
            got, tot = getattr(r, key), getattr(r, key + "_total")
            pct = max(0, min(100, got / tot * 100)) if got is not None and tot else 0   # bar width only
            secs.append(dict(label=label, short=short, got=got, tot=tot, pct=pct, good=pct >= GOOD_PCT))
        ring = max(0, min(100, r.overall / r.total_score * 100)) if r.overall is not None and r.total_score else 0
        return dict(test=r.test_name, air=r.air_rank, crank=r.center_rank, center=r.center,
                    overall=r.overall, total=r.total_score, secs=secs, ring=ring)

    def result_page(rows, staff):
        rows = sorted(rows, key=lambda r: (test_key(r.test_name), r.id), reverse=True)   # newest test first
        names = [r.test_name for r in reversed(rows)]                   # dropdown: oldest first
        sel = request.args.get("test")
        r = next((x for x in rows if x.test_name == sel), rows[0])
        scores = [x.overall for x in rows if x.overall is not None]
        totals = {x.total_score for x in rows if x.total_score is not None}
        stats = dict(
            n_tests=len(rows),
            avg=sum(scores) / len(scores) if scores else None,
            avg_total=next(iter(totals)) if len(totals) == 1 else None,    # shown only if every test has the same maximum
            in_test=Result.query.filter(Result.test_name == r.test_name).count(),
            in_centre=Result.query.filter(Result.test_name == r.test_name, Result.center == r.center).count())
        badges = []                                   # shown only when earned
        if r.center and r.center_rank == 1:
            badges.append(("ok", "Centre topper"))
        if r.air_rank is not None and r.air_rank <= 10:
            badges.append(("brand", "AIR top 10"))
        elif r.air_rank is not None and r.air_rank <= 20:
            badges.append(("brand", "AIR top 20"))
        hist = sorted([x for x in rows if x.overall is not None and x.total_score],
                      key=lambda x: (test_key(x.test_name), x.id))[-8:]
        trend = None
        if len(hist) >= 2:
            pcts = [x.overall / x.total_score * 100 for x in hist]
            lo, hi = min(pcts), max(pcts)
            pts = []
            for i, (x, p) in enumerate(zip(hist, pcts)):
                m = re.search(r"\d+", x.test_name or "")
                pts.append(dict(x=round(24 + i * 592 / (len(hist) - 1), 1),
                                y=round(34 if hi == lo else 56 - (p - lo) / (hi - lo) * 44, 1),
                                label=m.group() if m else (x.test_name or "")[:6], marks=x.overall,
                                cur=x.test_name == r.test_name))
            trend = dict(line=" ".join(f"{p['x']},{p['y']}" for p in pts), dots=pts)
        return render_template("result.html", staff=staff, person=r, tests=names, sel=view(r), stats=stats,
                               badges=badges, trend=trend, u=current_user() if staff else None)

    @app.route("/logo.jpg")
    def logo():
        if not LOGO_B64:
            abort(404)
        resp = Response(base64.b64decode(LOGO_B64), mimetype="image/jpeg")
        resp.headers["Cache-Control"] = "public, max-age=86400"
        return resp

    def toppers_data(centre_scope="all"):
        """Top 10 overall (for everyone) and top 5 per Service Center for the latest test.
        centre_scope: "all" = every centre, or a list of centre names = only those centres (empty list = none)."""
        names = [t for (t,) in db.session.query(Result.test_name).distinct() if t]
        if not names:
            return None
        test = max(names, key=test_key)
        top10 = (Result.query.filter(Result.test_name == test, Result.air_rank.isnot(None))
                 .order_by(Result.air_rank, Result.id).limit(10).all())
        q = Result.query.filter(Result.test_name == test, Result.center_rank.isnot(None),
                                Result.center_rank <= 5, Result.center != "")
        if centre_scope != "all":
            q = q.filter(func.lower(Result.center).in_([c.lower() for c in centre_scope] or ["\0"]))
        rows = q.order_by(Result.center, Result.center_rank, Result.id).all()
        centres = {}
        for r in rows:
            if len(centres.setdefault(r.center, [])) < 5:
                centres[r.center].append(r)
        return dict(test=test, top10=top10, centres=centres,
                    appeared=Result.query.filter(Result.test_name == test).count())

    def toppers_public():
        return setting("public_toppers", "off") == "on"

    def can_see_toppers():
        return bool(current_user() or (session.get("pin") and student_login_on()) or toppers_public())

    # ---------- home / student ----------
    @app.route("/")
    def home():
        if current_user():
            return redirect(url_for("centre"))
        if session.get("pin") and student_login_on():
            return redirect(url_for("me"))
        return render_template("home.html", student_on=student_login_on(),
                               show_toppers=toppers_public())

    @app.route("/toppers")
    def toppers():
        if not can_see_toppers():
            return redirect(url_for("home"))
        u = current_user()
        if u:
            scope = "all" if u.sees_all else u.center_list              # staff: own centres (admin: all)
        elif session.get("pin"):
            rows = Result.query.filter(func.upper(Result.imspin) == session["pin"]).all()
            latest = max(rows, key=lambda r: (test_key(r.test_name), r.id)) if rows else None
            scope = [latest.center] if latest and latest.center else []   # student: own centre only
        else:
            scope = []                                                    # public view: Top 10 only
        return render_template("toppers.html", u=u, tp=toppers_data(scope), own=(scope != "all"),
                               mine={session["pin"]} if session.get("pin") else set())

    @app.route("/student-login", methods=["POST"])
    def student_login():
        if not student_login_on():
            flash("Student login is switched off right now.", "err")
            return redirect(url_for("home"))
        key = client_key("stu")
        if too_many(key):
            flash("Too many tries. Please wait 15 minutes and try again.", "err")
            return redirect(url_for("home"))
        pin = re.sub(r"\s+", "", request.form.get("pin", "")).upper()
        email = request.form.get("email", "").strip().lower()
        ok = False
        if pin and email:
            rows = Result.query.filter(func.upper(Result.imspin) == pin).all()
            ok = any(r.email and r.email.strip().lower() == email for r in rows)
        if ok:
            session.clear()
            session["pin"] = pin
            return redirect(url_for("me"))
        record_fail(key)
        flash("We couldn't match that IMS PIN and email. Check both and try again.", "err")
        return redirect(url_for("home"))

    @app.route("/me")
    def me():
        pin = session.get("pin")
        if not pin or not student_login_on():
            session.pop("pin", None)
            return redirect(url_for("home"))
        rows = Result.query.filter(func.upper(Result.imspin) == pin).all()
        if not rows:
            session.pop("pin", None)
            return redirect(url_for("home"))
        return result_page(rows, staff=False)

    @app.route("/logout", methods=["POST"])
    def logout():
        session.clear()
        return redirect(url_for("home"))

    # ---------- staff ----------
    @app.route("/login", methods=["GET", "POST"])
    def staff_login():
        if request.method == "POST":
            key = client_key("staff")
            if too_many(key):
                flash("Too many tries. Please wait 15 minutes and try again.", "err")
                return redirect(url_for("staff_login"))
            u = User.query.filter_by(email=request.form.get("email", "").strip().lower()).first()
            if u and u.active and check_password_hash(u.password_hash, request.form.get("password", "")):
                session.clear()
                session["uid"] = u.id
                return redirect(url_for("centre"))
            record_fail(key)
            flash("Wrong email or password", "err")
        return render_template("staff_login.html")

    def centre_ctx(u, paged=True):
        base = scoped(u)
        tests = sorted({t for (t,) in base.with_entities(Result.test_name).distinct() if t},
                       key=test_key, reverse=True)
        test = request.args.get("test") if request.args.get("test") in tests else (tests[0] if tests else "")   # default: newest
        tests = list(reversed(tests))                                                                  # dropdown: oldest first
        q = base.filter(Result.test_name == test)
        variants = sorted({v for (v,) in q.with_entities(Result.variant).distinct() if v})
        centers = sorted({c for (c,) in q.with_entities(Result.center).distinct() if c})
        variant = request.args.get("variant") if request.args.get("variant") in variants else ""
        center = request.args.get("center") if request.args.get("center") in centers else ""
        if variant:
            q = q.filter(Result.variant == variant)
        if center:
            q = q.filter(Result.center == center)
        s = request.args.get("q", "").strip()
        if s:
            like = f"%{s.lower()}%"
            q = q.filter(func.lower(Result.name).like(like) | func.lower(Result.imspin).like(like))
        q = q.order_by(Result.center, Result.center_rank, Result.air_rank, Result.id)
        total = q.count()
        page = max(1, request.args.get("page", 1, type=int))
        rows = q.offset((page - 1) * PAGE_SIZE).limit(PAGE_SIZE).all() if paged else q.all()
        return dict(tests=tests, test=test, variants=variants, variant=variant, centers=centers,
                    center=center, s=s, rows=rows, total=total, page=page,
                    pages=max(1, -(-total // PAGE_SIZE)), show_center=len(centers) > 1)

    @app.route("/centre")
    @staff_required()
    def centre(u):
        return render_template("centre.html", u=u, updated=setting("last_updated", None), **centre_ctx(u))

    def _safe(x):
        x = "" if x is None else str(x)
        return "'" + x if x[:1] in ("=", "+", "-", "@") else x

    @app.route("/centre.csv")
    @staff_required()
    def centre_csv(u):
        ctx = centre_ctx(u, paged=False)
        buf = io.StringIO()
        w = csv.writer(buf)
        head = ["Test", "Service Center Name", "Centre rank", "AIR", "Name", "IMS PIN", "Variant", "Overall marks"]
        w.writerow(head + [s[2] for s in SECTIONS])
        for r in ctx["rows"]:
            w.writerow([_safe(r.test_name), _safe(r.center), r.center_rank, r.air_rank, _safe(r.name), r.imspin,
                        _safe(r.variant), r.overall] + [getattr(r, s[0]) for s in SECTIONS])
        return Response("\ufeff" + buf.getvalue(), mimetype="text/csv; charset=utf-8",
                        headers={"Content-Disposition": f"attachment; filename=simclat-{date.today():%Y-%m-%d}.csv"})

    @app.route("/centre/student/<pin>")
    @staff_required()
    def centre_student(u, pin):
        rows = scoped(u).filter(func.upper(Result.imspin) == pin.upper()).all()
        if not rows:
            abort(404)
        return result_page(rows, staff=True)

    # ---------- admin ----------
    @app.route("/admin/users")
    @staff_required(admin=True)
    def admin_users(u):
        centers = sorted({c for (c,) in db.session.query(Result.center).distinct() if c})
        return render_template("admin_users.html", u=u, users=User.query.order_by(User.email).all(), centers=centers)

    @app.route("/admin/users/save", methods=["POST"])
    @staff_required(admin=True)
    def admin_user_save(u):
        uid = request.form.get("id")
        email = request.form.get("email", "").strip().lower()
        pw = request.form.get("password", "")
        t = db.session.get(User, int(uid)) if uid else None
        if not t:
            if not email or len(pw) < 6:
                flash("Email and a password of at least 6 characters are required", "err")
                return redirect(url_for("admin_users"))
            if User.query.filter_by(email=email).first():
                flash("That email already exists", "err")
                return redirect(url_for("admin_users"))
            t = User(email=email)
            db.session.add(t)
        t.name = request.form.get("name", "").strip()
        t.centers = request.form.get("centers", "").strip()
        t.is_admin = bool(request.form.get("is_admin"))
        t.active = bool(request.form.get("active")) if uid else True
        if t.id == u.id:
            t.is_admin, t.active = True, True
        if pw:
            if len(pw) < 6:
                flash("Password must be at least 6 characters", "err")
                return redirect(url_for("admin_users"))
            t.password_hash = generate_password_hash(pw)
        db.session.commit()
        flash(f"Saved {t.email}", "ok")
        return redirect(url_for("admin_users"))

    @app.route("/admin/users/<int:uid>/delete", methods=["POST"])
    @staff_required(admin=True)
    def admin_user_delete(u, uid):
        t = db.session.get(User, uid)
        if t and t.id != u.id:
            db.session.delete(t)
            db.session.commit()
            flash(f"Deleted {t.email}", "ok")
        return redirect(url_for("admin_users"))

    @app.route("/admin/data")
    @staff_required(admin=True)
    def admin_data(u):
        summary = (db.session.query(Result.test_name, func.count(Result.id), func.count(func.distinct(Result.center)))
                   .group_by(Result.test_name).order_by(func.max(Result.id).desc()).all())
        with_email = db.session.query(func.count(func.distinct(Result.imspin))).filter(
            Result.email.isnot(None), Result.email != "").scalar() or 0
        return render_template("admin_data.html", u=u, summary=summary, with_email=with_email,
            students=db.session.query(func.count(func.distinct(Result.imspin))).scalar() or 0,
            updated=setting("last_updated", "never"), source=setting("last_source", "–"),
            gsheet=ingest.gsheet_configured(), sheet=ingest.RESULTS_SHEET, student_on=student_login_on(),
            toppers_on=toppers_public())

    def _run(loader, label):
        try:
            n, skipped = ingest.store(loader(), label)
            flash(f"Loaded {n} results from {label}." + (f" Skipped {skipped} rows without IMS PIN or test id." if skipped else ""), "ok")
        except Exception as e:
            db.session.rollback()
            flash(f"Import failed: {e}", "err")

    @app.route("/admin/data/upload", methods=["POST"])
    @staff_required(admin=True)
    def admin_upload(u):
        fl = request.files.get("file")
        if not fl or not fl.filename.lower().endswith((".xlsx", ".xlsm")):
            flash("Choose the .xlsx file", "err")
        else:
            _run(lambda: ingest.rows_from_xlsx(fl.stream), f"upload: {fl.filename}")
        return redirect(url_for("admin_data"))

    @app.route("/admin/data/sync", methods=["POST"])
    @staff_required(admin=True)
    def admin_sync(u):
        _run(ingest.rows_from_gsheet, "Google Sheet")
        return redirect(url_for("admin_data"))

    @app.route("/admin/data/student-login", methods=["POST"])
    @staff_required(admin=True)
    def admin_student_login(u):
        new = "off" if student_login_on() else "on"
        m = db.session.get(Meta, "student_login") or Meta(key="student_login")
        m.value = new
        db.session.add(m)
        db.session.commit()
        flash(f"Student login is now {new}", "ok")
        return redirect(url_for("admin_data"))

    @app.route("/admin/data/public-toppers", methods=["POST"])
    @staff_required(admin=True)
    def admin_public_toppers(u):
        new = "off" if toppers_public() else "on"
        m = db.session.get(Meta, "public_toppers") or Meta(key="public_toppers")
        m.value = new
        db.session.add(m)
        db.session.commit()
        flash(f"Toppers on the home page (before login) are now {new}", "ok")
        return redirect(url_for("admin_data"))

    @app.route("/api/cron-sync")
    def cron_sync():
        secret = os.environ.get("CRON_SECRET")
        if not secret or request.headers.get("Authorization") != f"Bearer {secret}":
            abort(401)
        n, _ = ingest.store(ingest.rows_from_gsheet(), "Google Sheet (daily)")
        return {"ok": True, "results": n}

    return app


app = create_app()

if __name__ == "__main__":
    app.run(debug=True, port=5000)
