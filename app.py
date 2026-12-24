"""Mail -> WhatsApp bot (free version).

Every few minutes it reads your new Gmail messages (read-only, full text).
- Important job updates (interview invites, shortlisting, offers, tests, rejections):
  you get a WhatsApp message right away: "Hi Ajit, you have a new email update ...".
- Anything with a date and time (interviews, tests, deadlines): you also get a
  reminder about 5 hours and 1 hour before.

Run:
    python app.py          # keep running on your own computer
    python app.py once     # one check, then exit (used by GitHub Actions)
    python app.py list     # show saved upcoming events
    python app.py test     # send a test WhatsApp message to check your setup
"""
import base64
import html
import json
import logging
import os
import re
import sqlite3
import sys
import time
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from zoneinfo import ZoneInfo

import requests
from dotenv import load_dotenv

load_dotenv()

IST = ZoneInfo("Asia/Kolkata")
SCOPES = ["https://www.googleapis.com/auth/gmail.readonly"]  # read-only: cannot send or delete mail

# How emails are read:  rules (free, private, basic)  |  gemini (free tier, more accurate)  |  claude (paid)
EXTRACTOR = os.getenv("EXTRACTOR", "rules").lower()
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite")  # check the current free model ID in Google AI Studio
CLAUDE_MODEL = os.getenv("CLAUDE_MODEL", "claude-sonnet-5-5")

POLL_MINUTES = int(os.getenv("POLL_MINUTES", "5"))
# Reminders are sent up to this many minutes EARLY, to cover GitHub's schedule delays.
MARGIN = timedelta(minutes=int(os.getenv("REMINDER_MARGIN_MIN", "0")))
DB_PATH = os.getenv("DB_PATH", "reminders.db")
STATE_KEY = os.getenv("STATE_KEY", "")  # encrypts the saved state when running on GitHub Actions
STATE_FILE = "state.enc"

WA_TOKEN = os.getenv("WHATSAPP_TOKEN", "")
WA_PHONE_ID = os.getenv("WHATSAPP_PHONE_NUMBER_ID", "")
MY_NUMBER = os.getenv("MY_WHATSAPP_NUMBER", "")  # country code + number, no "+", e.g. 91XXXXXXXXXX
TEMPLATE_NAME = os.getenv("TEMPLATE_NAME", "interview_reminder")  # leave empty to send plain text instead
TEMPLATE_LANG = os.getenv("TEMPLATE_LANG", "en")
UPDATE_TEMPLATE = os.getenv("UPDATE_TEMPLATE", "mail_update")  # leave empty to send plain text instead
MY_NAME = os.getenv("MY_NAME", "Ajit")
# Emails from these senders are ignored (comma separated), e.g. "linkedin.com,naukri.com"
IGNORE_SENDERS = [x.strip().lower() for x in os.getenv("IGNORE_SENDERS", "").split(",") if x.strip()]
MAX_UPDATES_PER_RUN = int(os.getenv("MAX_UPDATES_PER_RUN", "8"))  # protects you from a flood of messages

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("reminder")

db = None


def init_db():
    global db
    db = sqlite3.connect(DB_PATH)
    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS seen (id TEXT PRIMARY KEY);
        CREATE TABLE IF NOT EXISTS events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT, start_utc TEXT, link TEXT, subject TEXT,
            sent5 INTEGER DEFAULT 0, sent1 INTEGER DEFAULT 0,
            UNIQUE(title, start_utc)
        );
        """
    )


# ---- saved state for GitHub Actions (encrypted, because the repo is public) ----
def load_state():
    if STATE_KEY and os.path.exists(STATE_FILE):
        from cryptography.fernet import Fernet

        try:
            with open(STATE_FILE, "rb") as f, open(DB_PATH, "wb") as out:
                out.write(Fernet(STATE_KEY.encode()).decrypt(f.read()))
        except Exception:
            log.warning("Could not read saved state (wrong STATE_KEY or corrupt). Starting fresh.")


def save_state():
    if not STATE_KEY:
        log.warning("STATE_KEY not set: state will not be remembered between runs.")
        return
    from cryptography.fernet import Fernet

    db.commit()
    db.close()
    with open(DB_PATH, "rb") as f, open(STATE_FILE, "wb") as out:
        out.write(Fernet(STATE_KEY.encode()).encrypt(f.read()))


# ---------------------------------------------------------------- Gmail ----
def gmail_service():
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from google_auth_oauthlib.flow import InstalledAppFlow
    from googleapiclient.discovery import build

    creds = None
    if os.path.exists("token.json"):
        creds = Credentials.from_authorized_user_file("token.json", SCOPES)
    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        elif os.getenv("GITHUB_ACTIONS"):
            raise RuntimeError("Google login expired. Run the app on your computer, then update the GOOGLE_TOKEN_JSON secret.")
        else:
            flow = InstalledAppFlow.from_client_secrets_file("credentials.json", SCOPES)
            creds = flow.run_local_server(port=0)
        if not os.getenv("GITHUB_ACTIONS"):
            with open("token.json", "w") as f:
                f.write(creds.to_json())
    return build("gmail", "v1", credentials=creds)


def body_text(payload):
    def walk(p):
        out = []
        mime = p.get("mimeType", "")
        data = p.get("body", {}).get("data")
        if data and mime in ("text/plain", "text/html"):
            txt = base64.urlsafe_b64decode(data).decode("utf-8", "ignore")
            if mime == "text/html":
                txt = re.sub(r"<(script|style).*?</\1>", "", txt, flags=re.S | re.I)
                txt = html.unescape(re.sub(r"<[^>]+>", " ", txt))
            out.append((mime, txt))
        for sub in p.get("parts", []):
            out += walk(sub)
        return out

    parts = walk(payload)
    plain = [t for m, t in parts if m == "text/plain"]
    text = " ".join(plain) if plain else " ".join(t for _, t in parts)
    return re.sub(r"\s+", " ", text).strip()


# ------------------------------------------------------ finding events -----
# Cheap filter so we only look closely at emails that are likely relevant.
KEYWORDS = re.compile(
    r"interview|assessment|online test|coding test|hackerrank|codility|round|screening|"
    r"scheduled|schedule|meeting|webinar|deadline|due date|last date|slot|google meet|zoom|teams|"
    r"call at|invite",
    re.I,
)
LINK_RE = re.compile(r"https?://\S*(?:meet\.google|zoom\.us|teams\.microsoft|teams\.live|hackerrank|codility|webex)\S*", re.I)
# Emails that are probably a job update you want to hear about at once.
IMPORTANT = re.compile(
    r"shortlist|selected|congratulations|offer letter|job offer|interview|assessment|online test|coding test|"
    r"next round|next steps|regret to|unfortunately|not moving forward|not be moving|application (?:status|update|received)|"
    r"hackerrank|codility",
    re.I,
)

SYSTEM_PROMPT = """You read one email for a job seeker in India (IST, UTC+05:30).
Return ONLY JSON in this shape:
{"important":true,"summary":"one short sentence, max 25 words, saying what the email is about",
 "events":[{"title":"short title","start":"YYYY-MM-DDTHH:MM:SS+HH:MM","link":"meeting/test URL or null"}]}

"important" is true for job-related emails the person would want to know about at once: interview or test
invites, shortlisting, selection or rejection, offers, application status changes, deadlines.
It is false for newsletters, job-alert lists, promotions, receipts and routine notifications.

"events" lists only things with a specific date AND time the person must attend or meet:
interviews, online tests or assessments, scheduled calls, and deadlines that have a time.
Use the timezone written in the email and give the correct UTC offset in "start".
If the email gives a time with no timezone, assume IST (+05:30).
Resolve words like "tomorrow" using the email date given to you.
If there is no such event, use an empty list."""


def build_prompt(subject, sender, date_hdr, body):
    return f"Email date: {date_hdr}\nFrom: {sender}\nSubject: {subject}\n\n{body[:6000]}"


def parse_analysis_json(txt):
    txt = re.sub(r"^```(?:json)?|```$", "", txt.strip(), flags=re.M).strip()
    try:
        d = json.loads(txt)
    except Exception:
        log.warning("Could not parse model output: %s", txt[:200])
        return {"important": False, "summary": "", "events": []}
    return {
        "important": bool(d.get("important")),
        "summary": str(d.get("summary") or ""),
        "events": d.get("events") or [],
    }


def extract_rules(subject, date_hdr, body):
    """Free, private, no AI: finds dates with times in sentences that mention interviews, tests, etc."""
    from dateparser.search import search_dates

    try:
        base = parsedate_to_datetime(date_hdr).astimezone(IST).replace(tzinfo=None)
    except Exception:
        base = datetime.now(IST).replace(tzinfo=None)
    settings = {
        "PREFER_DATES_FROM": "future",
        "RELATIVE_BASE": base,
        "TIMEZONE": "Asia/Kolkata",
        "RETURN_AS_TIMEZONE_AWARE": True,
    }
    link = LINK_RE.search(body)
    events, seen_starts = [], set()
    for sentence in re.split(r"(?<=[.!?])\s+", subject + ". " + body[:4000]):
        if not KEYWORDS.search(sentence):
            continue
        if not re.search(r"\d{1,2}[:.]\d{2}|\b\d{1,2}\s?(am|pm)\b", sentence, re.I):
            continue  # needs a clock time
        # The date library reads "IST" as Israel time and "BST" as Bangladesh time, so spell out the offsets.
        sentence = re.sub(r"\bIST\b", "+0530", sentence)
        sentence = re.sub(r"\bBST\b", "+0100", sentence)
        for _, dt in search_dates(sentence, settings=settings) or []:
            if (dt.hour or dt.minute) and dt.isoformat() not in seen_starts:
                seen_starts.add(dt.isoformat())
                events.append({"title": subject[:100], "start": dt.isoformat(), "link": link.group(0) if link else None})
    return events


def analyze_rules(subject, sender, date_hdr, body):
    events = extract_rules(subject, date_hdr, body)
    important = bool(IMPORTANT.search(subject + " " + body[:1500])) or bool(events)
    return {"important": important, "summary": f"{subject}. {body[:120]}", "events": events}


def analyze_gemini(subject, sender, date_hdr, body):
    r = requests.post(
        f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent",
        headers={"x-goog-api-key": os.environ["GEMINI_API_KEY"], "Content-Type": "application/json"},
        json={
            "systemInstruction": {"parts": [{"text": SYSTEM_PROMPT}]},
            "contents": [{"role": "user", "parts": [{"text": build_prompt(subject, sender, date_hdr, body)}]}],
            "generationConfig": {"responseMimeType": "application/json", "maxOutputTokens": 700},
        },
        timeout=60,
    )
    r.raise_for_status()
    return parse_analysis_json(r.json()["candidates"][0]["content"]["parts"][0]["text"])


def analyze_claude(subject, sender, date_hdr, body):
    import anthropic  # paid option: pip install anthropic

    resp = anthropic.Anthropic().messages.create(
        model=CLAUDE_MODEL,
        max_tokens=700,
        system=SYSTEM_PROMPT,
        messages=[{"role": "user", "content": build_prompt(subject, sender, date_hdr, body)}],
    )
    return parse_analysis_json(resp.content[0].text)


def analyze_email(subject, sender, date_hdr, body):
    if EXTRACTOR == "gemini":
        return analyze_gemini(subject, sender, date_hdr, body)
    if EXTRACTOR == "claude":
        return analyze_claude(subject, sender, date_hdr, body)
    return analyze_rules(subject, sender, date_hdr, body)


def save_event(ev, subject):
    """Saves a future event for reminders. Returns (start_utc, link) or None."""
    try:
        start = datetime.fromisoformat(ev["start"])
    except Exception:
        return None
    if start.tzinfo is None:
        start = start.replace(tzinfo=IST)
    start_utc = start.astimezone(timezone.utc)
    if start_utc <= datetime.now(timezone.utc):
        return None  # already in the past
    cur = db.execute(
        "INSERT OR IGNORE INTO events (title, start_utc, link, subject) VALUES (?,?,?,?)",
        ((ev.get("title") or subject)[:120], start_utc.isoformat(), ev.get("link"), subject[:200]),
    )
    db.commit()
    if cur.rowcount:
        log.info("Saved event: %s at %s IST", ev.get("title"), start_utc.astimezone(IST).strftime("%d %b %I:%M %p"))
    return start_utc, ev.get("link")


def poll(svc):
    first_run = db.execute("SELECT COUNT(*) FROM seen").fetchone()[0] == 0
    if first_run:
        log.info("First run: saving existing emails quietly, no update messages for old mail.")
    sent = 0
    res = svc.users().messages().list(
        userId="me", q="newer_than:3d -category:promotions", maxResults=50
    ).execute()
    for m in reversed(res.get("messages", [])):  # oldest first
        if db.execute("SELECT 1 FROM seen WHERE id=?", (m["id"],)).fetchone():
            continue
        try:
            full = svc.users().messages().get(userId="me", id=m["id"], format="full").execute()
            h = {x["name"].lower(): x["value"] for x in full["payload"].get("headers", [])}
            subject, sender, date_hdr = h.get("subject", ""), h.get("from", ""), h.get("date", "")
            body = body_text(full["payload"])
            blob = subject + " " + body[:3000]
            ignored = any(x in sender.lower() for x in IGNORE_SENDERS)
            if not ignored and (KEYWORDS.search(blob) or IMPORTANT.search(blob)):
                a = analyze_email(subject, sender, date_hdr, body)
                upcoming = sorted(x for x in (save_event(ev, subject) for ev in a["events"]) if x)
                if a["important"] and not first_run:
                    if sent >= MAX_UPDATES_PER_RUN:
                        continue  # leave it for the next run
                    if not send_update(sender, a["summary"] or subject, upcoming):
                        continue  # WhatsApp failed: try again on the next run
                    sent += 1
            db.execute("INSERT INTO seen VALUES (?)", (m["id"],))
            db.commit()
        except Exception:
            log.exception("Skipping one email, will retry on the next check")


# ------------------------------------------------------------ WhatsApp -----
def wa_post(payload):
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if not (token and chat_id):
        log.info("[DRY RUN] Telegram: %s", json.dumps(payload)[:300])
        return True
    tpl = payload.get("template", {})
    name = tpl.get("name", "")
    params = []
    for comp in tpl.get("components", []):
        for param in comp.get("parameters", []):
            if param.get("text"):
                params.append(param["text"])
    if name == "hello_world" and not params:
        text = "Mail Reminder bot is connected and ready."
    else:
        text = chr(10).join(params) if params else (name or "New update")
    r = requests.post(
        f"https://api.telegram.org/bot{token}/sendMessage",
        json={"chat_id": chat_id, "text": text, "disable_web_page_preview": False},
        timeout=20,
    )
    if r.status_code != 200:
        log.error("Telegram text failed: %s %s", r.status_code, r.text[:300])
        return False

    try:
        import asyncio, io, re as _re, shutil, subprocess, tempfile
        from datetime import datetime

        raw_blob = " ".join(params) if params else text
        low = raw_blob.lower()
        time_match = _re.search(r"\b\d{1,2}(?::\d{2})?\s*(?:am|pm|AM|PM)\b", raw_blob)
        when_txt = f"{time_match.group(0)} కి" if time_match else f"{datetime.now().strftime('%I:%M %p')} టైమ్ కి"

        if "exam" in low or "test" in low or "assessment" in low:
            voice_text = f"అరే బాబు అజిత్తూ, నీకు మెయిల్ వచ్చిందిరా! ఏదో ఎగ్జామ్ రాయాలంట, {when_txt}. టైమ్ చూసుకొని లాప్‌టాప్ ముందు సెట్ అయిపో!"
        elif "interview" in low:
            voice_text = f"ఒరేయ్ అజిత్, ఇంటర్వ్యూ మెయిల్ వచ్చిందిరా! {when_txt} సెట్ అయిపో, కూల్ గా కొట్టేయ్."
        elif "meeting" in low or "call" in low:
            voice_text = f"బాస్ అజిత్, మీటింగ్ మెయిల్ పడింది. {when_txt} జాయిన్ అయిపో, మర్చిపోకు."
        else:
            clean_hint = _re.sub(r"\s+", " ", (params[0] if params else text)).strip()[:60]
            voice_text = f"అరే బాబు అజిత్తూ, నీకు మెయిల్ వచ్చిందిరా! {clean_hint} గురించి అంట, {when_txt} ఒక లుక్ వేసేయ్."

        audio_bytes = b""
        try:
            import edge_tts
            async def _synth():
                communicate = edge_tts.Communicate(voice_text, "te-IN-MohanNeural", rate="+22%")
                out = bytearray()
                async for chunk in communicate.stream():
                    if chunk["type"] == "audio":
                        out.extend(chunk["data"])
                return bytes(out)
            audio_bytes = asyncio.run(_synth())
        except Exception as e_edge:
            log.warning("edge-tts failed, falling back to gTTS: %s", e_edge)
            from gtts import gTTS
            buf = io.BytesIO()
            gTTS(text=voice_text, lang="te", slow=False).write_to_fp(buf)
            audio_bytes = buf.getvalue()

        if not audio_bytes:
            log.warning("Voice synthesis returned empty audio")
            return True

        sent_voice = False
        if shutil.which("ffmpeg"):
            with tempfile.TemporaryDirectory() as td:
                inp = Path(td) / "in.mp3"
                ogg = Path(td) / "out.ogg"
                inp.write_bytes(audio_bytes)
                conv = subprocess.run(
                    [
                        "ffmpeg", "-y", "-i", str(inp),
                        "-filter:a", "atempo=1.08",
                        "-c:a", "libopus", "-b:a", "48k",
                        str(ogg),
                    ],
                    capture_output=True, text=True,
                )
                if conv.returncode == 0 and ogg.exists():
                    vr = requests.post(
                        f"https://api.telegram.org/bot{token}/sendVoice",
                        data={"chat_id": chat_id},
                        files={"voice": ("alert.ogg", ogg.read_bytes(), "audio/ogg")},
                        timeout=25,
                    )
                    if vr.status_code == 200:
                        sent_voice = True
                    else:
                        log.warning("sendVoice(ogg) failed: %s %s", vr.status_code, vr.text[:200])
                else:
                    log.warning("ffmpeg opus failed: %s", (conv.stderr or "")[-200:])

        if not sent_voice:
            ar = requests.post(
                f"https://api.telegram.org/bot{token}/sendAudio",
                data={"chat_id": chat_id, "title": "Mail Alert"},
                files={"audio": ("alert.mp3", io.BytesIO(audio_bytes), "audio/mpeg")},
                timeout=25,
            )
            if ar.status_code != 200:
                log.warning("sendAudio fallback failed: %s %s", ar.status_code, ar.text[:200])
    except Exception as e:
        log.warning("Voice send failed: %s", e)
    return True

def wa_clean(text, limit=200):
    """WhatsApp template values cannot be empty or contain line breaks."""
    text = re.sub(r"\s+", " ", str(text)).strip()
    return text[:limit] or "-"


def send_template(name, params):
    return wa_post({
        "type": "template",
        "template": {
            "name": name,
            "language": {"code": TEMPLATE_LANG},
            "components": [{"type": "body", "parameters": [{"type": "text", "text": wa_clean(p)} for p in params]}],
        },
    })


def send_reminder(title, start_utc, link, when):
    when_ist = start_utc.astimezone(IST).strftime("%a %d %b, %I:%M %p")
    link = link or "No link in the email"
    if TEMPLATE_NAME:
        return send_template(TEMPLATE_NAME, [title, when_ist, when, link])
    # Plain text only works if you messaged the bot number in the last 24 hours.
    return wa_post({"type": "text", "text": {"body": f"Reminder: {title} is at {when_ist} IST ({when}). Link: {link}"}})


def send_update(sender, summary, upcoming):
    name = sender.split("<")[0].strip().strip('"') or sender
    if upcoming:
        start_utc, link = upcoming[0]
        extra = f"Date: {start_utc.astimezone(IST).strftime('%a %d %b, %I:%M %p')} IST. Link: {link or 'none'}."
    else:
        extra = "No date or time found."
    if UPDATE_TEMPLATE:
        return send_template(UPDATE_TEMPLATE, [MY_NAME, summary, name, extra])
    return wa_post({"type": "text", "text": {"body": f"Hi {MY_NAME}, you have a new email update: {summary} (from {name}). {extra}"}})


def check_reminders():
    now = datetime.now(timezone.utc)
    t1, t5 = timedelta(hours=1) + MARGIN, timedelta(hours=5) + MARGIN
    for id_, title, start, link, s5, s1 in db.execute(
        "SELECT id, title, start_utc, link, sent5, sent1 FROM events"
    ).fetchall():
        start = datetime.fromisoformat(start)
        left = start - now
        if left <= timedelta(0):
            continue
        if left <= t1 and not s1:
            if send_reminder(title, start, link, "in about 1 hour"):
                db.execute("UPDATE events SET sent5=1, sent1=1 WHERE id=?", (id_,))
        elif t1 < left <= t5 and not s5:
            if send_reminder(title, start, link, "in about 5 hours"):
                db.execute("UPDATE events SET sent5=1 WHERE id=?", (id_,))
        db.commit()


# ---------------------------------------------------------------- main -----
def list_events():
    now = datetime.now(timezone.utc).isoformat()
    for title, start, s5, s1 in db.execute(
        "SELECT title, start_utc, sent5, sent1 FROM events WHERE start_utc > ? ORDER BY start_utc", (now,)
    ):
        t = datetime.fromisoformat(start).astimezone(IST).strftime("%a %d %b, %I:%M %p IST")
        print(f"{t}  |  {title}  |  5h sent: {bool(s5)}  1h sent: {bool(s1)}")


def run_once():
    load_state()
    init_db()
    try:
        poll(gmail_service())
        check_reminders()
    finally:
        save_state()


def run_forever():
    init_db()
    svc = gmail_service()
    log.info("Bot started (extractor: %s). Checking Gmail every %d minutes.", EXTRACTOR, POLL_MINUTES)
    last_poll = 0
    while True:
        if time.time() - last_poll > POLL_MINUTES * 60:
            try:
                poll(svc)
            except Exception:
                log.exception("Gmail check failed")
            last_poll = time.time()
        try:
            check_reminders()
        except Exception:
            log.exception("Reminder check failed")
        time.sleep(30)


if __name__ == "__main__":
    mode = sys.argv[1].lower() if len(sys.argv) > 1 else ""
    if mode == "test":
        ok = wa_post({
            "template": {
                "name": "mail_alert",
                "components": [{
                    "type": "body",
                    "parameters": [
                        {"type": "text", "text": "Test Mail Alert: Interview at 3:00 PM"},
                        {"type": "text", "text": "Local voice & text check"}
                    ]
                }]
            }
        })
        print("Sent!" if ok else "Failed!")
        sys.exit(0 if ok else 1)

    if mode == "once":
        load_state()
        init_db()
        try:
            poll(gmail_service())
            check_reminders()
        finally:
            save_state()
        sys.exit(0)

    if mode == "watch30":
        import subprocess, time
        log.info("Starting 30s local mail watcher (Ctrl+C to stop)...")
        while True:
            try:
                subprocess.run([sys.executable, __file__, "once"], check=False)
            except KeyboardInterrupt:
                break
            time.sleep(30)
        sys.exit(0)
