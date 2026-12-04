"""
Licensed access to Pricedge.

People request access (email, name, company, password, and they accept the
privacy notice and licence terms). An admin approves them with a licence end
date. Approved people sign in with email + password; a device the account
hasn't used before needs a 6-digit code sent by email (when email is set up).
At most MAX_DEVICES devices stay signed in per account: signing in on another
one signs out the oldest. Admins are the addresses in ADMIN_EMAILS: always
approved, never expiring, and they can't be changed from the admin page.
The dashboard API key (X-API-Key) keeps working for the owner's scripts.

Usage insights: per person only page/export counts per month and the security
log (sign-ins, device type, first part of the network address). Which brands,
models and searches people look at is stored only as totals, with no user id.
Logs older than 12 months are deleted.

Environment (Railway):
  ADMIN_EMAILS   comma-separated admin addresses (the owner)
  SMTP_HOST, SMTP_PORT (587), SMTP_USER, SMTP_PASS, MAIL_FROM
                 enables new-device codes and request/approval emails
                 (Gmail: smtp.gmail.com, 587, an App Password as SMTP_PASS)
  SITE_URL       link used in emails (default https://pricedge.com)
"""
import hashlib
import os
import re
import secrets
import smtplib
import threading
import time
from datetime import datetime, timedelta
from email.message import EmailMessage
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy import func
from sqlalchemy.orm import Session

from database import (DeviceCode, Feedback, KnownDevice, LoginEvent, MarketCount, SessionLocal,
                      UsageCount, User, UserSession, get_db)

router = APIRouter(prefix="/api")

ADMIN_EMAILS = {e.strip().lower() for e in os.getenv("ADMIN_EMAILS", "").split(",") if e.strip()}
SMTP_HOST = os.getenv("SMTP_HOST", "").strip()
SMTP_PORT = int(os.getenv("SMTP_PORT", "587") or 587)
SMTP_USER = os.getenv("SMTP_USER", "").strip()
SMTP_PASS = os.getenv("SMTP_PASS", "")
MAIL_FROM = os.getenv("MAIL_FROM", SMTP_USER).strip()
SITE_URL = os.getenv("SITE_URL", "https://pricedge.com").rstrip("/")
BREVO_API_KEY = os.getenv("BREVO_API_KEY", "").strip()   # web email service, for hosts that block SMTP
EMAIL_ENABLED = bool((SMTP_HOST or BREVO_API_KEY) and MAIL_FROM)

TERMS_VERSION = "2026-12-03"
SESSION_DAYS = 30
MAX_DEVICES = 2
CODE_MINUTES = 10
CODE_MAX_ATTEMPTS = 5
LOGIN_FAILS_PER_15_MIN = 8
KEEP_MONTHS = 12
EMAIL_RE = re.compile(r"^[^@\s]{1,64}@[^@\s]{1,190}\.[A-Za-z]{2,24}$")

if not ADMIN_EMAILS:
    print("⚠ ADMIN_EMAILS is not set: only the access key can approve requests.", flush=True)


# ── small helpers ─────────────────────────────────────────────────────────
def _h(s: str) -> str:
    return hashlib.sha256(s.encode()).hexdigest()


def hash_password(pw: str) -> str:
    salt = secrets.token_bytes(16)
    d = hashlib.scrypt(pw.encode(), salt=salt, n=2 ** 14, r=8, p=1, dklen=32)
    return f"scrypt$16384$8$1${salt.hex()}${d.hex()}"


def check_password(pw: str, stored: Optional[str]) -> bool:
    try:
        _, n, r, p, salt, want = (stored or "").split("$")
        d = hashlib.scrypt(pw.encode(), salt=bytes.fromhex(salt), n=int(n), r=int(r), p=int(p), dklen=32)
        return secrets.compare_digest(d.hex(), want)
    except Exception:
        return False


def _pw_problem(pw: str) -> Optional[str]:
    if len(pw or "") < 8:
        return "Use at least 8 characters for the password."
    if len(pw) > 200:
        return "That password is too long."
    return None


def _device_label(ua: str) -> str:
    ua = ua or ""
    br = ("Edge" if "Edg/" in ua else "Opera" if "OPR/" in ua else "Chrome" if "Chrome/" in ua
          else "Firefox" if "Firefox/" in ua else "Safari" if "Safari/" in ua else "Browser")
    os_ = ("iPhone" if "iPhone" in ua else "iPad" if "iPad" in ua else "Android" if "Android" in ua
           else "Windows" if "Windows" in ua else "Mac" if "Mac OS" in ua else "Linux" if "Linux" in ua else "")
    return f"{br} on {os_}" if os_ else br


def _ip_prefix(request: Request) -> str:
    ip = (request.headers.get("X-Forwarded-For", "").split(",")[0].strip()
          or (request.client.host if request.client else ""))
    if ":" in ip:                                   # IPv6: keep the first 3 groups
        return ":".join(ip.split(":")[:3]) + "::"
    parts = ip.split(".")
    return ".".join(parts[:3]) + ".x" if len(parts) == 4 else ""


def _month(dt: Optional[datetime] = None) -> str:
    return (dt or datetime.utcnow()).strftime("%Y-%m")


def _licence_ok(u: User) -> bool:
    if u.role == "admin" or u.email in ADMIN_EMAILS:
        return True
    return not u.licence_until or u.licence_until >= datetime.utcnow()


def _user_json(u: User, db: Optional[Session] = None) -> dict:
    out = {"id": u.id, "email": u.email, "name": u.name, "company": u.company,
           "status": u.status, "role": u.role, "fixed_admin": u.email in ADMIN_EMAILS,
           "licence_until": u.licence_until.date().isoformat() if u.licence_until else None,
           "licence_ok": _licence_ok(u),
           "created_at": u.created_at.isoformat() if u.created_at else None,
           "last_login": u.last_login.isoformat() if u.last_login else None,
           "last_active": u.last_active.isoformat() if u.last_active else None,
           "decided_at": u.decided_at.isoformat() if u.decided_at else None,
           "decided_by": u.decided_by}
    return out


# ── sessions (short in-memory cache so every API call isn't a DB hit) ─────
_CACHE: dict = {}          # token_hash -> (expires_ts, user_id, ok, role, email)
_CACHE_TTL = 60
_LAST_SEEN: dict = {}      # session id -> ts of the last "last seen" write


def clear_cache():
    _CACHE.clear()


def bearer(request: Request) -> Optional[str]:
    a = request.headers.get("Authorization", "")
    return a[7:].strip() if a.lower().startswith("bearer ") else None


def session_user(token: Optional[str]):
    """(user_id, allowed, role, email) for a live session token, else None.
    allowed = approved and licence not ended."""
    if not token:
        return None
    th = _h(token)
    hit = _CACHE.get(th)
    now = time.time()
    if hit and hit[0] > now:
        return hit[1:]
    db = SessionLocal()
    try:
        s = db.query(UserSession).filter(UserSession.token_hash == th).first()
        if not s or s.expires_at < datetime.utcnow():
            _CACHE.pop(th, None)
            return None
        u = db.query(User).filter(User.id == s.user_id).first()
        if not u:
            return None
        ok = u.status == "approved" and _licence_ok(u)
        # "last active", written at most every 10 minutes per device
        if now - _LAST_SEEN.get(s.id, 0) > 600:
            s.last_seen = u.last_active = datetime.utcnow()
            db.commit()
            _LAST_SEEN[s.id] = now
        _CACHE[th] = (now + _CACHE_TTL, u.id, ok, u.role, u.email)
        return (u.id, ok, u.role, u.email)
    finally:
        db.close()


def _open_session(db: Session, u: User, device_id: str, request: Request, new_device: bool) -> str:
    """Sign this device in; keep at most MAX_DEVICES devices signed in."""
    db.query(UserSession).filter(UserSession.user_id == u.id, UserSession.device_id == device_id).delete()
    others = (db.query(UserSession).filter(UserSession.user_id == u.id)
              .order_by(UserSession.last_seen.desc()).all())
    for old in others[MAX_DEVICES - 1:]:            # the oldest ones beyond the limit
        db.delete(old)
    token = secrets.token_urlsafe(32)
    label, ipp = _device_label(request.headers.get("User-Agent", "")), _ip_prefix(request)
    db.add(UserSession(token_hash=_h(token), user_id=u.id, device_id=device_id, device_label=label,
                       ip_prefix=ipp, expires_at=datetime.utcnow() + timedelta(days=SESSION_DAYS)))
    db.add(LoginEvent(user_id=u.id, device_label=label, ip_prefix=ipp, new_device=new_device))
    u.last_login = u.last_active = datetime.utcnow()
    db.commit()
    clear_cache()
    return token


# ── email ─────────────────────────────────────────────────────────────────
def _ipv4(host: str, port: int) -> str:
    """The host's IPv4 address: Railway can't reach Gmail over IPv6 ("Network is unreachable")."""
    import socket
    for fam, _, _, _, addr in socket.getaddrinfo(host, port, socket.AF_INET, socket.SOCK_STREAM):
        return addr[0]
    return host


class _SMTP4(smtplib.SMTP):
    """SMTP that connects over IPv4 but keeps the real host name for TLS checks."""
    def _get_socket(self, host, port, timeout):
        import socket
        return socket.create_connection((_ipv4(host, port), port), timeout, self.source_address)


class _SMTP4_SSL(smtplib.SMTP_SSL):
    def _get_socket(self, host, port, timeout):
        import socket
        raw = socket.create_connection((_ipv4(host, port), port), timeout, self.source_address)
        return self.context.wrap_socket(raw, server_hostname=host)


def _send_brevo(to: str, subject: str, body: str):
    """Brevo's web API (HTTPS), for when SMTP is blocked. MAIL_FROM must be a sender verified in Brevo."""
    import json as _json
    import urllib.error
    import urllib.request
    from email.utils import parseaddr
    name, addr = parseaddr(MAIL_FROM)
    data = _json.dumps({"sender": {"email": addr, "name": name or "Pricedge"}, "to": [{"email": to}],
                        "subject": subject, "textContent": body}).encode()
    req = urllib.request.Request("https://api.brevo.com/v3/smtp/email", data=data, method="POST",
                                 headers={"api-key": BREVO_API_KEY, "Content-Type": "application/json",
                                          "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            if r.status >= 300:
                raise RuntimeError(f"Brevo answered {r.status}")
    except urllib.error.HTTPError as e:   # Brevo says why in the body (bad key, sender not allowed, account not active...)
        try:
            why = e.read().decode("utf-8", "replace")[:400]
        except Exception:
            why = ""
        raise RuntimeError(f"Brevo answered {e.code}: {why}")


_MAIL_LAST = {"ok_at": None, "error": None, "error_at": None}


def _send(to: str, subject: str, body: str):
    try:
        _send_now(to, subject, body)
        _MAIL_LAST["ok_at"] = datetime.utcnow().isoformat(timespec="seconds")
    except Exception as e:
        _MAIL_LAST["error"] = str(e)[:500]
        _MAIL_LAST["error_at"] = datetime.utcnow().isoformat(timespec="seconds")
        raise


def _send_now(to: str, subject: str, body: str):
    if not EMAIL_ENABLED:
        raise RuntimeError("email is not configured")
    if BREVO_API_KEY:
        return _send_brevo(to, subject, body)
    msg = EmailMessage()
    msg["From"], msg["To"], msg["Subject"] = MAIL_FROM, to, subject
    msg.set_content(body)
    if SMTP_PORT == 465:
        with _SMTP4_SSL(SMTP_HOST, SMTP_PORT, timeout=20) as s:
            if SMTP_USER:
                s.login(SMTP_USER, SMTP_PASS)
            s.send_message(msg)
        return
    with _SMTP4(SMTP_HOST, SMTP_PORT, timeout=20) as s:
        s.ehlo()
        if s.has_extn("starttls"):
            s.starttls()
            s.ehlo()
        if SMTP_USER:
            s.login(SMTP_USER, SMTP_PASS)
        s.send_message(msg)


def _send_later(to: str, subject: str, body: str):
    if not EMAIL_ENABLED:
        return

    def go():
        try:
            _send(to, subject, body)
        except Exception as e:
            print(f"⚠ email to {to} failed: {e}", flush=True)
    threading.Thread(target=go, daemon=True).start()


# ── schemas ───────────────────────────────────────────────────────────────
class RequestIn(BaseModel):
    email: str
    name: str = ""
    company: str = ""
    password: str
    consent: bool = False


class LoginIn(BaseModel):
    email: str
    password: str
    device_id: str
    code: str = ""


class PasswordIn(BaseModel):
    old: str
    new: str


class DecisionIn(BaseModel):
    action: str            # approve | deny | disable | enable | extend | reset_password | signout | make_admin | make_user | delete
    until: str = ""        # licence end date YYYY-MM-DD ("" = no end date)
    password: str = ""     # for reset_password


class TrackIn(BaseModel):
    events: list[dict]     # [{kind, key}]


class FeedbackIn(BaseModel):
    page: str = ""
    vote: int = 0
    text: str = ""


# ── public endpoints ──────────────────────────────────────────────────────
@router.get("/auth/config")
def auth_config():
    return {"email_enabled": EMAIL_ENABLED, "max_devices": MAX_DEVICES, "terms_version": TERMS_VERSION}


@router.post("/auth/request")
def auth_request(body: RequestIn, db: Session = Depends(get_db)):
    email = body.email.strip().lower()
    if not EMAIL_RE.match(email):
        raise HTTPException(400, "That doesn't look like an email address.")
    if not body.consent:
        raise HTTPException(400, "Please accept the privacy notice and licence terms.")
    p = _pw_problem(body.password)
    if p:
        raise HTTPException(400, p)
    u = db.query(User).filter(User.email == email).first()
    if u and u.status in ("approved", "disabled"):
        raise HTTPException(409, "This email already has an account. Sign in instead.")
    if u and u.status == "denied":
        raise HTTPException(403, "This request was declined. Contact the Pricedge owner.")
    new = u is None
    if new:
        u = User(email=email, status="pending", role="user")
        db.add(u)
    u.name, u.company = body.name.strip()[:120] or None, body.company.strip()[:120] or None
    u.pw_hash = hash_password(body.password)
    u.consent_at, u.consent_version = datetime.utcnow(), TERMS_VERSION
    if email in ADMIN_EMAILS:
        u.role, u.status = "admin", "approved"
    db.commit()
    if u.status == "pending" and new:
        for a in ADMIN_EMAILS:
            _send_later(a, "Pricedge: new access request",
                        f"{u.name or u.email} ({u.email}, {u.company or 'no company given'}) asked for access.\n\n"
                        f"Approve or decline it on the Access page: {SITE_URL}/#access")
    return {"status": u.status}


@router.post("/auth/login")
def auth_login(body: LoginIn, request: Request, db: Session = Depends(get_db)):
    email = body.email.strip().lower()
    device_id = re.sub(r"[^\w-]", "", body.device_id or "")[:64]
    if len(device_id) < 8:
        raise HTTPException(400, "Missing device id. Reload the page and try again.")
    u = db.query(User).filter(User.email == email).first()
    since = datetime.utcnow() - timedelta(minutes=15)
    if u:
        fails = (db.query(LoginEvent).filter(LoginEvent.user_id == u.id, LoginEvent.at > since,
                                             LoginEvent.device_label == "FAILED").count())
        if fails >= LOGIN_FAILS_PER_15_MIN:
            raise HTTPException(429, "Too many wrong tries. Wait 15 minutes and try again.")
    if not u or not check_password(body.password, u.pw_hash):
        if u:
            db.add(LoginEvent(user_id=u.id, device_label="FAILED", ip_prefix=_ip_prefix(request)))
            db.commit()
        raise HTTPException(401, "Email or password is not right.")
    if u.email in ADMIN_EMAILS and (u.role != "admin" or u.status != "approved"):
        u.role, u.status = "admin", "approved"
        db.commit()
    if u.status == "pending":
        raise HTTPException(403, "Your request is still being reviewed. You'll get an email when your access is ready.")
    if u.status in ("denied", "disabled"):
        raise HTTPException(403, "This account is not active. Contact the Pricedge owner.")
    if not _licence_ok(u):
        raise HTTPException(403, f"Your licence ended on {u.licence_until:%d %b %Y}. Contact the Pricedge owner.")
    known = db.query(KnownDevice).filter(KnownDevice.user_id == u.id, KnownDevice.device_id == device_id).first()
    if not known and EMAIL_ENABLED:
        code = re.sub(r"\D", "", body.code or "")
        if not code:
            recent = db.query(DeviceCode).filter(DeviceCode.user_id == u.id, DeviceCode.created_at > since).count()
            if recent >= 3:
                raise HTTPException(429, "Too many codes requested. Try again in 15 minutes.")
            c = f"{secrets.randbelow(1_000_000):06d}"
            rec = DeviceCode(user_id=u.id, device_id=device_id, code_hash=_h(f"{u.id}:{device_id}:{c}"),
                             expires_at=datetime.utcnow() + timedelta(minutes=CODE_MINUTES))
            db.add(rec)
            db.commit()
            try:
                _send(u.email, f"Your Pricedge code: {c}",
                      f"Someone (hopefully you) is signing in to Pricedge on a new device: "
                      f"{_device_label(request.headers.get('User-Agent', ''))}.\n\n"
                      f"Your code is {c}. It works once, for {CODE_MINUTES} minutes.\n\n"
                      "If this wasn't you, change your password and tell the Pricedge owner.")
            except Exception as e:
                print(f"⚠ device code email to {u.email} failed: {e}", flush=True)
                # the email couldn't leave: the code waits on the admins' Access page instead
                rec.shown_code = c
                db.commit()
                return {"need_code": True, "minutes": CODE_MINUTES, "via": "owner"}
            return {"need_code": True, "minutes": CODE_MINUTES}
        rec = (db.query(DeviceCode).filter(DeviceCode.user_id == u.id, DeviceCode.device_id == device_id,
                                           DeviceCode.used == False)  # noqa: E712
               .order_by(DeviceCode.created_at.desc()).first())
        if not rec or rec.expires_at < datetime.utcnow():
            raise HTTPException(401, "That code has expired. Sign in again to get a new one.")
        if rec.attempts >= CODE_MAX_ATTEMPTS:
            raise HTTPException(429, "Too many wrong tries. Sign in again to get a new code.")
        if not secrets.compare_digest(rec.code_hash, _h(f"{u.id}:{device_id}:{code}")):
            rec.attempts += 1
            db.commit()
            raise HTTPException(401, "That code isn't right. Check the email and try again.")
        rec.used = True
        rec.shown_code = None
    new_device = not known
    if not known:
        db.add(KnownDevice(user_id=u.id, device_id=device_id,
                           device_label=_device_label(request.headers.get("User-Agent", ""))))
    token = _open_session(db, u, device_id, request, new_device)
    return {"token": token, "user": _user_json(u)}


@router.get("/auth/me")
def auth_me(request: Request, db: Session = Depends(get_db)):
    su = session_user(bearer(request))
    if not su:
        raise HTTPException(401, "Not signed in")
    u = db.query(User).filter(User.id == su[0]).first()
    out = _user_json(u)
    out["devices"] = [{"label": s.device_label, "last_seen": s.last_seen.isoformat() if s.last_seen else None,
                       "this": s.token_hash == _h(bearer(request) or "")}
                      for s in db.query(UserSession).filter(UserSession.user_id == u.id).all()]
    return out


@router.post("/auth/logout")
def auth_logout(request: Request, db: Session = Depends(get_db)):
    t = bearer(request)
    if t:
        db.query(UserSession).filter(UserSession.token_hash == _h(t)).delete()
        db.commit()
        _CACHE.pop(_h(t), None)
    return {"ok": True}


@router.post("/auth/password")
def auth_password(body: PasswordIn, request: Request, db: Session = Depends(get_db)):
    su = session_user(bearer(request))
    if not su:
        raise HTTPException(401, "Not signed in")
    u = db.query(User).filter(User.id == su[0]).first()
    if not check_password(body.old, u.pw_hash):
        raise HTTPException(401, "Your current password is not right.")
    p = _pw_problem(body.new)
    if p:
        raise HTTPException(400, p)
    u.pw_hash = hash_password(body.new)
    # sign out every other device
    db.query(UserSession).filter(UserSession.user_id == u.id,
                                 UserSession.token_hash != _h(bearer(request) or "")).delete()
    db.commit()
    clear_cache()
    return {"ok": True}


# ── usage insights ────────────────────────────────────────────────────────
_TRACK_KINDS_USER = {"page", "export"}
_TRACK_KINDS_TOTAL = {"brand", "model", "search", "compare", "dept"}


def _bump(db: Session, model, **where):
    row = db.query(model).filter_by(**where).first()
    if row:
        row.count = (row.count or 0) + 1
    else:
        db.add(model(count=1, **where))


@router.post("/track")
def track(body: TrackIn, request: Request, db: Session = Depends(get_db)):
    """Page/export counts per person; brand/model/search counts as totals only."""
    su = session_user(bearer(request))
    if not su:
        return {"ok": False}          # the owner's access key isn't counted
    m = _month()
    for e in body.events[:40]:
        kind, key = str(e.get("kind") or "")[:20], str(e.get("key") or "").strip()[:80]
        if not key:
            continue
        if kind in _TRACK_KINDS_USER:
            _bump(db, UsageCount, user_id=su[0], month=m, kind=kind, key=key)
        elif kind in _TRACK_KINDS_TOTAL:
            _bump(db, MarketCount, month=m, kind=kind, key=key.upper() if kind != "search" else key.lower())
    db.commit()
    return {"ok": True}


@router.post("/feedback")
def feedback(body: FeedbackIn, request: Request, db: Session = Depends(get_db)):
    su = session_user(bearer(request))
    vote = 1 if body.vote > 0 else (-1 if body.vote < 0 else None)
    text = body.text.strip()[:2000] or None
    if vote is None and not text:
        raise HTTPException(400, "Nothing to send")
    db.add(Feedback(user_id=su[0] if su else None, page=body.page[:60] or None, vote=vote, text=text))
    db.commit()
    return {"ok": True}


def _prune(db: Session):
    """Keep the logs for KEEP_MONTHS months only."""
    cut = datetime.utcnow() - timedelta(days=31 * KEEP_MONTHS)
    cut_m = _month(cut)
    db.query(LoginEvent).filter(LoginEvent.at < cut).delete()
    db.query(UsageCount).filter(UsageCount.month < cut_m).delete()
    db.query(MarketCount).filter(MarketCount.month < cut_m).delete()
    db.query(Feedback).filter(Feedback.at < cut).delete()
    db.query(UserSession).filter(UserSession.expires_at < datetime.utcnow()).delete()
    db.commit()


# ── admin ─────────────────────────────────────────────────────────────────
def require_admin(request: Request):
    """An admin's session, or the dashboard API key (the owner's tools)."""
    key = os.getenv("API_KEY", "")
    if key and request.headers.get("X-API-Key") == key:
        return "access key"
    su = session_user(bearer(request))
    if su and su[1] and su[2] == "admin":
        return su[3]
    raise HTTPException(403, "Only an admin can do this")


@router.get("/admin/codes")
def admin_codes(who=Depends(require_admin), db: Session = Depends(get_db)):
    """Sign-in codes that couldn't be emailed and are still valid (newest first)."""
    now = datetime.utcnow()
    rows = (db.query(DeviceCode, User).join(User, User.id == DeviceCode.user_id)
            .filter(DeviceCode.shown_code != None, DeviceCode.used == False,  # noqa: E711,E712
                    DeviceCode.expires_at > now)
            .order_by(DeviceCode.created_at.desc()).all())
    out, seen = [], set()
    for d, u in rows:                 # only the newest code per person and device counts
        if (d.user_id, d.device_id) in seen:
            continue
        seen.add((d.user_id, d.device_id))
        out.append({"email": u.email, "name": u.name, "code": d.shown_code,
                    "minutes_left": max(0, int((d.expires_at - now).total_seconds() // 60))})
    return out


@router.get("/admin/email-status")
def admin_email_status(who=Depends(require_admin)):
    """How email is set up and how the last send went (never shows the key itself)."""
    from email.utils import parseaddr
    return {"enabled": EMAIL_ENABLED, "via": "brevo" if BREVO_API_KEY else ("smtp" if SMTP_HOST else None),
            "brevo_key_looks_ok": BREVO_API_KEY.startswith("xkeysib-") if BREVO_API_KEY else None,
            "from_address": parseaddr(MAIL_FROM)[1] or None,
            "last_ok_at": _MAIL_LAST["ok_at"], "last_error": _MAIL_LAST["error"], "last_error_at": _MAIL_LAST["error_at"]}


@router.post("/admin/email-test")
def admin_email_test(who=Depends(require_admin)):
    """Send one test email to the admins and report the result."""
    to = [a for a in ADMIN_EMAILS if a][:1]
    if not to:
        raise HTTPException(400, "ADMIN_EMAILS is empty")
    try:
        _send(to[0], "Pricedge: test email", "If you can read this, Pricedge can send sign-in codes by email.")
        return {"sent": True}
    except Exception as e:
        return {"sent": False, "error": str(e)[:500]}


@router.get("/admin/users")
def admin_users(who=Depends(require_admin), db: Session = Depends(get_db)):
    _prune(db)
    since = datetime.utcnow() - timedelta(days=30)
    logins = dict(db.query(LoginEvent.user_id, func.count(LoginEvent.id))
                  .filter(LoginEvent.at > since, LoginEvent.device_label != "FAILED")
                  .group_by(LoginEvent.user_id).all())
    devices = dict(db.query(UserSession.user_id, func.count(UserSession.id)).group_by(UserSession.user_id).all())
    known = dict(db.query(KnownDevice.user_id, func.count(KnownDevice.id)).group_by(KnownDevice.user_id).all())
    nets = {}
    for uid, ipp in (db.query(LoginEvent.user_id, LoginEvent.ip_prefix)
                     .filter(LoginEvent.at > datetime.utcnow() - timedelta(days=7),
                             LoginEvent.device_label != "FAILED").all()):
        nets.setdefault(uid, set()).add(ipp)
    top = {}
    for uid, key, cnt in (db.query(UsageCount.user_id, UsageCount.key, func.sum(UsageCount.count))
                          .filter(UsageCount.kind == "page", UsageCount.month >= _month(since))
                          .group_by(UsageCount.user_id, UsageCount.key).all()):
        top.setdefault(uid, []).append((cnt, key))
    order = {"pending": 0, "approved": 1, "disabled": 2, "denied": 3}
    out = []
    for u in db.query(User).all():
        j = _user_json(u)
        j["logins_30d"] = logins.get(u.id, 0)
        j["devices_now"] = devices.get(u.id, 0)
        j["devices_ever"] = known.get(u.id, 0)
        j["networks_7d"] = len(nets.get(u.id, ()))
        j["top_pages"] = [k for _, k in sorted(top.get(u.id, []), reverse=True)[:3]]
        alerts = []
        if j["networks_7d"] >= 3:
            alerts.append(f"{j['networks_7d']} different networks this week")
        if j["devices_ever"] > MAX_DEVICES + 2:
            alerts.append(f"{j['devices_ever']} devices so far")
        if u.status == "approved" and u.last_active and u.last_active < since:
            alerts.append("inactive 30+ days")
        if u.licence_until and u.status == "approved" and u.role != "admin":
            left = (u.licence_until - datetime.utcnow()).days
            if left < 0:
                alerts.append("licence ended")
            elif left <= 14:
                alerts.append(f"licence ends in {left} days")
        j["alerts"] = alerts
        out.append(j)
    out.sort(key=lambda j: (order.get(j["status"], 4), j["email"]))
    return out


@router.get("/admin/users/{uid}/activity")
def admin_user_activity(uid: int, who=Depends(require_admin), db: Session = Depends(get_db)):
    u = db.query(User).filter(User.id == uid).first()
    if not u:
        raise HTTPException(404, "No such person")
    ev = (db.query(LoginEvent).filter(LoginEvent.user_id == uid)
          .order_by(LoginEvent.at.desc()).limit(60).all())
    pages = (db.query(UsageCount.month, UsageCount.kind, UsageCount.key, UsageCount.count)
             .filter(UsageCount.user_id == uid).order_by(UsageCount.month.desc(), UsageCount.count.desc()).all())
    return {
        "user": _user_json(u),
        "logins": [{"at": e.at.isoformat(), "device": e.device_label, "network": e.ip_prefix,
                    "new_device": bool(e.new_device)} for e in ev],
        "devices": [{"label": s.device_label, "network": s.ip_prefix,
                     "since": s.created_at.isoformat() if s.created_at else None,
                     "last_seen": s.last_seen.isoformat() if s.last_seen else None}
                    for s in db.query(UserSession).filter(UserSession.user_id == uid).all()],
        "usage": [{"month": m, "kind": k, "key": key, "count": c} for m, k, key, c in pages],
    }


@router.post("/admin/users/{uid}")
def admin_decide(uid: int, body: DecisionIn, who=Depends(require_admin), db: Session = Depends(get_db)):
    u = db.query(User).filter(User.id == uid).first()
    if not u:
        raise HTTPException(404, "No such person")
    fixed = u.email in ADMIN_EMAILS
    if fixed and body.action in ("deny", "disable", "make_user", "delete"):
        raise HTTPException(400, "The owner's admin account can't be changed here.")
    until = None
    if body.until:
        try:
            until = datetime.strptime(body.until, "%Y-%m-%d").replace(hour=23, minute=59, second=59)
        except ValueError:
            raise HTTPException(400, "Use a date like 2027-12-31.")
    a = body.action
    if a == "approve":
        u.status, u.licence_until = "approved", until
        _send_later(u.email, "Pricedge: your access is ready",
                    f"Your Pricedge access has been approved"
                    f"{' until ' + until.strftime('%d %b %Y') if until else ''}.\n\n"
                    f"Sign in at {SITE_URL} with your email and the password you chose.")
    elif a == "extend":
        u.licence_until = until
    elif a in ("deny", "disable"):
        u.status = "denied" if a == "deny" else "disabled"
        db.query(UserSession).filter(UserSession.user_id == u.id).delete()
    elif a == "enable":
        u.status = "approved"
    elif a == "reset_password":
        p = _pw_problem(body.password)
        if p:
            raise HTTPException(400, p)
        u.pw_hash = hash_password(body.password)
        db.query(UserSession).filter(UserSession.user_id == u.id).delete()
    elif a == "signout":
        db.query(UserSession).filter(UserSession.user_id == u.id).delete()
        db.query(KnownDevice).filter(KnownDevice.user_id == u.id).delete()
    elif a == "make_admin":
        u.role, u.status = "admin", "approved"
    elif a == "make_user":
        u.role = "user"
    elif a == "delete":
        for model in (UserSession, KnownDevice, DeviceCode, LoginEvent, UsageCount):
            db.query(model).filter(model.user_id == u.id).delete()
        db.query(Feedback).filter(Feedback.user_id == u.id).update({Feedback.user_id: None})
        db.delete(u)
        db.commit()
        clear_cache()
        return {"deleted": uid}
    else:
        raise HTTPException(400, "Unknown action")
    u.decided_at, u.decided_by = datetime.utcnow(), str(who)
    db.commit()
    clear_cache()
    return _user_json(u)


@router.get("/admin/insights")
def admin_insights(months: int = 3, who=Depends(require_admin), db: Session = Depends(get_db)):
    """Totals only: what people look at across the tool."""
    _prune(db)
    since_m = _month(datetime.utcnow() - timedelta(days=31 * max(1, min(months, 12)) - 31))
    totals = {}
    for kind, key, c in (db.query(MarketCount.kind, MarketCount.key, func.sum(MarketCount.count))
                         .filter(MarketCount.month >= since_m)
                         .group_by(MarketCount.kind, MarketCount.key).all()):
        totals.setdefault(kind, []).append((int(c), key))
    pages = {}
    for kind, key, c in (db.query(UsageCount.kind, UsageCount.key, func.sum(UsageCount.count))
                         .filter(UsageCount.month >= since_m)
                         .group_by(UsageCount.kind, UsageCount.key).all()):
        pages.setdefault(kind, []).append((int(c), key))
    now = datetime.utcnow()
    approved = db.query(User).filter(User.status == "approved").all()
    active7 = sum(1 for u in approved if u.last_active and u.last_active > now - timedelta(days=7))
    active30 = sum(1 for u in approved if u.last_active and u.last_active > now - timedelta(days=30))
    top = lambda L, n=15: [{"key": k, "count": c} for c, k in sorted(L, reverse=True)[:n]]
    fb = db.query(Feedback).order_by(Feedback.at.desc()).limit(50).all()
    votes = {}
    for f in db.query(Feedback).filter(Feedback.vote != None).all():          # noqa: E711
        v = votes.setdefault(f.page or "?", [0, 0])
        v[0 if f.vote > 0 else 1] += 1
    return {
        "since_month": since_m,
        "users": {"approved": len(approved), "active_7d": active7, "active_30d": active30,
                  "pending": db.query(User).filter(User.status == "pending").count()},
        "pages": top(pages.get("page", [])), "exports": top(pages.get("export", [])),
        "brands": top(totals.get("brand", [])), "models": top(totals.get("model", [])),
        "searches": top(totals.get("search", [])), "compares": top(totals.get("compare", [])),
        "departments": top(totals.get("dept", []), 6),
        "votes": [{"page": p, "up": v[0], "down": v[1]} for p, v in sorted(votes.items())],
        "suggestions": [{"at": f.at.isoformat(), "page": f.page, "text": f.text} for f in fb if f.text],
    }
