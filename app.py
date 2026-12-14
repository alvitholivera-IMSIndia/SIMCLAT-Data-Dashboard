import csv
import importlib.util
import io
import json
import os
import re
import secrets
from functools import wraps

from datetime import date

from flask import (Flask, Response, abort, flash, g, jsonify, redirect, render_template,
                   request, session, url_for)
from sqlalchemy import inspect, text
from werkzeug.security import check_password_hash, generate_password_hash

import enrol
import ingest
import metrics
import products as P
from models import CenterData, Meta, RegionMap, User, db


# Admin login (created / reset automatically every time the app starts)
ADMIN_EMAIL = "alvith.olivera@imsindia.com"
ADMIN_PASSWORD = "Welcome@123"


def create_app():
    app = Flask(__name__)
    app.config["SECRET_KEY"] = os.environ.get("SECRET_KEY", "dev-only-change-me")
    uri = os.environ.get("DATABASE_URL") or os.environ.get("POSTGRES_URL")
    if uri:
        # Neon/Vercel may give postgres://, postgresql:// or postgresql+psycopg://.
        # Force the driver that is actually installed.
        driver = "psycopg2" if importlib.util.find_spec("psycopg2") else "psycopg"
        uri = re.sub(r"^postgres(ql)?(\+\w+)?://", f"postgresql+{driver}://", uri)
        uri = uri.replace("&channel_binding=require", "").replace("channel_binding=require&", "")
    else:  # local / fallback only. Vercel's disk is temporary, so use Postgres in production.
        path = "/tmp/mrm.db" if os.environ.get("VERCEL") else os.path.join(os.path.dirname(__file__), "mrm.db")
        uri = "sqlite:///" + path
    app.config["SQLALCHEMY_DATABASE_URI"] = uri
    app.config["SQLALCHEMY_ENGINE_OPTIONS"] = {"pool_pre_ping": True}
    app.config["MAX_CONTENT_LENGTH"] = 4 * 1024 * 1024   # Vercel function body limit is ~4.5 MB
    app.config["SESSION_COOKIE_HTTPONLY"] = True
    app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
    db.init_app(app)
    state = {"ready": False}

    def ensure_schema():
        """Upgrade an existing database in place. Safe to run on every start."""
        try:
            insp = inspect(db.engine)
            tables = set(insp.get_table_names())
            if "users" in tables and "products" not in {c["name"] for c in insp.get_columns("users")}:
                db.session.execute(text("ALTER TABLE users ADD COLUMN products VARCHAR(100) NOT NULL DEFAULT 'PG'"))
                db.session.commit()
            # one time: carry the existing (pivot) rows into the cohort table as "This year"
            if not db.session.get(Meta, "migrated_cohorts"):
                if db.session.execute(text("SELECT COUNT(*) FROM center_stats")).scalar() == 0:
                    cols = "coco, city, region, center, raw"
                    if "center_rows" in tables:
                        for code in P.PRODUCTS:
                            db.session.execute(text(
                                f"INSERT INTO center_stats (product, cohort, {cols}) "
                                f"SELECT product, :c, {cols} FROM center_rows WHERE product = :p"),
                                {"c": P.cohorts(code)[0], "p": code})
                    elif "center_data" in tables:
                        db.session.execute(text(
                            f"INSERT INTO center_stats (product, cohort, {cols}) "
                            f"SELECT 'PG', :c, {cols} FROM center_data"), {"c": P.cohorts("PG")[0]})
                        for old, new in (("last_updated", "last_updated:PG"), ("last_source", "last_source:PG")):
                            m = db.session.get(Meta, old)
                            if m and not db.session.get(Meta, new):
                                db.session.add(Meta(key=new, value=m.value))
                db.session.add(Meta(key="migrated_cohorts", value="1"))
                db.session.commit()
        except Exception as e:
            db.session.rollback()
            app.logger.warning("Schema upgrade skipped: %s", e)

    @app.before_request
    def _init():
        if not state["ready"]:
            db.create_all()
            ensure_schema()
            try:
                email, pw = ADMIN_EMAIL.strip().lower(), ADMIN_PASSWORD
                adm = User.query.filter_by(email=email).first() or User(email=email, name="Admin")
                adm.is_admin, adm.active, adm.regions = True, True, "*"
                adm.password_hash = generate_password_hash(pw)
                db.session.add(adm)
                db.session.commit()
            except Exception as e:   # e.g. two instances starting at once: don't crash the page
                db.session.rollback()
                app.logger.warning("Admin sync skipped: %s", e)
            state["ready"] = True

    # ---------- helpers ----------
    def csrf():
        if "csrf" not in session:
            session["csrf"] = secrets.token_hex(16)
        return session["csrf"]

    app.jinja_env.globals["csrf"] = csrf

    @app.before_request
    def _csrf_check():
        if request.method == "POST" and request.endpoint != "cron_sync":
            if request.form.get("csrf") != session.get("csrf"):
                abort(400, "Bad CSRF token, reload the page")

    def current_user():
        uid = session.get("uid")
        u = db.session.get(User, uid) if uid else None
        return u if u and u.active else None

    def login_required(admin=False):
        def deco(f):
            @wraps(f)
            def wrapper(*a, **kw):
                u = current_user()
                if not u:
                    return redirect(url_for("login"))
                if admin and not u.is_admin:
                    abort(403)
                return f(u, *a, **kw)
            return wrapper
        return deco

    def allowed_products(u):
        enabled = P.enabled_codes()
        if u.is_admin or "*" in u.product_list:
            return enabled
        mine = set(u.product_list)
        return [c for c in enabled if c in mine]

    def active_product(u):
        """The product being viewed: ?p=UG, else the last one used, else the first allowed."""
        if "product" not in g:
            allowed = allowed_products(u)
            want = (request.args.get("p") or session.get("product") or "").upper()
            g.product = want if want in allowed else (allowed[0] if allowed else None)
            if g.product and session.get("product") != g.product:
                session["product"] = g.product
        return g.product

    def cohort_list(product):
        """The buttons for a product, in order (see products.py)."""
        return P.cohorts(product)

    def active_year(u):
        """This year / Next year / an extra course group -> (url key, cohort code) for the active product."""
        if "year" not in g:
            product = active_product(u)
            cl = cohort_list(product) if product else []
            want = (request.args.get("y") or session.get("year") or "this").strip().replace(" ", "+")
            key = want.lower() if want.lower() in P.YEAR_KEYS else (want.upper() if want.upper() in cl[2:] else "this")
            g.year = (key, P.cohort_for(product, key, cl) if product else "")
            session["year"] = key
        return g.year

    @app.context_processor
    def _inject():
        u = current_user()
        if not u:
            return {}
        product = active_product(u)
        year_key, cohort = active_year(u)
        years = []
        if product:
            cl = cohort_list(product)
            for i, c in enumerate(cl):
                years.append(dict(key=P.year_key_of(cl, c), text=f"{P.year_label(i)} · {P.pretty(c)}"))
        return dict(allowed=allowed_products(u), product=product, PRODUCTS=P.PRODUCTS,
                    year_key=year_key, cohort=cohort, years=years)

    app.jinja_env.globals["pretty"] = P.pretty

    def month_label(product):
        m = db.session.get(Meta, f"month_label:{product}")
        return m.value if m else ""

    def last_updated(product):
        m = db.session.get(Meta, f"last_updated:{product}")
        return m.value if m else None

    class MergedRow:
        """One centre combined across several course groups (a combined view such as BBA + IPM Indore 27)."""
        def __init__(self, rows):
            first = rows[0]
            self.region, self.center, self.coco, self.city = first.region, first.center, first.coco, first.city
            self.cohort = "+".join(r.cohort for r in rows)
            self.data = metrics.aggregate([r.data for r in rows])

    def visible_rows(u, product, cohort):
        rows = []
        if product and cohort:
            ps = P.parts(cohort)
            rows = (CenterData.query.filter(CenterData.product == product, CenterData.cohort.in_(ps))
                    .order_by(CenterData.id).all())
            if len(ps) > 1:                      # combined view: merge the same centre across its groups
                by_centre = {}
                for r in rows:
                    by_centre.setdefault(r.center, []).append(r)
                rows = [MergedRow(rs) for rs in by_centre.values()]
        if u.sees_everything:
            return rows
        regs = {r.lower() for r in u.region_list}
        cs = {c.lower() for c in u.center_list}
        return [r for r in rows if r.region.lower() in regs and (not cs or r.center.lower() in cs)]

    # ---------- auth ----------
    @app.route("/login", methods=["GET", "POST"])
    def login():
        if request.method == "POST":
            u = User.query.filter_by(email=request.form.get("email", "").strip().lower()).first()
            if u and u.active and check_password_hash(u.password_hash, request.form.get("password", "")):
                session.clear()
                session["uid"] = u.id
                return redirect(url_for("dashboard"))
            flash("Wrong email or password", "err")
        return render_template("login.html")

    @app.route("/logout", methods=["POST"])
    def logout():
        session.clear()
        return redirect(url_for("login"))

    # ---------- dashboard ----------
    FILTER_KEYS = ("coco", "region", "center")

    def build_cols(u, rows, f, expand_all, ims_rows=None):
        """Columns: centres (when expanded), a total for each sub-area (city) of a region, a total for each
        region, then the All India / Total IMS columns. Colour kinds: centre, subtotal (city), total (region),
        grand (all regions in view), ims (every region of the product)."""
        def col(label, kind, rs):
            return {"label": label, "kind": kind, "vals": metrics.column_values([r.data for r in rs])}

        by_region = {}
        for r in rows:
            by_region.setdefault(r.region, []).append(r)
        cols = []
        for region, rs in by_region.items():
            cities = list(dict.fromkeys(r.city for r in rs))
            expand = len(rs) > 1 and (expand_all or region in metrics.EXPAND_REGIONS
                                      or len(by_region) == 1)
            if len(cities) > 1:
                # a region made of several sub-areas, e.g. Mumbai (South), Mumbai (North), Mumbai (West)
                for city in cities:
                    crs = [r for r in rs if r.city == city]
                    if expand:
                        cols.extend(col(r.center, "centre", [r]) for r in crs)
                        if len(crs) > 1:
                            cols.append(col(f"{city} - Total", "subtotal", crs))
                    else:
                        label = crs[0].center if (len(crs) == 1 and expand_all) else city
                        cols.append(col(label, "subtotal", crs))
                cols.append(col(f"{region} - Total", "total", rs))
            elif expand:
                cols.extend(col(r.center, "centre", [r]) for r in rs)
                cols.append(col(f"{region} - Total", "total", rs))
            else:
                # one centre picked in the Centre filter -> name the column after the centre, not its region
                label = rs[0].center if (len(rs) == 1 and (f["center"] or expand_all)) else region
                cols.append(col(label, "total", rs))
        grand_set = None
        if len(by_region) > 1:
            use = [r for r in rows if not (u.sees_everything and r.region in metrics.EXCLUDE_FROM_TOTAL)]
            grand_set = {id(r) for r in use}
            excl = u.sees_everything and any(r.region in metrics.EXCLUDE_FROM_TOTAL for r in rows)
            if excl:
                label = "All India (Excl " + ", ".join(metrics.EXCLUDE_FROM_TOTAL) + ")"
            elif u.sees_everything:
                label = "All India" + (f" ({f['coco']})" if f["coco"] else "")
            else:
                label = "Total"
            cols.append(col(label, "grand", use))
        # Total IMS: every region of this product/year (the Region and Centre filters do not shrink it),
        # for logins that see everything only, so a regional login never sees other regions' numbers.
        if ims_rows and u.sees_everything:
            ims_label = "Total IMS" + (f" ({f['coco']})" if f["coco"] else "")
            if grand_set is not None and grand_set == {id(r) for r in ims_rows}:
                cols[-1]["label"], cols[-1]["kind"] = ims_label, "ims"      # already the same numbers: just rename
            else:
                cols.append(col(ims_label, "ims", ims_rows))
        return cols

    def dash_context(u):
        product = active_product(u)
        year_key, cohort = active_year(u)
        rows = visible_rows(u, product, cohort)
        all_rows = rows
        f = {k: request.args.get(k, "") for k in FILTER_KEYS}
        # Filters cascade: COCO -> Region -> Centre. Each list only offers what is left after the
        # choices above it, and a choice that no longer fits (parent changed) is dropped.
        opts = {}
        for k in FILTER_KEYS:
            opts[k] = sorted({getattr(r, k) for r in rows if getattr(r, k)})
            if f[k] and f[k] not in opts[k]:
                f[k] = ""
            if f[k]:
                rows = [r for r in rows if getattr(r, k) == f[k]]
        # The table only appears once something is selected. If this login has nothing to
        # choose between (every filter has a single option), show it straight away.
        selectable = any(len(v) > 1 for v in opts.values())
        has_sel = any(f.values()) or not selectable
        expand_all = request.args.get("expand") == "1"
        ims_rows = [r for r in all_rows if not f["coco"] or r.coco == f["coco"]]
        cols = build_cols(u, rows, f, expand_all, ims_rows) if has_sel else []
        return dict(f=f, opts=opts, has_sel=has_sel, expand_all=expand_all, cols=cols, product=product, cohort=cohort, cohort_label=P.pretty(cohort),
                    metrics=metrics.labelled(month_label(product)), title=P.heading(cohort))

    def _safe(x):          # stop spreadsheet formula injection in exported text
        x = str(x)
        return "'" + x if x[:1] in ("=", "+", "-", "@") else x

    def csv_response(cols, name, product, cohort):
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow([P.heading(cohort)] + [_safe(c["label"]) for c in cols])
        for i, m in enumerate(metrics.labelled(month_label(product))):
            w.writerow([m["label"]] + [c["vals"][i] for c in cols])
        return Response("\ufeff" + buf.getvalue(), mimetype="text/csv; charset=utf-8",
                        headers={"Content-Disposition": f"attachment; filename={name}-{product}-{cohort.replace('+', '_')}-{date.today():%Y-%m-%d}.csv"})

    @app.route("/")
    @login_required()
    def dashboard(u):
        ctx = dash_context(u)
        return render_template("dashboard.html", u=u, updated=last_updated(ctx["product"]), **ctx)

    @app.route("/export.csv")
    @login_required()
    def export_csv(u):
        ctx = dash_context(u)
        if not ctx["has_sel"] or not ctx["cols"]:
            abort(400, "Select something on the dashboard first")
        return csv_response(ctx["cols"], "mrm-report", ctx["product"], ctx["cohort"])

    # ---------- comparison ----------
    def compare_context(u):
        product = active_product(u)
        year_key, cohort = active_year(u)
        rows = visible_rows(u, product, cohort)
        cities = sorted({r.city for r in rows if r.city})
        sel = []
        for i in (1, 2, 3):
            c = request.args.get(f"c{i}", "")
            sel.append(c if c in cities and c not in sel else "")
        cols = []
        picked = [c for c in sel if c]
        if len(picked) >= 2:
            for c in picked:
                cols.append({"label": c, "kind": "total",
                             "vals": metrics.column_values([r.data for r in rows if r.city == c])})
        return dict(cities=cities, sel=sel, cols=cols, product=product, cohort=cohort,
                    metrics=metrics.labelled(month_label(product)), title=P.heading(cohort))

    @app.route("/compare")
    @login_required()
    def compare(u):
        ctx = compare_context(u)
        return render_template("compare.html", u=u, updated=last_updated(ctx["product"]), **ctx)

    @app.route("/compare.csv")
    @login_required()
    def compare_csv(u):
        ctx = compare_context(u)
        if not ctx["cols"]:
            abort(400, "Select at least 2 cities first")
        return csv_response(ctx["cols"], "mrm-comparison", ctx["product"], ctx["cohort"])

    # ---------- admin: users ----------
    def geo_data():
        """Every region and centre that exists in the loaded data, with the products it appears in."""
        regs, cens = {}, {}
        for r in db.session.query(CenterData.product, CenterData.region, CenterData.center).distinct():
            regs.setdefault(r.region, set()).add(r.product)
            c = cens.setdefault(r.center, {"region": r.region, "products": set()})
            c["products"].add(r.product)
        return {"regions": {k: sorted(v) for k, v in regs.items()},
                "centres": {k: {"region": v["region"], "products": sorted(v["products"])} for k, v in cens.items()}}

    @app.route("/admin/users")
    @login_required(admin=True)
    def admin_users(u):
        return render_template("admin_users.html", u=u, users=User.query.order_by(User.email).all(),
                               prods={c: P.PRODUCTS[c] for c in P.enabled_codes()}, geo=geo_data())

    def _values(name):
        """All ticked values of a field. Also accepts the old 'a, b, c' text form."""
        out = []
        for v in request.form.getlist(name):
            out += [x.strip() for x in v.split(",") if x.strip()]
        return list(dict.fromkeys(out))

    @app.route("/admin/users/save", methods=["POST"])
    @login_required(admin=True)
    def admin_user_save(u):
        uid = request.form.get("id")
        email = request.form.get("email", "").strip().lower()
        pw = request.form.get("password", "")
        target = db.session.get(User, int(uid)) if uid else None
        codes = [c for c in request.form.getlist("products") if c in P.enabled_codes()]
        is_admin = bool(request.form.get("is_admin")) or bool(target and target.id == u.id)
        if not codes and not is_admin:
            flash("Tick at least one product (PG / UG / Law) for a mentor", "err")
            return redirect(url_for("admin_users"))
        regions, centers = _values("regions"), _values("centers")
        geo = geo_data()
        if not is_admin and not regions:
            flash("Choose at least one region (or “All regions”) for a mentor", "err")
            return redirect(url_for("admin_users"))
        warnings = []
        if "*" in regions:
            regions, centers = ["*"], []                       # all regions: centres are not needed
        else:
            chosen = {r.lower() for r in regions}
            wrong = [c for c in centers if c in geo["centres"] and geo["centres"][c]["region"].lower() not in chosen]
            if wrong:
                flash("These centres are not in the region(s) you chose: " + ", ".join(
                    f"{c} (region {geo['centres'][c]['region']})" for c in wrong) +
                    ". Tick their region too, or untick the centre.", "err")
                return redirect(url_for("admin_users"))
            unknown = [x for x in regions + centers if x not in geo["regions"] and x not in geo["centres"]]
            if unknown:
                warnings.append("not found in the loaded data: " + ", ".join(unknown))
            if codes:
                nodata = [r for r in regions if r in geo["regions"] and not set(geo["regions"][r]) & set(codes)]
                if nodata:
                    warnings.append("no data for the ticked product(s): " + ", ".join(nodata))
        if not target:
            if not email or len(pw) < 6:
                flash("Email and a password of at least 6 characters are required", "err")
                return redirect(url_for("admin_users"))
            if User.query.filter_by(email=email).first():
                flash("That email already exists", "err")
                return redirect(url_for("admin_users"))
            target = User(email=email)
            db.session.add(target)
        target.name = request.form.get("name", "").strip()
        target.regions = ",".join(regions)
        target.centers = ",".join(centers)
        target.products = ",".join(codes)
        target.is_admin = bool(request.form.get("is_admin"))
        target.active = bool(request.form.get("active")) if uid else True
        if target.id == u.id:                      # never lock yourself out
            target.is_admin, target.active = True, True
        if pw:
            if len(pw) < 6:
                flash("Password must be at least 6 characters", "err")
                return redirect(url_for("admin_users"))
            target.password_hash = generate_password_hash(pw)
        db.session.commit()
        flash(f"Saved {target.email}", "ok")
        if warnings:
            flash("Heads-up for " + target.email + " – " + "; ".join(warnings) + ". They would see nothing for those.", "err")
        return redirect(url_for("admin_users"))

    @app.route("/admin/users/<int:uid>/delete", methods=["POST"])
    @login_required(admin=True)
    def admin_user_delete(u, uid):
        t = db.session.get(User, uid)
        if t and t.id != u.id:
            db.session.delete(t)
            db.session.commit()
            flash(f"Deleted {t.email}", "ok")
        return redirect(url_for("admin_users"))

    # ---------- admin: data ----------
    @app.route("/admin/data")
    @login_required(admin=True)
    def admin_data(u):
        mp = {m.city: m.region for m in RegionMap.query.all()}
        cities = sorted({r.city for r in CenterData.query.all()})
        text_ = "\n".join(f"{c} = {mp.get(c, c)}" for c in cities)
        meta = {m.key: m.value for m in Meta.query.all()}
        plist = []
        for c in P.enabled_codes():
            det = json.loads(meta.get(f"sync_detail:{c}") or "{}")
            unlisted = {x: v for x, v in det.get("cohorts", {}).items() if x not in P.base_cohorts(c)}
            plist.append(dict(code=c, label=P.PRODUCTS[c]["label"], cohort_list=P.base_cohorts(c), unlisted=unlisted,
                              n=CenterData.query.filter_by(product=c).count(),
                              mode=P.source(c), cohorts=P.cohorts(c),
                              updated=meta.get(f"last_updated:{c}"), source=meta.get(f"last_source:{c}"),
                              detail=json.loads(meta.get(f"sync_detail:{c}") or "{}"),
                              gsheet=bool(P.sheet_id(c)) and bool(os.environ.get("GOOGLE_SERVICE_ACCOUNT_JSON")),
                              env=P.env_hint(c),
                              tabs=(P.enrol_tab(c),) if P.source(c) == "enrolment" else (P.tab(c, "myplan"), P.tab(c, "sim"))))
        return render_template("admin_data.html", u=u, plist=plist, regionmap=text_)

    @app.route("/admin/counts")
    @login_required(admin=True)
    def admin_counts(u):
        """Students per centre for EVERY course group at once - for checking against the sheet's pivots."""
        code = (request.args.get("p") or "").upper()
        code = code if code in P.enabled_codes() else P.enabled_codes()[0]
        q = (request.args.get("q") or "").strip().lower()
        rows = CenterData.query.filter_by(product=code).all()
        cohorts = P.base_cohorts(code) + sorted({r.cohort for r in rows} - set(P.base_cohorts(code)))
        grid = {}
        for r in rows:
            key = (r.region, r.center, r.coco)
            if q and q not in f"{r.region} {r.center} {r.city}".lower():
                continue
            grid.setdefault(key, {})[r.cohort] = grid.get(key, {}).get(r.cohort, 0) + int(r.data.get("enrol") or 0)
        lines = [dict(region=k[0], center=k[1], coco=k[2], per=v, total=sum(v.values()))
                 for k, v in sorted(grid.items())]
        totals = {c: sum(l["per"].get(c, 0) for l in lines) for c in cohorts}
        return render_template("admin_counts.html", u=u, code=code, q=q, cohorts=cohorts, lines=lines,
                               totals=totals, grand=sum(totals.values()), prods=P.enabled_codes())

    def _product_from_form():
        code = (request.form.get("product") or "").upper()
        return code if code in P.enabled_codes() else None

    def do_import(product, label, xlsx=None):
        """Read + calculate + save one product. Returns a message. Raises on failure."""
        name = P.PRODUCTS[product]["label"]
        if P.source(product) == "pivot":
            rows = (ingest.rows_from_xlsx(xlsx, product) if xlsx is not None else ingest.rows_from_gsheet(product))
            n, mismatch = ingest.store(product, *rows, source=label)
            msg = f"{name}: loaded {n} centres from {label} (pivot tabs)."
            return msg + (f" Only in one sheet: {', '.join(mismatch[:8])}" if mismatch else "")
        rows = enrol.rows_from_xlsx(xlsx, product) if xlsx is not None else enrol.rows_from_gsheet(product)
        n, parts, rep = enrol.store(product, rows, label)
        msg = f"{name}: calculated from {rep['rows']} student rows in {label} – " + "; ".join(parts) + "."
        if rep["ignored"]:
            msg += f" {rep['ignored']} 'Ignore' rows left out."
        if rep["other_cohorts"]:
            msg += f" Also found cohort(s) {', '.join(rep['other_cohorts'])} (not shown)."
        return msg

    def _run(product, label, xlsx=None):
        try:
            flash(do_import(product, label, xlsx), "ok")
        except Exception as e:  # show the real reason to the admin
            db.session.rollback()
            flash(f"Import failed: {e}", "err")

    @app.route("/admin/data/upload", methods=["POST"])
    @login_required(admin=True)
    def admin_upload(u):
        product, fl = _product_from_form(), request.files.get("file")
        if not product:
            flash("Unknown product", "err")
        elif not fl or not fl.filename.lower().endswith((".xlsx", ".xlsm")):
            flash("Choose the .xlsx file", "err")
        else:
            _run(product, f"upload: {fl.filename}", xlsx=fl.stream)
        return redirect(url_for("admin_data"))

    @app.route("/admin/data/sync", methods=["POST"])
    @login_required(admin=True)
    def admin_sync(u):
        product = _product_from_form()
        if not product:
            flash("Unknown product", "err")
        else:
            _run(product, "Google Sheet")
        return redirect(url_for("admin_data"))

    @app.route("/admin/data/regions", methods=["POST"])
    @login_required(admin=True)
    def admin_regions(u):
        RegionMap.query.delete()
        for line in request.form.get("map", "").splitlines():
            if "=" in line:
                c, r = [x.strip() for x in line.split("=", 1)]
                if c and r and c != r:
                    db.session.add(RegionMap(city=c, region=r))
        db.session.commit()
        ingest.reapply_region_map()
        flash("Region mapping saved", "ok")
        return redirect(url_for("admin_data"))

    @app.route("/api/cron-sync")
    def cron_sync():
        secret = os.environ.get("CRON_SECRET")
        if not secret or request.headers.get("Authorization") != f"Bearer {secret}":
            abort(401)
        out = {}
        for code in P.enabled_codes():
            if not P.sheet_id(code):
                continue
            try:
                out[code] = do_import(code, "Google Sheet (cron)")
            except Exception as e:
                db.session.rollback()
                out[code] = f"error: {e}"
        return jsonify(ok=not any(str(v).startswith("error") for v in out.values()), result=out)

    return app


app = create_app()

if __name__ == "__main__":
    app.run(debug=True, port=5000)
