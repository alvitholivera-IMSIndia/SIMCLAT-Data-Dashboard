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
from sqlalchemy import desc, false, func, inspect, text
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
# Section maximum used when the sheet has no "Total" column for a subject, and the short names shown in the student table
DEFAULT_TOTALS = {"eng": 24, "ca": 30, "legal": 30, "logical": 24, "quant": 12}
SHEET_SHORT = {"eng": "EL", "ca": "CA & GK", "legal": "LA", "logical": "LR", "quant": "QA"}


def test_key(name):
    """Orders tests by year, then number: SimCLAT 01 (2028) is newer than SimCLAT 41 (2027), and 41 is newer than 9."""
    y = re.search(r"\((\d{4})\)", name or "")
    n = re.search(r"\d+", re.sub(r"\(\d{4}\)", "", name or ""))
    return (int(y.group(1)) if y else 0, int(n.group()) if n else -1, name or "")


def mean(xs):
    xs = [x for x in xs if x is not None]
    return sum(xs) / len(xs) if xs else None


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
            try:                                  # existing databases: add columns that were introduced later, once
                new_cols = {"email": "VARCHAR(255) DEFAULT ''", "overall_att": "FLOAT", "eng_att": "FLOAT", "ca_att": "FLOAT",
                            "legal_att": "FLOAT", "logical_att": "FLOAT", "quant_att": "FLOAT"}
                have = {c["name"] for c in inspect(db.engine).get_columns("results")}
                for col_name, ddl in new_cols.items():
                    if col_name not in have:
                        db.session.execute(text(f"ALTER TABLE results ADD COLUMN {col_name} {ddl}"))
                db.session.commit()
            except Exception as e:
                db.session.rollback()
                app.logger.warning("Column migration skipped: %s", e)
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
        names = [c.lower() for c in u.center_list]
        return q.filter(func.lower(Result.center).in_(names)) if names else q.filter(false())     # no centres = no rows

    def student_table(rows):
        """Everything the student page and its CSV need: cards, the dropdown, one line per SimCLAT and the average line."""
        mine = {r.test_name: r for r in rows}
        all_tests = sorted({t for (t,) in db.session.query(Result.test_name).distinct() if t}, key=test_key)   # SimCLAT 01, 02, 03 ...
        done = [t for t in all_tests if t in mine]                                                            # the ones this student took
        sel = request.args.get("test", "all")
        if sel == "last5":
            names = done[-5:]
        elif sel in all_tests:
            names = [sel]
        else:
            sel, names = "all", all_tests
        lines = []
        for t in names:
            r = mine.get(t)
            if r is None:
                lines.append(dict(test=t, done=False))
                continue
            secs = []
            for key, _, _ in SECTIONS:
                tot = getattr(r, key + "_total") or DEFAULT_TOTALS[key]
                got = getattr(r, key)
                secs.append(dict(att=getattr(r, key + "_att"), got=got, tot=tot,
                                 good=got is not None and got / tot * 100 >= GOOD_PCT))
            lines.append(dict(test=t, done=True, air=r.air_rank, overall=r.overall, overall_att=r.overall_att,
                              total=r.total_score, secs=secs))
        shown = [x for x in lines if x["done"]]
        avg = None
        if len(shown) > 1:
            avg = dict(overall=mean(x["overall"] for x in shown), overall_att=mean(x["overall_att"] for x in shown),
                       secs=[dict(att=mean(x["secs"][i]["att"] for x in shown), got=mean(x["secs"][i]["got"] for x in shown))
                             for i in range(len(SECTIONS))])
        maxima = {r.total_score for r in rows if r.total_score}
        cards = dict(conducted=len(all_tests), attempted=len(done),
                     avg=mean(mine[t].overall for t in done), last5=mean(mine[t].overall for t in done[-5:]),
                     total=next(iter(maxima)) if len(maxima) == 1 else None)
        return dict(sel=sel, all_tests=all_tests, lines=lines, avg=avg, cards=cards)

    def result_page(rows, staff):
        person = max(rows, key=lambda r: (test_key(r.test_name), r.id))          # latest row carries the current centre / variant
        data = student_table(rows)
        heads = [dict(key=k, short=SHEET_SHORT[k]) for k, _, _ in SECTIONS]
        flat = ["SimCLAT", "AIR", "Overall Questions Attempted", "Overall Score"]
        for h in heads:
            flat += [h["short"] + " Questions Attempted", h["short"] + " Marks"]
        return render_template("result.html", staff=staff, person=person, heads=heads, flat_head="\t".join(flat),
                               good_pct=GOOD_PCT, u=current_user() if staff else None, **data)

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
            names = [c.lower() for c in centre_scope]
            q = q.filter(func.lower(Result.center).in_(names)) if names else q.filter(false())   # none = no rows
        rows = q.order_by(Result.center, Result.center_rank, Result.id).all()
        centres = {}
        for r in rows:
            if len(centres.setdefault(r.center, [])) < 5:
                centres[r.center].append(r)
        return dict(test=test, top10=top10, centres=centres,
                    appeared=Result.query.filter(Result.test_name == test).count())

    # ---------- entry point ----------
    # Staff-only site: the first page is the staff login; everything else needs a login.
    @app.route("/")
    def home():
        return redirect(url_for("centre") if current_user() else url_for("staff_login"))

    @app.route("/toppers")
    @staff_required()
    def toppers(u):
        scope = "all" if u.sees_all else u.center_list          # staff: own centres (admin: all)
        return render_template("toppers.html", u=u, tp=toppers_data(scope), own=(scope != "all"), mine=set())

    @app.route("/logout", methods=["POST"])
    def logout():
        session.clear()
        return redirect(url_for("home"))

    # ---------- staff ----------
    @app.route("/login", methods=["GET", "POST"])
    def staff_login():
        if request.method == "GET" and current_user():
            return redirect(url_for("centre"))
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

    def _n(x):
        return int(x) if isinstance(x, float) and x.is_integer() else x

    @app.route("/centre/student-csv/<pin>")
    @staff_required()
    def centre_student_csv(u, pin):
        rows = scoped(u).filter(func.upper(Result.imspin) == pin.upper()).all()
        if not rows:
            abort(404)
        d = student_table(rows)
        buf = io.StringIO()
        w = csv.writer(buf)
        head = ["SimCLAT", "AIR", "Overall Questions Attempted", "Overall Score"]
        for k, _, _ in SECTIONS:
            head += [f"{SHEET_SHORT[k]} Questions Attempted", f"{SHEET_SHORT[k]} Marks"]
        w.writerow(head)
        for x in d["lines"]:
            if not x["done"]:
                w.writerow([_safe(x["test"]), "Not attempted"])
                continue
            line = [_safe(x["test"]), x["air"], _n(x["overall_att"]), _n(x["overall"])]
            for sc in x["secs"]:
                line += [_n(sc["att"]), _n(sc["got"])]
            w.writerow(line)
        if d["avg"]:
            a = d["avg"]
            line = ["Average (attempted)", "", None if a["overall_att"] is None else round(a["overall_att"], 2),
                    None if a["overall"] is None else round(a["overall"], 2)]
            for sc in a["secs"]:
                line += [None if sc["att"] is None else round(sc["att"], 2), None if sc["got"] is None else round(sc["got"], 2)]
            w.writerow(line)
        person = max(rows, key=lambda r: (test_key(r.test_name), r.id))
        fname = re.sub(r"[^A-Za-z0-9_-]+", "-", person.imspin or "student")
        return Response("\ufeff" + buf.getvalue(), mimetype="text/csv; charset=utf-8",
                        headers={"Content-Disposition": f"attachment; filename=simclat-{fname}-{date.today():%Y-%m-%d}.csv"})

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
            gsheet=ingest.gsheet_configured(), sheet=ingest.RESULTS_SHEET)

    def _run(loader, label):
        try:
            n, skipped = ingest.store(loader(), label)
            flash(f"Loaded {n} results from {label}." + (f" Skipped {skipped} rows without IMS PIN or test id." if skipped else ""), "ok")
            for note in ingest.NOTES:
                flash(note, "err")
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
