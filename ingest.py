"""Reads the 'Batch' sheet (uploaded .xlsx or Google Sheet) into the results table.
Columns are found by header text, so column order does not matter and the typo'd
headers ('Obatined') are fine. Text is trimmed so 'Vashi ' and 'Vashi' are one centre."""
import io
import json
import os
import re
from datetime import datetime, timezone

import openpyxl

from models import Meta, Result, SECTIONS, db

RESULTS_SHEET = os.environ.get("RESULTS_SHEET", "Batch")
SECTION_WORDS = {"eng": "english", "ca": "current affairs", "legal": "legal",
                 "logical": "logical", "quant": "quantitative"}


def _norm(v):
    return re.sub(r"\s+", " ", str(v if v is not None else "")).strip().lower()


def _txt(v):
    return re.sub(r"\s+", " ", str(v)).strip() if v is not None else ""


def _num(v):
    if v is None or v == "":
        return None
    try:
        return float(str(v).replace(",", "").strip())
    except ValueError:
        return None


def _int(v):
    n = _num(v)
    return int(round(n)) if n is not None else None


def parse(rows):
    hdr = next((i for i, r in enumerate(rows[:15]) if any(_norm(c) in ("imspin", "ims pin") for c in r)), None)
    if hdr is None:
        raise ValueError("Could not find a header row with 'imspin'")
    heads = [_norm(c) for c in rows[hdr]]

    def col(pred):
        return next((i for i, h in enumerate(heads) if h and pred(h)), None)

    c = {
        "imspin": col(lambda h: h in ("imspin", "ims pin")),
        "air_rank": col(lambda h: h == "air rank"),
        "test_id": col(lambda h: h in ("testid", "test id")),
        "name": col(lambda h: h == "name"),
        "branch": col(lambda h: h == "branch"),
        "variant": col(lambda h: h == "variant"),
        "total_score": col(lambda h: h == "total score"),
        "overall": col(lambda h: h == "overall marks"),
        "test_name": col(lambda h: h == "simtest name"),
        "center": col(lambda h: h.startswith("service center") or h in ("center name", "centre name", "center", "centre")),
        "email": col(lambda h: "email" in h or h in ("e-mail", "mail id", "mailid")),
        "test_no": col(lambda h: h in ("simtest number", "simtest no", "simtest no.")),
        "center_rank": col(lambda h: h == "center rank"),
    }
    for key, _, _ in SECTIONS:
        w = SECTION_WORDS[key]
        c[key + "_total"] = col(lambda h, w=w: w in h and "total" in h)
        c[key] = col(lambda h, w=w: w in h and "total" not in h)
    missing = [k for k in ("imspin", "name", "center", "overall") if c[k] is None]
    if c["test_id"] is None and c["test_name"] is None:
        missing.append("testId or SimTest Name")
    if missing:
        raise ValueError("Missing columns in the sheet: " + ", ".join(missing))

    out, skipped = {}, 0
    for r in rows[hdr + 1:]:
        r = list(r) + [None] * (len(heads) - len(r))
        pin = _txt(r[c["imspin"]]).upper().replace(" ", "")
        tname = _txt(r[c["test_name"]]) if c["test_name"] is not None else ""
        if not tname and c["test_no"] is not None and _txt(r[c["test_no"]]):
            n = _num(r[c["test_no"]])
            tname = f"SimCLAT {int(n) if n is not None and n.is_integer() else _txt(r[c['test_no']])}"
        tid = (_txt(r[c["test_id"]]) if c["test_id"] is not None else "") or tname     # testId can be blank
        if not pin or not tid:
            skipped += 1
            continue
        rec = {"imspin": pin, "test_id": tid,
               "test_name": tname or tid,
               "name": _txt(r[c["name"]]),
               "branch": _txt(r[c["branch"]]) if c["branch"] is not None else "",
               "variant": _txt(r[c["variant"]]) if c["variant"] is not None else "",
               "center": _txt(r[c["center"]]),
               "air_rank": _int(r[c["air_rank"]]) if c["air_rank"] is not None else None,
               "center_rank": _int(r[c["center_rank"]]) if c["center_rank"] is not None else None,
               "total_score": _num(r[c["total_score"]]) if c["total_score"] is not None else None,
               "overall": _num(r[c["overall"]]),
               "email": _txt(r[c["email"]]).lower() if c["email"] is not None else ""}
        for key, _, _ in SECTIONS:
            rec[key] = _num(r[c[key]]) if c[key] is not None else None
            rec[key + "_total"] = _num(r[c[key + "_total"]]) if c[key + "_total"] is not None else None
        out[(pin, tid)] = rec
    return list(out.values()), skipped


def rows_from_xlsx(fileobj):
    wb = openpyxl.load_workbook(io.BytesIO(fileobj.read()), data_only=True, read_only=True)
    ws = next((w for w in wb.worksheets if w.title.strip().lower() == RESULTS_SHEET.lower()), None)
    if ws is None:
        if len(wb.worksheets) == 1:
            ws = wb.worksheets[0]
        else:
            raise ValueError(f"Sheet '{RESULTS_SHEET}' not found. Sheets: {[w.title for w in wb.worksheets]}")
    return [list(r) for r in ws.iter_rows(values_only=True)]


def gsheet_configured():
    return bool(os.environ.get("RESULTS_GSHEET_ID") and os.environ.get("GOOGLE_SERVICE_ACCOUNT_JSON"))


def rows_from_gsheet():
    import requests
    from google.auth.transport.requests import Request
    from google.oauth2 import service_account

    sheet_id, sa = os.environ.get("RESULTS_GSHEET_ID"), os.environ.get("GOOGLE_SERVICE_ACCOUNT_JSON")
    if not sheet_id or not sa:
        raise ValueError("RESULTS_GSHEET_ID / GOOGLE_SERVICE_ACCOUNT_JSON are not configured")
    creds = service_account.Credentials.from_service_account_info(
        json.loads(sa), scopes=["https://www.googleapis.com/auth/spreadsheets.readonly"])
    creds.refresh(Request())
    tab = "'" + RESULTS_SHEET.replace("'", "''") + "'"          # 'Master File' works, Master File may not
    url = f"https://sheets.googleapis.com/v4/spreadsheets/{sheet_id}/values/{requests.utils.quote(tab, safe='')}"
    r = requests.get(url, headers={"Authorization": f"Bearer {creds.token}"},
                     params={"valueRenderOption": "UNFORMATTED_VALUE"}, timeout=60)
    if r.status_code >= 400:
        try:
            detail = r.json().get("error", {}).get("message", "")
        except ValueError:
            detail = r.text[:200]
        raise ValueError(f"Google Sheets said {r.status_code}: {detail}")
    return r.json().get("values", [])


def store(rows, source):
    recs, skipped = parse(rows)
    Result.query.delete()
    for i in range(0, len(recs), 500):
        db.session.bulk_insert_mappings(Result, recs[i:i + 500])
    stamp = datetime.now(timezone.utc).strftime("%d %b %Y %H:%M UTC")
    for k, v in (("last_updated", stamp), ("last_source", source)):
        m = db.session.get(Meta, k) or Meta(key=k)
        m.value = v
        db.session.add(m)
    db.session.commit()
    return len(recs), skipped
