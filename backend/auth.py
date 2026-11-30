"""
Sign-in and access approval for the Pricedge dashboard.

People sign in with Google or with a 6-digit code sent to their email. A new
person starts as "pending": they can use the dashboard in demo mode (anonymised
sample data) until an admin approves them. Admins are the addresses listed in
the ADMIN_EMAILS environment variable; they are approved automatically.

Environment (Railway):
  ADMIN_EMAILS      comma-separated admin addresses (required to approve anyone)
  GOOGLE_CLIENT_ID  OAuth "Web application" client id (enables Google sign-in)
  SMTP_HOST, SMTP_PORT (587), SMTP_USER, SMTP_PASS, MAIL_FROM
                    enables email codes and "new request" emails to admins
                    (Gmail: smtp.gmail.com, an App Password as SMTP_PASS)
  SITE_URL          link used in emails (default https://pricedge.com)

Only hashes of session tokens and email codes are stored.
"""
import hashlib
import json
import os
import re
import secrets
import smtplib
import threading
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from email.message import EmailMessage
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy.orm import Session

from database import EmailCode, SessionLocal, User, UserSession, get_db

router = APIRouter(prefix="/api")

GOOGLE_CLIENT_ID = os.getenv("GOOGLE_CLIENT_ID", "").strip()
ADMIN_EMAILS = {e.strip().lower() for e in os.getenv("ADMIN_EMAILS", "").split(",") if e.strip()}
SMTP_HOST = os.getenv("SMTP_HOST", "").strip()
SMTP_PORT = int(os.getenv("SMTP_PORT", "587") or 587)
SMTP_USER = os.getenv("SMTP_USER", "").strip()
SMTP_PASS = os.getenv("SMTP_PASS", "")
MAIL_FROM = os.getenv("MAIL_FROM", SMTP_USER).strip()
SITE_URL = os.getenv("SITE_URL", "https://pricedge.com").rstrip("/")
EMAIL_ENABLED = bool(SMTP_HOST and MAIL_FROM)

SESSION_DAYS = 30
CODE_MINUTES = 10
CODE_MAX_ATTEMPTS = 5
CODES_PER_15_MIN = 3
EMAIL_RE = re.compile(r"^[^@\s]{1,64}@[^@\s]{1,190}\.[A-Za-z]{2,24}$")

if not ADMIN_EMAILS:
    print("⚠ ADMIN_EMAILS is not set — nobody can approve sign-in requests yet.", flush=True)


def _h(s: str) -> str:
    return hashlib.sha256(s.encode()).hexdigest()


def _user_json(u: User) -> dict:
    return {"id": u.id, "email": u.email, "name": u.name, "picture": u.picture, "provider": u.provider,
            "status": u.status, "role": u.role,
            "created_at": u.created_at.isoformat() if u.created_at else None,
            "last_login": u.last_login.isoformat() if u.last_login else None,
            "decided_at": u.decided_at.isoformat() if u.decided_at else None,
            "decided_by": u.decided_by}


# ── sessions (with a short in-memory cache so every API call isn't a DB hit) ──
_CACHE: dict = {}          # token_hash -> (expires_ts, user_id, status, role)
_CACHE_TTL = 60


def clear_cache():
    _CACHE.clear()


def session_user(token: Optional[str]):
    """(user_id, status, role) for a live session token, else None."""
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
        _CACHE[th] = (now + _CACHE_TTL, u.id, u.status, u.role)
        return (u.id, u.status, u.role)
    finally:
        db.close()


def bearer(request: Request) -> Optional[str]:
    a = request.headers.get("Authorization", "")
    return a[7:].strip() if a.lower().startswith("bearer ") else None


def _new_session(db: Session, u: User) -> str:
    token = secrets.token_urlsafe(32)
    db.add(UserSession(token_hash=_h(token), user_id=u.id, expires_at=datetime.utcnow() + timedelta(days=SESSION_DAYS)))
    u.last_login = datetime.utcnow()
    db.commit()
    return token


def _upsert_user(db: Session, email: str, provider: str, name: Optional[str] = None, picture: Optional[str] = None):
    email = email.strip().lower()
    u = db.query(User).filter(User.email == email).first()
    is_new = u is None
    if is_new:
        u = User(email=email, provider=provider, name=name, picture=picture, status="pending", role="user")
        db.add(u)
    else:
        u.name = name or u.name
        u.picture = picture or u.picture
        u.provider = u.provider or provider
    if email in ADMIN_EMAILS:          # admins are always approved
        u.role, u.status = "admin", "approved"
    db.commit()
    db.refresh(u)
    if is_new and u.status == "pending":
        _notify_admins(u)
    return u


# ── email ─────────────────────────────────────────────────────────────────
def _send(to: str, subject: str, body: str):
    if not EMAIL_ENABLED:
        raise RuntimeError("email is not configured")
    msg = EmailMessage()
    msg["From"], msg["To"], msg["Subject"] = MAIL_FROM, to, subject
    msg.set_content(body)
    if SMTP_PORT == 465:
        with smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, timeout=20) as s:
            if SMTP_USER:
                s.login(SMTP_USER, SMTP_PASS)
            s.send_message(msg)
        return
    with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=20) as s:
        s.ehlo()
        if s.has_extn("starttls"):
            s.starttls()
            s.ehlo()
        if SMTP_USER:
            s.login(SMTP_USER, SMTP_PASS)
        s.send_message(msg)


def _notify_admins(u: User):
    if not (EMAIL_ENABLED and ADMIN_EMAILS):
        return
    body = (f"{u.name or u.email} ({u.email}) asked for access to Pricedge.\n\n"
            f"Approve or deny it on the Access page: {SITE_URL}/#access\n\n"
            "Until then they see the demo with sample data only.")

    def go():
        for a in ADMIN_EMAILS:
            try:
                _send(a, "Pricedge: new access request", body)
            except Exception as e:
                print(f"⚠ admin notification to {a} failed: {e}", flush=True)
    threading.Thread(target=go, daemon=True).start()


# ── schemas ───────────────────────────────────────────────────────────────
class GoogleIn(BaseModel):
    credential: str


class EmailStartIn(BaseModel):
    email: str


class EmailVerifyIn(BaseModel):
    email: str
    code: str


class DecisionIn(BaseModel):
    action: str            # approve | deny | revoke | make_admin | make_user


# ── public auth endpoints ─────────────────────────────────────────────────
@router.get("/auth/config")
def auth_config():
    return {"google_client_id": GOOGLE_CLIENT_ID or None, "email_enabled": EMAIL_ENABLED}


@router.post("/auth/google")
def auth_google(body: GoogleIn, db: Session = Depends(get_db)):
    if not GOOGLE_CLIENT_ID:
        raise HTTPException(503, "Google sign-in is not set up yet")
    url = "https://oauth2.googleapis.com/tokeninfo?" + urllib.parse.urlencode({"id_token": body.credential})
    try:
        with urllib.request.urlopen(url, timeout=15) as r:
            info = json.load(r)
    except Exception:
        raise HTTPException(401, "Google could not confirm this sign-in")
    if info.get("aud") != GOOGLE_CLIENT_ID or info.get("iss") not in ("accounts.google.com", "https://accounts.google.com"):
        raise HTTPException(401, "This sign-in was not issued for Pricedge")
    if str(info.get("email_verified")).lower() != "true" or not info.get("email"):
        raise HTTPException(401, "Google has not verified this email address")
    u = _upsert_user(db, info["email"], "google", info.get("name"), info.get("picture"))
    return {"token": _new_session(db, u), "user": _user_json(u)}


@router.post("/auth/email/start")
def auth_email_start(body: EmailStartIn, db: Session = Depends(get_db)):
    email = body.email.strip().lower()
    if not EMAIL_RE.match(email):
        raise HTTPException(400, "That doesn't look like an email address")
    if not EMAIL_ENABLED:
        raise HTTPException(503, "Email sign-in is not set up yet")
    recent = db.query(EmailCode).filter(EmailCode.email == email,
                                        EmailCode.created_at > datetime.utcnow() - timedelta(minutes=15)).count()
    if recent >= CODES_PER_15_MIN:
        raise HTTPException(429, "Too many codes requested. Try again in 15 minutes.")
    code = f"{secrets.randbelow(1_000_000):06d}"
    db.add(EmailCode(email=email, code_hash=_h(email + ":" + code),
                     expires_at=datetime.utcnow() + timedelta(minutes=CODE_MINUTES)))
    db.commit()
    try:
        _send(email, f"Your Pricedge sign-in code: {code}",
              f"Your Pricedge sign-in code is {code}\n\nIt works once, for {CODE_MINUTES} minutes.\n"
              "If you didn't ask for it, you can ignore this email.")
    except Exception as e:
        print(f"⚠ sign-in email to {email} failed: {e}", flush=True)
        raise HTTPException(502, "The code could not be sent. Try again in a minute.")
    return {"sent": True, "minutes": CODE_MINUTES}


@router.post("/auth/email/verify")
def auth_email_verify(body: EmailVerifyIn, db: Session = Depends(get_db)):
    email = body.email.strip().lower()
    code = re.sub(r"\D", "", body.code or "")
    rec = (db.query(EmailCode).filter(EmailCode.email == email, EmailCode.used == False)  # noqa: E712
           .order_by(EmailCode.created_at.desc()).first())
    if not rec or rec.expires_at < datetime.utcnow():
        raise HTTPException(401, "That code has expired. Ask for a new one.")
    if rec.attempts >= CODE_MAX_ATTEMPTS:
        raise HTTPException(429, "Too many wrong tries. Ask for a new code.")
    if not secrets.compare_digest(rec.code_hash, _h(email + ":" + code)):
        rec.attempts += 1
        db.commit()
        raise HTTPException(401, "That code isn't right. Check the email and try again.")
    rec.used = True
    db.commit()
    u = _upsert_user(db, email, "email")
    return {"token": _new_session(db, u), "user": _user_json(u)}


@router.get("/auth/me")
def auth_me(request: Request, db: Session = Depends(get_db)):
    su = session_user(bearer(request))
    if not su:
        raise HTTPException(401, "Not signed in")
    u = db.query(User).filter(User.id == su[0]).first()
    return _user_json(u)


@router.post("/auth/logout")
def auth_logout(request: Request, db: Session = Depends(get_db)):
    t = bearer(request)
    if t:
        db.query(UserSession).filter(UserSession.token_hash == _h(t)).delete()
        db.commit()
        _CACHE.pop(_h(t), None)
    return {"ok": True}


# ── admin ─────────────────────────────────────────────────────────────────
def require_admin(request: Request):
    """An admin's session, or the dashboard API key (owner tools)."""
    key = os.getenv("API_KEY", "")
    if key and (request.headers.get("X-API-Key") == key):
        return "api-key"
    su = session_user(bearer(request))
    if su and su[1] == "approved" and su[2] == "admin":
        return su[0]
    raise HTTPException(403, "Only an admin can do this")


@router.get("/admin/users")
def admin_users(who=Depends(require_admin), db: Session = Depends(get_db)):
    order = {"pending": 0, "approved": 1, "denied": 2}
    users = db.query(User).all()
    users.sort(key=lambda u: (order.get(u.status, 3), -(u.created_at or datetime.min).timestamp()))
    return [_user_json(u) for u in users]


@router.post("/admin/users/{uid}")
def admin_decide(uid: int, body: DecisionIn, request: Request, who=Depends(require_admin), db: Session = Depends(get_db)):
    u = db.query(User).filter(User.id == uid).first()
    if not u:
        raise HTTPException(404, "No such person")
    if u.email in ADMIN_EMAILS and body.action in ("deny", "revoke", "make_user"):
        raise HTTPException(400, "Admins listed in ADMIN_EMAILS can't be changed here")
    actor = "api-key" if who == "api-key" else (db.query(User).filter(User.id == who).first().email)
    if body.action == "approve":
        u.status = "approved"
    elif body.action in ("deny", "revoke"):
        u.status = "denied"
        db.query(UserSession).filter(UserSession.user_id == u.id).delete()   # signs them out everywhere
    elif body.action == "make_admin":
        u.role, u.status = "admin", "approved"
    elif body.action == "make_user":
        u.role = "user"
    else:
        raise HTTPException(400, "Unknown action")
    u.decided_at, u.decided_by = datetime.utcnow(), actor
    db.commit()
    clear_cache()
    if body.action == "approve" and EMAIL_ENABLED:
        threading.Thread(target=lambda: _safe_send(u.email, "Pricedge: you have access",
                         f"You've been given access to Pricedge. Open {SITE_URL} and sign in again to see the live data."),
                         daemon=True).start()
    return _user_json(u)


def _safe_send(to, subject, body):
    try:
        _send(to, subject, body)
    except Exception as e:
        print(f"⚠ email to {to} failed: {e}", flush=True)
