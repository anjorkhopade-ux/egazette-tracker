"""
eGazette tracker
================
Runs every 15 minutes on GitHub Actions. Each run:

  1. Reads https://egazette.gov.in/RecentUploads.aspx?Category=6
  2. Keeps only gazettes from the ministries / bodies in MINISTRY_KEYWORDS
  3. Skips anything already handled (remembered in state.json)
  4. Downloads the PDF and pulls out its text
  5. Sends the text to OpenAI for a plain-English summary
  6. Emails you the summary + PDF link (+ the PDF attached, if small)
  7. Saves the gazette ID in state.json so it is never emailed twice

You normally only need to edit the SETTINGS block below.
Passwords and keys are NOT stored here - they live in GitHub "Secrets".
"""

import base64
import html
import io
import json
import os
import re
import shutil
import smtplib
import sys
import time
import traceback
from datetime import datetime, timedelta, timezone
from email.mime.application import MIMEApplication
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from urllib.parse import urljoin

import requests
import urllib3
from bs4 import BeautifulSoup

# ============================== SETTINGS ==============================

RECENT_URL = "https://egazette.gov.in/RecentUploads.aspx?Category=6"

# A gazette is tracked if its Ministry / Department / Office contains ANY of these
# (not case-sensitive; "&" and "and" are treated the same; extra spaces ignored).
MINISTRY_KEYWORDS = [
    "commerce",
    "corporate affairs",
    "company affairs",
    "finance",
    "law and justice",
    "law & justice",
    "msme",
    "micro, small and medium",
    "reserve bank",
    "foreign trade",
    "securities and exchange",
    "insolvency and bankruptcy",
    "international financial services",
    "chartered accountants",
    "Commerce and Industry",
]

MAX_PAGES = 5            # how many pages of the "recent uploads" list to read
SEARCH_DAYS = 3          # backup route: search Extraordinary gazettes from the last N days
SEARCH_MAX_PAGES = 30    # backup route: max result pages to read
MAX_ITEMS_PER_RUN = 8    # cap per run; anything left over is picked up next run
MAX_ATTEMPTS = 3         # if PDF/AI keeps failing, email without the summary after this many runs
ATTACH_PDF_MAX_MB = 8    # attach the PDF to the email if it is smaller than this
FAILURE_ALERT_AFTER = 4  # email you if the site can't be read this many runs in a row (4 x 15 min = 1 hour)

OPENAI_MODEL = os.environ.get("OPENAI_MODEL") or "gpt-4o-mini"
MAX_TEXT_CHARS = 60000   # how much PDF text is sent to OpenAI

STATE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "state.json")
IST = timezone(timedelta(hours=5, minutes=30))
DRY_RUN = os.environ.get("DRY_RUN") == "1"   # "1" = print emails instead of sending

ANALYSIS_PROMPT = """You are a legal and regulatory analyst specialising in Indian government notifications.

Analyse the Gazette of India notification below (if it is bilingual, use the English portion) and write a clear summary with exactly these sections:

1. WHAT: What is being notified or changed
2. MINISTRY: Which ministry / department / body issued it
3. NOTIFICATION NO. & DATE: The notification number (e.g. G.S.R./S.O. number) and date
4. EFFECTIVE DATE: When it comes into effect (say "Not stated" if not given)
5. KEY CHANGES: The main points, as short bullet points in plain English
6. WHO IS AFFECTED: Which businesses, professionals or people are impacted
7. ACTION NEEDED: Any compliance step, deadline or filing it creates (say "None stated" if none)

Rules: use only what is in the notification; do not guess. Plain English, no legal jargon, no markdown symbols like ** or #. Keep it under 400 words."""

# =====================================================================

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"),
    "Accept-Language": "en-IN,en;q=0.9",
}
GAZETTE_ID_RE = re.compile(r"\bCG-[A-Z]{2}-[A-Z]-\d{8}-\d+\b")


def log(msg):
    print(f"[{datetime.now(IST):%Y-%m-%d %H:%M:%S} IST] {msg}", flush=True)


# ----------------------------- state -----------------------------

def load_state():
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE, encoding="utf-8") as f:
            st = json.load(f)
    else:
        st = {}
    st.setdefault("seen", {})          # gazette_id -> time it was emailed
    st.setdefault("attempts", {})      # gazette_id -> failed attempts so far
    st.setdefault("consecutive_failures", 0)
    return st


def save_state(st):
    cutoff = (datetime.now(IST) - timedelta(days=180)).isoformat()
    st["seen"] = {k: v for k, v in st["seen"].items() if v >= cutoff}
    # date only, so the file changes at least once a day (keeps GitHub from pausing
    # the schedule for inactivity) without creating a commit every 15 minutes
    st["last_run_date"] = datetime.now(IST).strftime("%Y-%m-%d")
    st.pop("last_run", None)
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(st, f, indent=1, sort_keys=True)


# ----------------------------- web -----------------------------

def http(session, method, url, **kw):
    """GET/POST with retries. Gov sites sometimes have broken certificates,
    so if the secure check fails we retry without it (public, read-only data)."""
    kw.setdefault("timeout", 60)
    last = None
    for attempt in range(3):
        for verify in (True, False):
            try:
                r = session.request(method, url, verify=verify, **kw)
                if r.status_code == 200:
                    return r
                last = f"HTTP {r.status_code}"
                break
            except requests.exceptions.SSLError as e:
                last = e
                continue
            except requests.RequestException as e:
                last = e
                break
        time.sleep(5 * (attempt + 1))
    raise RuntimeError(f"Could not load {url}: {last}")


def norm(text):
    text = (text or "").lower().replace("&", " and ")
    return re.sub(r"\s+", " ", text).strip()


def matches_keywords(*fields):
    blob = norm(" ".join(fields))
    blob_nospace = blob.replace(" ", "")
    for kw in MINISTRY_KEYWORDS:
        k = norm(kw)
        if k in blob or k.replace(" ", "") in blob_nospace:
            return kw
    return None


HEADER_MAP = [
    ("ministry", r"ministry|organi[sz]ation"),
    ("department", r"department"),
    ("office", r"office"),
    ("subject", r"subject"),
    ("category", r"category"),
    ("part", r"part|section"),
    ("issue_date", r"issue\s*date"),
    ("publish_date", r"publish"),
    ("gazette_id", r"gazette\s*id|ugid"),
    ("download", r"download|view|pdf|file"),
]


def own_rows(table):
    return [tr for tr in table.find_all("tr") if tr.find_parent("table") is table]


def parse_listing(soup, page_url):
    """Find the gazette table on the page and return a list of dicts."""
    best = []
    for table in soup.find_all("table"):
        rows = own_rows(table)
        if len(rows) < 2:
            continue
        # header row = first row mentioning "subject" and "ministry"/"gazette"
        header_idx, cols = None, []
        for i, tr in enumerate(rows[:3]):
            cells = [c.get_text(" ", strip=True) for c in tr.find_all(["th", "td"], recursive=False)]
            joined = " ".join(cells).lower()
            if "subject" in joined and ("ministry" in joined or "gazette" in joined):
                header_idx = i
                for c in cells:
                    key = ""
                    for name, pat in HEADER_MAP:
                        if re.search(pat, c, re.I):
                            key = name
                            break
                    cols.append(key)
                break
        if header_idx is None:
            continue

        items = []
        for tr in rows[header_idx + 1:]:
            tds = tr.find_all("td", recursive=False)
            if len(tds) < 3:
                continue
            row = {"ministry": "", "department": "", "office": "", "subject": "",
                   "category": "", "part": "", "issue_date": "", "publish_date": "",
                   "gazette_id": "", "pdf_url": ""}
            for i, td in enumerate(tds):
                key = cols[i] if i < len(cols) else ""
                if key and key != "download":
                    row[key] = td.get_text(" ", strip=True)
            m = GAZETTE_ID_RE.search(row["gazette_id"]) or GAZETTE_ID_RE.search(tr.get_text(" ", strip=True))
            if not m:
                continue
            row["gazette_id"] = m.group(0)
            row["pdf_url"] = find_pdf_link(tr, page_url) or derive_pdf_url(row["gazette_id"])
            items.append(row)
        if len(items) > len(best):
            best = items
    return best


def find_pdf_link(tr, page_url):
    for tag in tr.find_all(["a", "input", "img"]):
        for attr in ("href", "onclick", "src"):
            val = tag.get(attr) or ""
            m = re.search(r"""['"]?([^'"\s()]+\.pdf)""", val, re.I)
            if m:
                return urljoin(page_url, m.group(1))
    return None


def derive_pdf_url(gazette_id):
    # CG-DL-E-03122026-268512  ->  https://egazette.gov.in/WriteReadData/2026/268512.pdf
    parts = gazette_id.split("-")
    year, number = parts[3][-4:], parts[4]
    return f"https://egazette.gov.in/WriteReadData/{year}/{number}.pdf"


BASE = "https://egazette.gov.in/"
SKIP_ALWAYS = {"btnStandard", "btn_Reforms", "btnHindi"}
SKIP_SEARCHMENU = {"btnGazetteID", "btnContentID", "btnMinistry", "btnBill",
                   "btnNotification", "btnPublish", "btneSearch"}
DEBUG_DIR = "debug"


def save_debug(name, text):
    os.makedirs(DEBUG_DIR, exist_ok=True)
    with open(os.path.join(DEBUG_DIR, name), "w", encoding="utf-8") as f:
        f.write(text)


def is_error_page(r):
    return "error.aspx" in r.url.lower() or "pagenotfound" in r.text.lower()


def form_data(soup, skip=()):
    """All fields of the page's ASP.NET form, the way a browser would send them."""
    form = soup.find("form")
    if form is None:
        return None, None
    data = []
    for tag in form.find_all(["input", "select"]):
        name = tag.get("name")
        if not name:
            continue
        if tag.name == "input":
            if (tag.get("type") in ("image", "checkbox", "radio")
                    or name in SKIP_ALWAYS or name in skip):
                continue
            data.append((name, tag.get("value") or ""))
        else:
            if name == "ddlMinistry":
                value = "Select Ministry"
            elif name == "ddlDepartment":
                value = "Select Department"
            elif name == "ddlOffice":
                value = "Select Office"
            else:
                opt = tag.find("option", selected=True)
                value = (opt.get("value") or "") if opt else ""
            data.append((name, value))
    return form.get("action") or "", data


def set_field(data, key, value):
    out = [(k, v) for k, v in data if k != key]
    out.append((key, value))
    return out


def postback(session, soup, url, fields=(), skip=(), drop_buttons=False, name="post"):
    action, data = form_data(soup, skip)
    if data is None:
        raise RuntimeError(f"no form found on {url}")
    if drop_buttons:   # a pager click must not also "press" the other buttons
        form = soup.find("form")
        buttons = {i.get("name") for i in form.find_all("input", type="submit")}
        data = [(k, v) for k, v in data if k not in buttons]
    for k, v in fields:
        data = set_field(data, k, v)
    r = http(session, "POST", urljoin(url, action), data=data, headers={"Referer": url})
    save_debug(f"{name}.html", r.text)
    if is_error_page(r):
        raise RuntimeError(f"site returned its error page after {name}")
    return BeautifulSoup(r.text, "html.parser"), r.url


def next_page_target(soup, page_no):
    """ASP.NET grid pager: <a href="javascript:__doPostBack('gvX','Page$2')">2</a>"""
    for a in soup.find_all("a", href=True):
        if a.get_text(strip=True) == str(page_no + 1) and "__doPostBack" in a["href"]:
            args = re.findall(r"'([^']*)'", a["href"])
            if len(args) >= 2:
                return args[0], args[1]
    return None


def read_all_pages(session, soup, url, max_pages, label):
    rows = parse_listing(soup, url)
    for page_no in range(1, max_pages):
        target = next_page_target(soup, page_no)
        if not target:
            break
        try:
            soup, url = postback(session, soup, url,
                                 fields=[("__EVENTTARGET", target[0]), ("__EVENTARGUMENT", target[1])],
                                 drop_buttons=True, name=f"{label}_page{page_no + 1}")
        except RuntimeError as e:
            log(f"  could not open page {page_no + 1}: {e}")
            break
        more = parse_listing(soup, url)
        if not more:
            break
        rows += more
    return rows


def open_home(session):
    r = http(session, "GET", BASE)
    save_debug("1_home.html", r.text)
    return BeautifulSoup(r.text, "html.parser"), r.url


def via_recent_uploads(session):
    """Route 1: home page -> the 'Recent Uploads' page, like a person clicking."""
    soup, home_url = open_home(session)
    candidates = []
    for a in soup.find_all("a"):
        href = a.get("href") or ""
        if "recentupload" in href.lower():
            candidates.append(urljoin(home_url, href))
    candidates.append(urljoin(home_url, "RecentUploads.aspx?Category=6"))
    tried = set()
    for url in candidates:
        if url in tried:
            continue
        tried.add(url)
        r = http(session, "GET", url, headers={"Referer": home_url})
        save_debug(f"2_recent_{len(tried)}.html", r.text)
        if is_error_page(r):
            log(f"  {url} -> site error page")
            continue
        page = BeautifulSoup(r.text, "html.parser")
        rows = read_all_pages(session, page, r.url, MAX_PAGES, "recent")
        if rows:
            return rows
        log(f"  {url} -> no gazette table")
    return []


def via_category_search(session):
    """Route 2: home -> Search -> 'Search by Category' -> Extra Ordinary, last few days."""
    soup, url = open_home(session)
    soup, url = postback(session, soup, url, name="3_searchmenu",
                         fields=[("__EVENTTARGET", "sgzt"), ("__EVENTARGUMENT", ""),
                                 ("ddlkeyword", "Select Keyword")])
    soup, url = postback(session, soup, url, skip=SKIP_SEARCHMENU, name="4_searchcategory")
    soup, url = postback(session, soup, url, name="5_category_selected",
                         fields=[("__EVENTTARGET", "ddlGazetteCategory"),
                                 ("ddlGazetteCategory", "Extra Ordinary")])
    today = datetime.now(IST)
    date_from = (today - timedelta(days=SEARCH_DAYS - 1)).strftime("%d-%b-%Y")
    date_to = today.strftime("%d-%b-%Y")
    action, data = form_data(soup)
    for k, v in [("__EVENTTARGET", ""), ("__EVENTARGUMENT", ""),
                 ("ddlGazetteCategory", "Extra Ordinary"),
                 ("txtDateFrom", date_from), ("txtDateTo", date_to)]:
        data = set_field(data, k, v)
    data += [("ImgSubmitDetails.x", "63"), ("ImgSubmitDetails.y", "22")]
    r = http(session, "POST", urljoin(url, action), data=data, headers={"Referer": url})
    save_debug("6_results.html", r.text)
    if is_error_page(r):
        raise RuntimeError("site returned its error page for the search results")
    log(f"  searching Extraordinary gazettes {date_from} to {date_to}")
    return read_all_pages(session, BeautifulSoup(r.text, "html.parser"), r.url,
                          SEARCH_MAX_PAGES, "results")


def date_summary(rows):
    """e.g. '03-Dec-2026: 41, 02-Dec-2026: 112' - shows which days were actually seen."""
    counts = {}
    for r in rows:
        d = r["issue_date"] or r["publish_date"] or "?"
        counts[d] = counts.get(d, 0) + 1
    return ", ".join(f"{d}: {n}" for d, n in list(counts.items())[:8]) or "none"


def fetch_recent(session):
    """Read BOTH routes every run and combine them, so nothing recent is missed."""
    if os.path.isdir(DEBUG_DIR):
        shutil.rmtree(DEBUG_DIR)
    errors, combined, seen = [], [], set()
    for name, route in (("Recent Uploads page", via_recent_uploads),
                        ("Search by Category (last %d days)" % SEARCH_DAYS, via_category_search)):
        log(f"Trying route: {name}")
        try:
            session.cookies.clear()
            rows = route(session)
        except Exception as e:
            log(f"  failed: {e}")
            errors.append(f"{name}: {e}")
            continue
        if not rows:
            log("  no gazette table found")
            errors.append(f"{name}: no gazette table found")
            continue
        new = []
        for r in rows:
            if r["gazette_id"] not in seen:
                seen.add(r["gazette_id"])
                new.append(r)
        combined += new
        log(f"  got {len(rows)} gazettes ({len(new)} not already seen in this run)")
        log(f"  dates: {date_summary(rows)}")
    if not combined:
        raise RuntimeError("Could not read the gazette list. " + " | ".join(errors) +
                           " (pages saved in the run's 'debug-page' download)")
    if errors:
        log("Note - one route failed, the other worked: " + " | ".join(errors))
    return combined


def download_pdf(session, item):
    urls = [item["pdf_url"]]
    derived = derive_pdf_url(item["gazette_id"])
    if derived not in urls:
        urls.append(derived)
    for url in urls:
        try:
            r = http(session, "GET", url, timeout=120)
            if r.content[:5] == b"%PDF-":
                item["pdf_url"] = url
                return r.content
            log(f"  {url} did not return a PDF")
        except RuntimeError as e:
            log(f"  {e}")
    return None


def pdf_text(pdf_bytes):
    from pypdf import PdfReader
    reader = PdfReader(io.BytesIO(pdf_bytes))
    parts, total = [], 0
    for page in reader.pages[:60]:
        try:
            t = page.extract_text() or ""
        except Exception:
            t = ""
        parts.append(t)
        total += len(t)
        if total > MAX_TEXT_CHARS:
            break
    return re.sub(r"[ \t]+", " ", "\n".join(parts)).strip()[:MAX_TEXT_CHARS], len(reader.pages)


# ----------------------------- OpenAI -----------------------------

def summarise(item, pdf_bytes):
    key = os.environ.get("OPENAI_API_KEY")
    if not key:
        raise RuntimeError("OPENAI_API_KEY secret is missing")

    details = (f"Ministry: {item['ministry']}\nDepartment: {item['department']}\n"
               f"Office: {item['office']}\nSubject: {item['subject']}\n"
               f"Issue date: {item['issue_date']}\nGazette ID: {item['gazette_id']}")

    text, pages = pdf_text(pdf_bytes)
    # Most gazettes have selectable text. Scanned ones don't - then we send the PDF itself.
    if len(text) >= 400:
        user_content = f"{details}\n\n--- NOTIFICATION TEXT ({pages} pages) ---\n{text}"
    elif len(pdf_bytes) < 20 * 1024 * 1024:
        user_content = [
            {"type": "text", "text": details + "\n\nThe notification is attached as a PDF."},
            {"type": "file", "file": {
                "filename": f"{item['gazette_id']}.pdf",
                "file_data": "data:application/pdf;base64," + base64.b64encode(pdf_bytes).decode(),
            }},
        ]
    else:
        raise RuntimeError("PDF has no readable text and is too large to send")

    r = requests.post(
        "https://api.openai.com/v1/chat/completions",
        headers={"Authorization": f"Bearer {key}"},
        json={
            "model": OPENAI_MODEL,
            "messages": [
                {"role": "system", "content": ANALYSIS_PROMPT},
                {"role": "user", "content": user_content},
            ],
            "max_tokens": 1200,
            "temperature": 0.2,
        },
        timeout=180,
    )
    if r.status_code != 200:
        raise RuntimeError(f"OpenAI error {r.status_code}: {r.text[:300]}")
    return r.json()["choices"][0]["message"]["content"].strip()


# ----------------------------- email -----------------------------

def send_email(subject, html_body, attachment=None):
    if DRY_RUN:
        log(f"DRY RUN - would send email: {subject}")
        return
    user = os.environ["SMTP_USER"]
    pwd = os.environ["SMTP_PASSWORD"]
    to = [a.strip() for a in os.environ.get("EMAIL_TO", user).split(",") if a.strip()]
    host = os.environ.get("SMTP_HOST") or "smtp.gmail.com"
    port = int(os.environ.get("SMTP_PORT") or 465)

    msg = MIMEMultipart()
    msg["Subject"] = subject
    msg["From"] = f"eGazette Tracker <{user}>"
    msg["To"] = ", ".join(to)
    msg.attach(MIMEText(html_body, "html", "utf-8"))
    if attachment:
        name, data = attachment
        part = MIMEApplication(data, _subtype="pdf")
        part.add_header("Content-Disposition", "attachment", filename=name)
        msg.attach(part)

    if port == 465:
        with smtplib.SMTP_SSL(host, port, timeout=60) as s:
            s.login(user, pwd)
            s.sendmail(user, to, msg.as_string())
    else:
        with smtplib.SMTP(host, port, timeout=60) as s:
            s.starttls()
            s.login(user, pwd)
            s.sendmail(user, to, msg.as_string())


def build_email(item, summary, note=""):
    e = lambda s: html.escape(s or "-")
    rows = [("Ministry", item["ministry"]), ("Department", item["department"]),
            ("Office", item["office"]), ("Subject", item["subject"]),
            ("Part / Section", item["part"]), ("Issue Date", item["issue_date"]),
            ("Publish Date", item["publish_date"]), ("Gazette ID", item["gazette_id"]),
            ("Matched on", item.get("matched", ""))]
    trs = "".join(
        f'<tr style="background:{"#f2f2f2" if i % 2 == 0 else "#fff"};">'
        f'<td style="padding:8px;font-weight:bold;width:140px;">{k}</td>'
        f'<td style="padding:8px;">{e(v)}</td></tr>'
        for i, (k, v) in enumerate(rows) if v)
    note_html = (f'<p style="color:#a94442;background:#fbeaea;padding:10px;">{e(note)}</p>'
                 if note else "")
    summary_html = (f'<h3 style="color:#1a3c6e;margin-top:20px;">AI Summary</h3>'
                    f'<div style="background:#f9f9f9;padding:15px;border-left:4px solid #1a3c6e;'
                    f'white-space:pre-wrap;font-family:Arial,sans-serif;">{e(summary)}</div>'
                    if summary else "")
    body = f"""<div style="font-family:Arial,sans-serif;max-width:760px;">
<h2 style="color:#1a3c6e;">eGazette Notification</h2>
<table style="border-collapse:collapse;width:100%;">{trs}</table>
{note_html}{summary_html}
<p style="margin-top:20px;"><a href="{html.escape(item['pdf_url'])}"
 style="background:#1a3c6e;color:#fff;padding:10px 20px;text-decoration:none;border-radius:4px;">View Original PDF</a></p>
<p style="color:#888;font-size:12px;">AI summaries can contain mistakes - check the PDF before relying on it.</p>
</div>"""
    subject = f"EGazette : {item['ministry'] or item['department']} : {item['subject']}"
    subject = re.sub(r"\s+", " ", subject)[:200]
    return subject, body


# ----------------------------- main -----------------------------

def process(session, item, state):
    gid = item["gazette_id"]
    attempts = state["attempts"].get(gid, 0) + 1
    log(f"Processing {gid} ({item['ministry']} | {item['subject'][:80]}) attempt {attempts}")

    pdf, summary, note = None, "", ""
    try:
        pdf = download_pdf(session, item)
        if not pdf:
            raise RuntimeError("PDF could not be downloaded")
        summary = summarise(item, pdf)
    except Exception as e:
        log(f"  problem: {e}")
        if attempts < MAX_ATTEMPTS:
            state["attempts"][gid] = attempts
            return False          # try again on the next run
        note = (f"The AI summary could not be produced after {attempts} tries ({e}). "
                "Please open the PDF directly.")

    subject, body = build_email(item, summary, note)
    attachment = None
    if pdf and len(pdf) <= ATTACH_PDF_MAX_MB * 1024 * 1024:
        attachment = (f"{gid}.pdf", pdf)
    send_email(subject, body, attachment)   # if this fails, the item is retried next run
    state["seen"][gid] = datetime.now(IST).isoformat(timespec="seconds")
    state["attempts"].pop(gid, None)
    log("  emailed")
    return True


def main():
    state = load_state()
    session = requests.Session()
    session.headers.update(HEADERS)

    try:
        rows = fetch_recent(session)
    except Exception as e:
        state["consecutive_failures"] += 1
        n = state["consecutive_failures"]
        log(f"FAILED to read eGazette ({n} in a row): {e}")
        if n == FAILURE_ALERT_AFTER or (n > FAILURE_ALERT_AFTER and n % 24 == 0):
            try:
                send_email(
                    "eGazette Tracker: cannot read the eGazette site",
                    f"<p>The tracker has failed {n} runs in a row (about {n * 15} minutes).</p>"
                    f"<p>Last error: {html.escape(str(e))}</p>"
                    "<p>It keeps retrying every 15 minutes and will catch up automatically "
                    "once the site is back. Nothing needs doing unless this continues for a day.</p>")
            except Exception as mail_err:
                log(f"Could not send alert email: {mail_err}")
        save_state(state)
        # exit 0 on purpose: the tracker sends its own alert after an hour,
        # instead of GitHub emailing you about every single failed run
        return 0

    if state["consecutive_failures"] >= FAILURE_ALERT_AFTER:
        try:
            send_email("eGazette Tracker: working again",
                       "<p>The eGazette site is readable again. Any notifications published "
                       "while it was down will be emailed now (if still in the recent list).</p>")
        except Exception:
            pass
    state["consecutive_failures"] = 0

    log(f"Found {len(rows)} gazettes in the recent uploads list")
    todo = []
    for row in rows:
        kw = matches_keywords(row["ministry"], row["department"], row["office"])
        if kw and row["gazette_id"] not in state["seen"]:
            row["matched"] = kw
            todo.append(row)
    log(f"{len(todo)} new gazettes match your ministries")

    exit_code = 0
    for item in todo[:MAX_ITEMS_PER_RUN]:
        try:
            process(session, item, state)
        except Exception:
            log("  ERROR:\n" + traceback.format_exc())
            exit_code = 1
        save_state(state)   # save after every item so nothing is lost
    if len(todo) > MAX_ITEMS_PER_RUN:
        log(f"{len(todo) - MAX_ITEMS_PER_RUN} more will be handled in the next run")
    save_state(state)
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
