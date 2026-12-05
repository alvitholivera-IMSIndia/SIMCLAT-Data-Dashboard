# SimCLAT results site (separate from the MRM dashboard)

Students see their own SimCLAT results with their IMS PIN. Centre heads see their centre's students.
The site only displays what is in the sheet. Ranks and marks are not calculated here.

## Data
- Sheet `Batch` (set `RESULTS_SHEET` to change). Columns are matched by header text.
- A student belongs to the centre in `Service Center Name` (spaces are trimmed).
- Admin > Data: upload the workbook (replaces all results) or sync from Google Sheet.
- NEVER commit real student data. `.gitignore` blocks .xlsx and .csv except `demo_results.xlsx` (made-up students).

## Run locally
    pip install -r requirements.txt
    python make_demo_data.py
    ADMIN_EMAIL=you@ims.com ADMIN_PASSWORD=secret1 python app.py
Log in at /login, then Admin > Data > upload `demo_results.xlsx`. Demo student PINs look like STU0009000001.

## Deploy on Vercel (own project and own Neon database)
Variables: SECRET_KEY, ADMIN_EMAIL, ADMIN_PASSWORD, DATABASE_URL (from Neon).
Optional: RESULTS_GSHEET_ID, GOOGLE_SERVICE_ACCOUNT_JSON, CRON_SECRET.

## Student login (IMS PIN only)
Weak by design: anyone who knows or guesses a PIN can see that student's results.
Safeguards: 10 wrong PINs per 15 minutes per address, results pages are not cached or indexed,
and Admin > Data has a switch to turn student login off. Plan: move to phone + OTP.
