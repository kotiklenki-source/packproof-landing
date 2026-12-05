import os
import re
import io
import time
import uuid
import base64
import secrets
import hashlib
import threading
from collections import deque
from datetime import datetime, timedelta, timezone
from typing import Optional
from urllib.parse import quote
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import boto3
from botocore.config import Config as BotoConfig
from botocore.exceptions import ClientError
import qrcode
import requests
from fastapi import FastAPI, Request, UploadFile, File, Form, HTTPException, Depends
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.sessions import SessionMiddleware

from sqlalchemy import create_engine, Column, Integer, String, Boolean, DateTime, ForeignKey, Text, UniqueConstraint, func, text
from sqlalchemy.orm import declarative_base, sessionmaker, Session

# ==========================================
# 1. НАСТРОЙКИ И ПЕРЕМЕННЫЕ ОКРУЖЕНИЯ (.env)
# ==========================================
SECRET_KEY = os.environ.get("SECRET_KEY") or secrets.token_hex(32)
DATABASE_URL = os.getenv("DATABASE_URL", "sqlite:///./temp_local.db")

PERMANENT_SESSION_LIFETIME = timedelta(hours=12)
SESSION_COOKIE_HTTPONLY = True
SESSION_COOKIE_SAMESITE = "lax"
SESSION_COOKIE_SECURE = os.environ.get("SESSION_COOKIE_SECURE", "true").strip().lower() not in ("0", "false", "no")

if DATABASE_URL.startswith("postgres://"):
    DATABASE_URL = DATABASE_URL.replace("postgres://", "postgresql+psycopg://", 1)
elif DATABASE_URL.startswith("postgresql://"):
    DATABASE_URL = DATABASE_URL.replace("postgresql://", "postgresql+psycopg://", 1)

R2_ACCOUNT_ID = os.getenv("R2_ACCOUNT_ID", "")
R2_ACCESS_KEY = os.getenv("R2_ACCESS_KEY", "")
R2_SECRET_KEY = os.getenv("R2_SECRET_KEY", "")
R2_BUCKET_NAME = os.getenv("R2_BUCKET_NAME", "packproof-videos")
R2_PUBLIC_URL = os.getenv("R2_PUBLIC_URL", "")
APP_BASE_URL = os.getenv("APP_BASE_URL", "https://packproofinspection.com")
DEFAULT_ADMIN_EMAIL = "kotiklenki@gmail.com"
ADMIN_EMAIL_ENV = (os.getenv("ADMIN_EMAIL", DEFAULT_ADMIN_EMAIL) or DEFAULT_ADMIN_EMAIL).strip().lower()
STARTER_CREDITS = 25
REFERRAL_BONUS_CREDITS = 15
REFERRAL_TRIGGER_UPLOADS = 3

# ==========================================
# 2. БАЗА ДАННЫХ (SQLAlchemy)
# ==========================================
if DATABASE_URL.startswith("sqlite"):
    engine = create_engine(DATABASE_URL, connect_args={"check_same_thread": False})
else:
    engine = create_engine(DATABASE_URL, pool_pre_ping=True, pool_recycle=280)

SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base = declarative_base()

class User(Base):
    __tablename__ = "users"
    id = Column(Integer, primary_key=True, index=True)
    email = Column(String(150), unique=True, index=True, nullable=False)
    password_hash = Column(String(255), nullable=False)
    video_credits = Column(Integer, default=STARTER_CREDITS, nullable=False)
    unlimited_until = Column(DateTime, nullable=True)
    is_unlimited = Column(Boolean, default=False, nullable=False)
    is_admin = Column(Boolean, default=False)
    referral_code = Column(String(32), unique=True, index=True, nullable=True)
    referred_by_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    referral_bonus_paid = Column(Boolean, default=False, nullable=False)
    welcome_sent = Column(Boolean, default=False, nullable=False)
    plan = Column(String(50), default="Free")
    created_at = Column(DateTime, default=datetime.utcnow)


class PromoCode(Base):
    __tablename__ = "promo_codes"
    id = Column(Integer, primary_key=True, index=True)
    code = Column(String(64), unique=True, index=True, nullable=False)
    bonus_type = Column(String(20), nullable=False)  # 'credits' oder 'days'
    bonus_value = Column(Integer, nullable=False)
    max_uses = Column(Integer, default=1, nullable=False)
    used_count = Column(Integer, default=0, nullable=False)
    expires_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)


class PromoRedemption(Base):
    __tablename__ = "promo_redemptions"
    __table_args__ = (UniqueConstraint("user_id", "promo_id", name="uq_promo_redemption_user_promo"),)
    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    promo_id = Column(Integer, ForeignKey("promo_codes.id"), nullable=False, index=True)
    redeemed_at = Column(DateTime, default=datetime.utcnow)


class Inspection(Base):
    __tablename__ = "inspections"
    id = Column(Integer, primary_key=True, index=True)
    tracking_id = Column(String(100), unique=True, index=True, nullable=False)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    secret_pin = Column(String(20), nullable=True, default="")
    verify_pin = Column(String(10), nullable=True)
    customer_ref = Column(String(255), nullable=True)
    packing_video_url = Column(Text, nullable=True)
    packing_sha256 = Column(String(64), nullable=True)
    tsa_token_b64 = Column(Text, nullable=True)
    tsa_provider = Column(String(120), nullable=True)
    tsa_stamped_at = Column(DateTime, nullable=True)
    retoure_video_url = Column(Text, nullable=True)
    retoure_sha256 = Column(String(64), nullable=True)
    retoure_created_at = Column(DateTime, nullable=True)
    unboxing_video_url = Column(Text, nullable=True)
    unboxing_sha256 = Column(String(64), nullable=True)
    status = Column(String(50), default="verified")  # verified, unboxing_started, unboxed, disputed
    dispute_note = Column(Text, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)


Base.metadata.create_all(bind=engine)

_CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"


def get_configured_admin_email() -> str:
    return (os.getenv("ADMIN_EMAIL", DEFAULT_ADMIN_EMAIL) or DEFAULT_ADMIN_EMAIL).strip().lower()


def ensure_user_admin_privileges(db: Session, user: Optional[User]) -> bool:
    """Gewährt is_admin=True und is_unlimited=True, falls E-Mail == ADMIN_EMAIL (case-insensitive) ODER erster Benutzer (min. id)."""
    if not user:
        return False
    admin_email = get_configured_admin_email()
    first_row = db.query(User.id).order_by(User.id.asc()).first()
    first_user_id = first_row[0] if first_row else None

    email_matches = bool(user.email and user.email.strip().lower() == admin_email)
    is_first_user = bool(first_user_id is not None and user.id == first_user_id)

    changed = False
    if email_matches or is_first_user:
        if not user.is_admin or not user.is_unlimited:
            user.is_admin = True
            user.is_unlimited = True
            changed = True
    elif user.is_admin and not user.is_unlimited:
        user.is_unlimited = True
        changed = True
    return changed


def generate_verify_pin() -> str:
    """Erzeugt einen zufälligen 6-stelligen numerischen Prüfcode (z. B. '482915')."""
    first_digit = secrets.choice("123456789")
    rest_digits = "".join(secrets.choice("0123456789") for _ in range(5))
    return first_digit + rest_digits


def ensure_inspection_verify_pin(db: Session, inspection: Optional[Inspection], commit: bool = False) -> str:
    """Stellt sicher, dass jede Inspektion (auch Bestandsdaten) einen 6-stelligen Prüfcode besitzt."""
    if not inspection:
        return ""
    current = (inspection.verify_pin or "").strip()
    if re.fullmatch(r"\d{6}", current):
        return current
    new_pin = generate_verify_pin()
    inspection.verify_pin = new_pin
    if commit:
        db.commit()
    return new_pin


def normalize_verify_order_key(raw_value: str) -> str:
    """Normalisiert Bestell- und Sendungsnummern (ignoriert Groß-/Kleinschreibung, Leerzeichen, Bindestriche und führendes #)."""
    cleaned = re.sub(r"^#+", "", (raw_value or "").strip())
    return re.sub(r"[\s\-]+", "", cleaned).upper()


def generate_referral_code(db: Session) -> str:
    """Erzeugt einen eindeutigen Empfehlungscode im Format PP-XXXXXX."""
    for _ in range(25):
        suffix = "".join(secrets.choice(_CODE_ALPHABET) for _ in range(6))
        candidate = f"PP-{suffix}"
        if not db.query(User).filter(User.referral_code == candidate).first():
            return candidate
    return f"PP-{uuid.uuid4().hex[:6].upper()}"


def generate_promo_code_value(db: Session, prefix: Optional[str] = None) -> str:
    """Erzeugt einen eindeutigen Promo-Code mit optionalem eigenem Präfix."""
    clean_prefix = re.sub(r"[^A-Z0-9\-]", "", (prefix or "").strip().upper())[:18].strip("-")
    for _ in range(25):
        rand_len = 6 if clean_prefix else 8
        rand_part = "".join(secrets.choice(_CODE_ALPHABET) for _ in range(rand_len))
        candidate = f"{clean_prefix}-{rand_part}" if clean_prefix else f"PP-{rand_part}"
        if not db.query(PromoCode).filter(PromoCode.code == candidate).first():
            return candidate
    return f"{clean_prefix or 'PP'}-{uuid.uuid4().hex[:6].upper()}"


def user_has_unlimited_access(user: Optional[User], now_utc: Optional[datetime] = None) -> bool:
    if not user:
        return False
    if user.is_admin or user.is_unlimited:
        return True
    now = now_utc or datetime.utcnow()
    if user.unlimited_until:
        until = user.unlimited_until.replace(tzinfo=None) if user.unlimited_until.tzinfo else user.unlimited_until
        if until > now:
            return True
    return False


def user_can_record(user: Optional[User], now_utc: Optional[datetime] = None) -> bool:
    if not user:
        return False
    if user_has_unlimited_access(user, now_utc=now_utc):
        return True
    return int(user.video_credits or 0) > 0


def get_user_quota_summary(user: Optional[User], now_utc: Optional[datetime] = None) -> dict:
    now = now_utc or datetime.utcnow()
    if not user:
        return {
            "has_unlimited": False,
            "is_partner_unlimited": False,
            "can_record": False,
            "credits": 0,
            "unlimited_until_str": None,
            "badge_text": "Verfügbare Prüfungen: 0",
            "mobile_badge": "0 Prüf.",
            "plan_display": "Starter / Beta-Zugang",
        }

    credits = max(0, int(user.video_credits or 0))
    is_partner = bool(user.is_unlimited or user.is_admin)
    until = None
    if user.unlimited_until:
        until = user.unlimited_until.replace(tzinfo=None) if user.unlimited_until.tzinfo else user.unlimited_until
    has_timed_unlimited = bool(until and until > now)
    has_unlimited = is_partner or has_timed_unlimited
    until_str = until.strftime("%d.%m.%Y") if has_timed_unlimited else None

    if is_partner:
        badge_text = "Partner-Zugang unbegrenzt"
        mobile_badge = "VIP ∞"
        plan_display = "Administrator" if user.is_admin else "VIP-Partner (Unbegrenzt)"
    elif has_timed_unlimited:
        badge_text = f"Unbegrenzt aktiv bis {until_str}"
        mobile_badge = "Pro ∞"
        plan_display = f"Pro unbegrenzt (bis {until_str})"
    else:
        badge_text = f"Verfügbare Prüfungen: {credits}"
        mobile_badge = f"{credits} Prüf."
        plan_key = (user.plan or "Free").strip().lower()
        plan_display = "Starter / Beta-Zugang" if plan_key == "free" else user.plan

    return {
        "has_unlimited": has_unlimited,
        "is_partner_unlimited": is_partner,
        "can_record": has_unlimited or credits > 0,
        "credits": credits,
        "unlimited_until_str": until_str,
        "badge_text": badge_text,
        "mobile_badge": mobile_badge,
        "plan_display": plan_display,
    }


def consume_credit_and_process_referral(user: User, db: Session) -> dict:
    """Zieht 1 Prüfung ab (falls kein aktiver Unbegrenzt-Zugang) und prüft die Anti-Fraud-Empfehlungsprämie (ab 3. Aufnahme)."""
    if not user_has_unlimited_access(user):
        user.video_credits = max(0, int(user.video_credits or 0) - 1)

    referral_bonus_awarded = False
    if user.referred_by_id and not user.referral_bonus_paid:
        packing_count = (
            db.query(Inspection)
            .filter(Inspection.user_id == user.id, Inspection.packing_video_url.isnot(None))
            .count()
        )
        retoure_count = (
            db.query(Inspection)
            .filter(Inspection.user_id == user.id, Inspection.retoure_video_url.isnot(None))
            .count()
        )
        if (packing_count + retoure_count) >= REFERRAL_TRIGGER_UPLOADS:
            referrer = db.query(User).filter(User.id == user.referred_by_id).first()
            if referrer and referrer.id != user.id:
                referrer.video_credits = int(referrer.video_credits or 0) + REFERRAL_BONUS_CREDITS
                user.video_credits = int(user.video_credits or 0) + REFERRAL_BONUS_CREDITS
                user.referral_bonus_paid = True
                referral_bonus_awarded = True

    return {
        "referral_bonus_awarded": referral_bonus_awarded,
        "bonus_credits": REFERRAL_BONUS_CREDITS if referral_bonus_awarded else 0,
    }


def run_safe_schema_migrations() -> None:
    """Sichere, idempotente Schema-Migrationen für bestehende Neon-PostgreSQL- und SQLite-Tabellen."""
    if DATABASE_URL.startswith("sqlite"):
        sqlite_insp_columns = [
            ("verify_pin", "ALTER TABLE inspections ADD COLUMN verify_pin VARCHAR(10)"),
            ("customer_ref", "ALTER TABLE inspections ADD COLUMN customer_ref VARCHAR(255)"),
            ("tsa_token_b64", "ALTER TABLE inspections ADD COLUMN tsa_token_b64 TEXT"),
            ("tsa_provider", "ALTER TABLE inspections ADD COLUMN tsa_provider VARCHAR(120)"),
            ("tsa_stamped_at", "ALTER TABLE inspections ADD COLUMN tsa_stamped_at DATETIME"),
            ("retoure_video_url", "ALTER TABLE inspections ADD COLUMN retoure_video_url TEXT"),
            ("retoure_sha256", "ALTER TABLE inspections ADD COLUMN retoure_sha256 VARCHAR(64)"),
            ("retoure_created_at", "ALTER TABLE inspections ADD COLUMN retoure_created_at DATETIME"),
        ]
        sqlite_user_columns = [
            ("video_credits", f"ALTER TABLE users ADD COLUMN video_credits INTEGER DEFAULT {STARTER_CREDITS}"),
            ("unlimited_until", "ALTER TABLE users ADD COLUMN unlimited_until DATETIME"),
            ("is_unlimited", "ALTER TABLE users ADD COLUMN is_unlimited BOOLEAN DEFAULT 0"),
            ("is_admin", "ALTER TABLE users ADD COLUMN is_admin BOOLEAN DEFAULT 0"),
            ("referral_code", "ALTER TABLE users ADD COLUMN referral_code VARCHAR(32)"),
            ("referred_by_id", "ALTER TABLE users ADD COLUMN referred_by_id INTEGER"),
            ("referral_bonus_paid", "ALTER TABLE users ADD COLUMN referral_bonus_paid BOOLEAN DEFAULT 0"),
            ("welcome_sent", "ALTER TABLE users ADD COLUMN welcome_sent BOOLEAN DEFAULT 0"),
        ]
        try:
            with engine.begin() as conn:
                insp_cols = {row[1] for row in conn.execute(text("PRAGMA table_info(inspections)")).fetchall()}
                for col_name, ddl in sqlite_insp_columns:
                    if col_name not in insp_cols:
                        conn.execute(text(ddl))
                user_cols = {row[1] for row in conn.execute(text("PRAGMA table_info(users)")).fetchall()}
                for col_name, ddl in sqlite_user_columns:
                    if col_name not in user_cols:
                        conn.execute(text(ddl))
        except Exception:
            pass
    else:
        pg_statements = [
            """
            CREATE TABLE IF NOT EXISTS promo_codes (
                id SERIAL PRIMARY KEY,
                code VARCHAR(64) UNIQUE NOT NULL,
                bonus_type VARCHAR(20) NOT NULL,
                bonus_value INTEGER NOT NULL,
                max_uses INTEGER NOT NULL DEFAULT 1,
                used_count INTEGER NOT NULL DEFAULT 0,
                expires_at TIMESTAMP NULL,
                created_at TIMESTAMP DEFAULT NOW()
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS promo_redemptions (
                id SERIAL PRIMARY KEY,
                user_id INTEGER NOT NULL REFERENCES users(id),
                promo_id INTEGER NOT NULL REFERENCES promo_codes(id),
                redeemed_at TIMESTAMP DEFAULT NOW(),
                CONSTRAINT uq_promo_redemption_user_promo UNIQUE (user_id, promo_id)
            )
            """,
            "ALTER TABLE inspections ALTER COLUMN secret_pin DROP NOT NULL",
            "ALTER TABLE inspections ADD COLUMN IF NOT EXISTS verify_pin VARCHAR(10)",
            "ALTER TABLE inspections ADD COLUMN IF NOT EXISTS customer_ref VARCHAR(255)",
            "ALTER TABLE inspections ADD COLUMN IF NOT EXISTS tsa_token_b64 TEXT",
            "ALTER TABLE inspections ADD COLUMN IF NOT EXISTS tsa_provider VARCHAR(120)",
            "ALTER TABLE inspections ADD COLUMN IF NOT EXISTS tsa_stamped_at TIMESTAMP",
            "ALTER TABLE inspections ADD COLUMN IF NOT EXISTS retoure_video_url TEXT",
            "ALTER TABLE inspections ADD COLUMN IF NOT EXISTS retoure_sha256 VARCHAR(64)",
            "ALTER TABLE inspections ADD COLUMN IF NOT EXISTS retoure_created_at TIMESTAMP",
            f"ALTER TABLE users ADD COLUMN IF NOT EXISTS video_credits INTEGER DEFAULT {STARTER_CREDITS}",
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS unlimited_until TIMESTAMP",
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS is_unlimited BOOLEAN DEFAULT FALSE",
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS is_admin BOOLEAN DEFAULT FALSE",
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS referral_code VARCHAR(32)",
            "CREATE UNIQUE INDEX IF NOT EXISTS ix_users_referral_code ON users (referral_code)",
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS referred_by_id INTEGER",
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS referral_bonus_paid BOOLEAN DEFAULT FALSE",
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS welcome_sent BOOLEAN DEFAULT FALSE",
            f"UPDATE users SET video_credits = {STARTER_CREDITS} WHERE video_credits IS NULL",
            "UPDATE users SET is_unlimited = FALSE WHERE is_unlimited IS NULL",
            "UPDATE users SET referral_bonus_paid = FALSE WHERE referral_bonus_paid IS NULL",
            "UPDATE users SET welcome_sent = FALSE WHERE welcome_sent IS NULL",
        ]
        for ddl in pg_statements:
            try:
                with engine.begin() as conn:
                    conn.execute(text(ddl))
            except Exception:
                pass

    # Bestehende Benutzer mit Referral-Codes, Default-Guthaben und Admin-VIP-Status synchronisieren
    db = SessionLocal()
    try:
        users = db.query(User).order_by(User.id.asc()).all()
        first_user_id = users[0].id if users else None
        admin_email = get_configured_admin_email()
        changed = False
        for u in users:
            if u.video_credits is None:
                u.video_credits = STARTER_CREDITS
                changed = True
            if u.is_unlimited is None:
                u.is_unlimited = False
                changed = True
            if u.referral_bonus_paid is None:
                u.referral_bonus_paid = False
                changed = True
            if u.welcome_sent is None:
                u.welcome_sent = False
                changed = True
            if not u.referral_code:
                u.referral_code = generate_referral_code(db)
                changed = True
            email_matches = bool(u.email and u.email.strip().lower() == admin_email)
            is_first_user = bool(first_user_id is not None and u.id == first_user_id)
            if email_matches or is_first_user:
                if not u.is_admin or not u.is_unlimited:
                    u.is_admin = True
                    u.is_unlimited = True
                    changed = True
            elif u.is_admin and not u.is_unlimited:
                u.is_unlimited = True
                changed = True

        # Bestehende Sendungen ohne 6-stelligen Prüfcode (verify_pin) automatisch nachrüsten
        all_inspections = db.query(Inspection).all()
        for insp in all_inspections:
            cur_pin = (insp.verify_pin or "").strip()
            if not re.fullmatch(r"\d{6}", cur_pin):
                insp.verify_pin = generate_verify_pin()
                changed = True

        if changed:
            db.commit()
    except Exception:
        db.rollback()
    finally:
        db.close()


run_safe_schema_migrations()


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


# ==========================================
# 3. ИНИЦИАЛИЗАЦИЯ FASTAPI, ЗАЩИТА СЕССИЙ И RATE LIMITING
# ==========================================
app = FastAPI(title="PackProof Inspection", version="2.2.0")

CANONICAL_ORIGIN = "https://packproofinspection.com"
LEGACY_HTML_REDIRECTS = {
    "/index.html": "/",
    "/en/index.html": "/",
    "/impressum.html": "/impressum",
    "/datenschutz.html": "/datenschutz",
}

SECURITY_RESPONSE_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "strict-origin-when-cross-origin",
    "Strict-Transport-Security": "max-age=31536000; includeSubDomains",
}


def get_client_ip(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        return forwarded.split(",")[0].strip() or "unknown"
    return request.client.host if request.client else "unknown"


class SlidingWindowRateLimiter:
    """Speicherschonender In-Memory-Rate-Limiter (Thread-safe, automatische Bereinigung alter Einträge)."""

    def __init__(self, max_attempts: int, window_seconds: int, max_keys: int = 10000):
        self.max_attempts = max_attempts
        self.window_seconds = window_seconds
        self.max_keys = max_keys
        self._buckets: dict[str, deque[float]] = {}
        self._lock = threading.Lock()
        self._ops = 0

    def _prune_key_unlocked(self, key: str, now: float) -> deque[float]:
        dq = self._buckets.get(key)
        if dq is None:
            return deque()
        cutoff = now - self.window_seconds
        while dq and dq[0] <= cutoff:
            dq.popleft()
        if not dq:
            self._buckets.pop(key, None)
        return dq

    def _periodic_gc_unlocked(self, now: float) -> None:
        self._ops += 1
        if self._ops % 256 != 0 and len(self._buckets) <= self.max_keys:
            return
        cutoff = now - self.window_seconds
        stale_keys = [k for k, dq in self._buckets.items() if not dq or dq[-1] <= cutoff]
        for k in stale_keys:
            self._buckets.pop(k, None)

    def is_blocked(self, key: str) -> bool:
        now = time.monotonic()
        with self._lock:
            self._periodic_gc_unlocked(now)
            dq = self._prune_key_unlocked(key, now)
            return len(dq) >= self.max_attempts

    def record(self, key: str) -> None:
        now = time.monotonic()
        with self._lock:
            self._periodic_gc_unlocked(now)
            dq = self._prune_key_unlocked(key, now)
            if key not in self._buckets:
                self._buckets[key] = dq
            dq.append(now)

    def allow(self, key: str) -> bool:
        now = time.monotonic()
        with self._lock:
            self._periodic_gc_unlocked(now)
            dq = self._prune_key_unlocked(key, now)
            if len(dq) >= self.max_attempts:
                return False
            if key not in self._buckets:
                self._buckets[key] = dq
            dq.append(now)
            return True

    def clear(self) -> None:
        with self._lock:
            self._buckets.clear()


# Rate-Limiter-Instanzen:
# - POST /login: max. 5 fehlgeschlagene Anmeldeversuche pro IP in 15 Minuten (900 s)
# - POST /register: max. 5 Versuche pro IP in 15 Minuten (900 s)
# - POST /api/promo/redeem: max. 5 Versuche pro IP in 15 Minuten (900 s)
# - Video-Uploads / R2-Endpunkte: max. 10 Uploads pro Minute pro Nutzer/IP
login_failed_ip_limiter = SlidingWindowRateLimiter(max_attempts=5, window_seconds=900)
register_ip_limiter = SlidingWindowRateLimiter(max_attempts=5, window_seconds=900)
promo_ip_limiter = SlidingWindowRateLimiter(max_attempts=5, window_seconds=900)
verify_pin_ip_limiter = SlidingWindowRateLimiter(max_attempts=15, window_seconds=60)
upload_rate_limiter = SlidingWindowRateLimiter(max_attempts=10, window_seconds=60)
tracking_check_limiter = SlidingWindowRateLimiter(max_attempts=30, window_seconds=60)

os.makedirs("videos", exist_ok=True)
os.makedirs("videos/tmp", exist_ok=True)
os.makedirs("templates", exist_ok=True)

app.mount("/videos", StaticFiles(directory="videos"), name="videos")
templates = Jinja2Templates(directory="templates")


def _build_rate_limit_response(
    request: Request,
    message: str,
    retry_after: int = 900,
    login_tab: Optional[str] = None,
) -> Response:
    accept = (request.headers.get("accept") or "").lower()
    hdrs = {"Retry-After": str(retry_after)}
    if login_tab and "application/json" not in accept:
        return templates.TemplateResponse(
            request=request,
            name="login.html",
            context={"error": message, "active_tab": login_tab},
            status_code=429,
            headers=hdrs,
        )
    return JSONResponse({"detail": message}, status_code=429, headers=hdrs)


@app.middleware("http")
async def security_headers_seo_and_ratelimit_middleware(request: Request, call_next):
    # 1) 301-Weiterleitung von www. auf kanonische Hauptdomain
    raw_host = request.headers.get("x-forwarded-host") or request.headers.get("host") or ""
    clean_host = raw_host.split(",")[0].strip().split(":")[0].lower()
    if clean_host.startswith("www."):
        target_origin = CANONICAL_ORIGIN if clean_host == "www.packproofinspection.com" else f"https://{clean_host[4:]}"
        target_path = LEGACY_HTML_REDIRECTS.get(request.url.path, request.url.path)
        query_part = f"?{request.url.query}" if request.url.query else ""
        resp = RedirectResponse(url=f"{target_origin}{target_path}{query_part}", status_code=301)
        for h_key, h_val in SECURITY_RESPONSE_HEADERS.items():
            resp.headers[h_key] = h_val
        return resp

    path = request.url.path
    method = request.method.upper()
    client_ip = get_client_ip(request)

    # 2) Brute-Force-Schutz für POST /login (max. 5 Fehlversuche pro IP in 15 Min.)
    if method == "POST" and path == "/login":
        if login_failed_ip_limiter.is_blocked(client_ip):
            resp = _build_rate_limit_response(
                request,
                "Zu viele Anmeldeversuche. Bitte warten Sie 15 Minuten.",
                retry_after=900,
                login_tab="login",
            )
            for h_key, h_val in SECURITY_RESPONSE_HEADERS.items():
                resp.headers[h_key] = h_val
            return resp

        response = await call_next(request)
        if response.status_code >= 400 and response.status_code != 429:
            login_failed_ip_limiter.record(client_ip)
        for h_key, h_val in SECURITY_RESPONSE_HEADERS.items():
            response.headers[h_key] = h_val
        return response

    # 3) Spam-Schutz für POST /register (max. 5 Versuche pro IP in 15 Min.)
    if method == "POST" and path == "/register":
        if not register_ip_limiter.allow(client_ip):
            resp = _build_rate_limit_response(
                request,
                "Zu viele Registrierungsversuche. Bitte warten Sie 15 Minuten.",
                retry_after=900,
                login_tab="register",
            )
            for h_key, h_val in SECURITY_RESPONSE_HEADERS.items():
                resp.headers[h_key] = h_val
            return resp

    response = await call_next(request)
    for h_key, h_val in SECURITY_RESPONSE_HEADERS.items():
        response.headers[h_key] = h_val
    return response


# SessionMiddleware nach @app.middleware registrieren, damit Cookies sicher signiert werden (HttpOnly, SameSite=Lax, Secure, 12h Lifetime)
app.add_middleware(
    SessionMiddleware,
    secret_key=SECRET_KEY,
    max_age=int(PERMANENT_SESSION_LIFETIME.total_seconds()),
    same_site=SESSION_COOKIE_SAMESITE,
    https_only=SESSION_COOKIE_SECURE,
)

try:
    import auth
    # Synchronisiere interne Limiter in auth.py mit den zentralen 15-Minuten-Regeln in app.py
    if hasattr(auth, "login_limiter"):
        auth.login_limiter.max_requests = 1000
        auth.login_limiter.window_seconds = 900
    if hasattr(auth, "register_limiter"):
        auth.register_limiter.max_requests = 5
        auth.register_limiter.window_seconds = 900
    if hasattr(auth, "router"):
        app.include_router(auth.router)
except ImportError:
    pass


# ==========================================
# 4. ХЕЛПЕРЫ (ТАРИФЫ + ТРЕКИ + R2 + SHA-256)
# ==========================================
PLANS_CONFIG = {
    "free": {"label": "Free", "monthly_limit": 10, "r2_prefix": "free"},
    "pro": {"label": "Pro", "monthly_limit": 150, "r2_prefix": "pro"},
    "enterprise": {"label": "Enterprise", "monthly_limit": 2000, "r2_prefix": "enterprise"},
}

CARRIER_PATTERNS = [
    ("DHL", re.compile(r"^(\d{12}|\d{20}|[A-Z]{2}\d{9}[A-Z]{2})$")),
    ("UPS", re.compile(r"^1Z[A-Z0-9]{16}$")),
    ("DPD", re.compile(r"^\d{14}$")),
    ("Hermes", re.compile(r"^\d{11,14}$")),
    ("GLS", re.compile(r"^\d{11,12}$")),
]
ORDER_ID_PATTERN = re.compile(r"^[A-Z0-9\-_]{5,32}$")


def get_user_plan_config(user: Optional[User]) -> dict:
    if user and user.is_admin:
        return {"label": "Administrator", "monthly_limit": 999999, "r2_prefix": "admin"}
    plan_key = (user.plan if user and user.plan else "free").strip().lower()
    return PLANS_CONFIG.get(plan_key, PLANS_CONFIG["free"])


def validate_tracking_id(raw_code: str, is_order_id: bool = False) -> str:
    if not raw_code or not raw_code.strip():
        raise HTTPException(status_code=400, detail="Sendungsnummer erforderlich.")

    cleaned = re.sub(r"[\s\-]+", "", raw_code.strip().upper())
    if len(set(cleaned)) < 3:
        raise HTTPException(status_code=400, detail="Ungültige Nummer: Bitte geben Sie eine echte Sendungsnummer ein.")

    if is_order_id:
        order_cleaned = raw_code.strip().upper()
        if not ORDER_ID_PATTERN.match(order_cleaned):
            raise HTTPException(
                status_code=400,
                detail="Auftragsnummer muss 5–32 Zeichen lang sein (Buchstaben, Zahlen, Bindestrich).",
            )
        return order_cleaned

    for _, pattern in CARRIER_PATTERNS:
        if pattern.match(cleaned):
            return cleaned

    raise HTTPException(
        status_code=400,
        detail="Unbekanntes Format (erlaubt: DHL, Hermes, DPD, GLS, UPS) oder 'Auftragsnummer' wählen.",
    )


VIDEO_RETENTION_DAYS = 180


def get_r2_client(timeout_seconds: int = 5):
    return boto3.client(
        service_name="s3",
        endpoint_url=f"https://{R2_ACCOUNT_ID}.r2.cloudflarestorage.com",
        aws_access_key_id=R2_ACCESS_KEY,
        aws_secret_access_key=R2_SECRET_KEY,
        region_name="auto",
        config=BotoConfig(
            connect_timeout=timeout_seconds,
            read_timeout=timeout_seconds,
            retries={"max_attempts": 1},
        ),
    )


def detect_reference_info(tracking_id: str) -> dict:
    cleaned = re.sub(r"[\s\-]+", "", (tracking_id or "").strip().upper())
    matched_carriers = [name for name, pattern in CARRIER_PATTERNS if pattern.match(cleaned)]
    if matched_carriers:
        return {
            "type_label": "Sendungsnummer",
            "carrier_hint": " / ".join(matched_carriers),
            "is_order_id": False,
        }
    return {
        "type_label": "Auftragsnummer",
        "carrier_hint": "Bestell- / Referenznummer",
        "is_order_id": True,
    }


_ORDER_REF_PREFIXES = (
    "bestellnr", "bestellung", "auftrag", "auftragsnr", "order",
    "nr", "id", "ebay", "amazon", "paypal", "kleinanzeigen", "ref",
)


def _mask_email(token: str) -> str:
    local, domain = token.split("@", 1)
    masked_local = (local[0] + "***") if local else "***"
    if "." in domain:
        dom_name, tld = domain.rsplit(".", 1)
        masked_dom = (dom_name[0] + "***") if dom_name else "***"
        return f"{masked_local}@{masked_dom}.{tld}"
    return f"{masked_local}@{domain[0]}***" if domain else f"{masked_local}@***"


def _mask_surname(word: str) -> str:
    if len(word) <= 3:
        return word[0] + "***"
    return word[:2] + "***"


def _is_order_or_code_token(token: str) -> bool:
    if "@" in token:
        return False
    if any(ch.isdigit() for ch in token) or "#" in token:
        return True
    normalized = re.sub(r"[^a-zäöüß]", "", token.lower())
    return normalized in _ORDER_REF_PREFIXES


def mask_customer_ref_dsgvo(raw_ref: Optional[str]) -> Optional[str]:
    """Kürzt Kundendaten DSGVO-konform für das öffentliche Zertifikat (ohne vollständigen Klarnamen)."""
    if not raw_ref or not raw_ref.strip():
        return None

    parts = re.split(r"(\s*[/|;,]\s*)", raw_ref.strip())
    masked_parts = []

    for part in parts:
        if not part:
            continue
        if re.match(r"^\s*[/|;,]\s*$", part):
            masked_parts.append(f" {part.strip()} ")
            continue

        tokens = part.split()
        # Identify name-token indices (not emails, not order/number tokens)
        name_indices = [
            idx for idx, tok in enumerate(tokens)
            if "@" not in tok and not _is_order_or_code_token(tok) and re.search(r"[A-Za-zÄÖÜäöüß]", tok)
        ]

        out_tokens = []
        for idx, tok in enumerate(tokens):
            if "@" in tok:
                out_tokens.append(_mask_email(tok))
            elif idx in name_indices:
                pos_in_names = name_indices.index(idx)
                clean_letters = re.sub(r"[^A-Za-zÄÖÜäöüß\-]", "", tok)
                if not clean_letters:
                    out_tokens.append(tok)
                elif len(name_indices) >= 2 and pos_in_names < len(name_indices) - 1:
                    # First/middle name -> Initial (e.g., "Max" -> "M.")
                    out_tokens.append(f"{clean_letters[0]}.")
                else:
                    # Surname or single name -> "Mu***"
                    out_tokens.append(_mask_surname(clean_letters))
            else:
                out_tokens.append(tok)

        masked_parts.append(" ".join(out_tokens))

    result = "".join(masked_parts).strip()
    return result or None


def check_video_available(video_url: Optional[str]) -> bool:
    """Prüft, ob die Videodatei im Cloudflare R2 oder lokalen Speicher noch abrufbar ist."""
    if not video_url or not video_url.strip():
        return False

    url = video_url.strip()

    if url.startswith("/videos/"):
        rel_path = url[len("/videos/"):].lstrip("/")
        base_dir = os.path.abspath("videos")
        local_path = os.path.abspath(os.path.join(base_dir, rel_path))
        if not local_path.startswith(base_dir + os.sep):
            return False
        return os.path.isfile(local_path) and os.path.getsize(local_path) > 0

    public_base = R2_PUBLIC_URL.rstrip("/")
    if R2_ACCOUNT_ID and R2_ACCESS_KEY and R2_SECRET_KEY and public_base and url.startswith(public_base + "/"):
        r2_key = url[len(public_base) + 1:]
        try:
            s3 = get_r2_client(timeout_seconds=3)
            s3.head_object(Bucket=R2_BUCKET_NAME, Key=r2_key)
            return True
        except ClientError as exc:
            error_code = str(exc.response.get("Error", {}).get("Code", ""))
            status_code = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
            if status_code == 404 or error_code in ("404", "NoSuchKey", "NotFound"):
                return False
            return True
        except Exception:
            return True

    if url.startswith("http://") or url.startswith("https://"):
        try:
            resp = requests.head(url, timeout=3, allow_redirects=True)
            if resp.status_code in (404, 410):
                return False
            if 200 <= resp.status_code < 400:
                return True
            return False
        except Exception:
            return True

    return False


def format_certificate_timestamps(created_at: Optional[datetime]) -> dict:
    if not created_at:
        return {
            "utc_display": "Nicht verfügbar",
            "utc_iso": "",
            "berlin_display": None,
            "expires_at_utc": None,
            "expires_at_display": None,
            "age_expired": False,
            "days_remaining": 0,
        }

    if created_at.tzinfo is not None:
        created_utc = created_at.astimezone(timezone.utc).replace(tzinfo=None)
    else:
        created_utc = created_at

    now_utc = datetime.utcnow()
    expires_at_utc = created_utc + timedelta(days=VIDEO_RETENTION_DAYS)
    age_expired = now_utc >= expires_at_utc
    remaining_seconds = (expires_at_utc - now_utc).total_seconds()
    days_remaining = int((remaining_seconds + 86399) // 86400) if remaining_seconds > 0 else 0

    berlin_display = None
    expires_at_display = expires_at_utc.strftime("%d.%m.%Y")
    try:
        berlin_tz = ZoneInfo("Europe/Berlin")
        created_berlin = created_utc.replace(tzinfo=timezone.utc).astimezone(berlin_tz)
        tz_abbr = created_berlin.tzname() or "MEZ"
        tz_de = {"CET": "MEZ", "CEST": "MESZ"}.get(tz_abbr, tz_abbr)
        berlin_display = f"{created_berlin.strftime('%d.%m.%Y — %H:%M:%S')} {tz_de}"
        expires_berlin = expires_at_utc.replace(tzinfo=timezone.utc).astimezone(berlin_tz)
        expires_at_display = expires_berlin.strftime("%d.%m.%Y")
    except ZoneInfoNotFoundError:
        pass

    return {
        "utc_display": f"{created_utc.strftime('%d.%m.%Y — %H:%M:%S')} UTC",
        "utc_iso": created_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "berlin_display": berlin_display,
        "expires_at_utc": expires_at_utc,
        "expires_at_display": expires_at_display,
        "age_expired": age_expired,
        "days_remaining": days_remaining,
    }


def upload_bytes_to_storage(file_bytes: bytes, filename: str, content_type: str) -> str:
    if R2_ACCOUNT_ID and R2_ACCESS_KEY and R2_SECRET_KEY and R2_PUBLIC_URL:
        s3 = get_r2_client(timeout_seconds=30)
        s3.put_object(
            Bucket=R2_BUCKET_NAME,
            Key=filename,
            Body=file_bytes,
            ContentType=content_type,
        )
        return f"{R2_PUBLIC_URL.rstrip('/')}/{filename}"
    else:
        local_path = os.path.join("videos", filename)
        os.makedirs(os.path.dirname(local_path), exist_ok=True)
        with open(local_path, "wb") as f:
            f.write(file_bytes)
        return f"/videos/{filename}"


def safe_tmp_path(tracking_id: str) -> str:
    safe_name = hashlib.sha256(tracking_id.strip().encode("utf-8")).hexdigest()[:24]
    return os.path.join("videos", "tmp", f"unbox_{safe_name}.webm")


def get_uploaded_chunk_count(tracking_id: str) -> int:
    meta_path = safe_tmp_path(tracking_id) + ".meta"
    if not os.path.exists(meta_path):
        return 0
    try:
        with open(meta_path, "r", encoding="utf-8") as f:
            return int(f.read().strip() or "0")
    except Exception:
        return 0


def set_uploaded_chunk_count(tracking_id: str, count: int) -> None:
    meta_path = safe_tmp_path(tracking_id) + ".meta"
    with open(meta_path, "w", encoding="utf-8") as f:
        f.write(str(count))


# ==========================================
# 4b. RFC 3161 TSA (UNABHÄNGIGER ZEITSTEMPEL)
# ==========================================
TSA_PROVIDERS = [
    ("DigiCert TSA", "http://timestamp.digicert.com"),
    ("FreeTSA", "https://freetsa.org/tsr"),
]
TSA_TIMEOUT_SECONDS = 3.5


def _der_len(length: int) -> bytes:
    if length < 0x80:
        return bytes([length])
    raw = length.to_bytes((length.bit_length() + 7) // 8, "big")
    return bytes([0x80 | len(raw)]) + raw


def _der_tlv(tag: int, value: bytes) -> bytes:
    return bytes([tag]) + _der_len(len(value)) + value


def build_rfc3161_timestamp_req(sha256_hex: str) -> bytes:
    """Erstellt ein standardkonformes RFC-3161-DER-Paket (TimeStampReq) für SHA-256 (OID 2.16.840.1.101.3.4.2.1)."""
    digest_bytes = bytes.fromhex(sha256_hex.strip())
    if len(digest_bytes) != 32:
        raise ValueError("SHA-256 Digest muss exakt 32 Bytes lang sein.")

    # OID 2.16.840.1.101.3.4.2.1 (id-sha256) + NULL
    oid_sha256 = b"\x06\x09\x60\x86\x48\x01\x65\x03\x04\x02\x01"
    alg_id = _der_tlv(0x30, oid_sha256 + b"\x05\x00")
    hashed_msg = _der_tlv(0x04, digest_bytes)
    message_imprint = _der_tlv(0x30, alg_id + hashed_msg)

    version_v1 = b"\x02\x01\x01"
    nonce_raw = secrets.token_bytes(8)
    if nonce_raw[0] & 0x80:
        nonce_raw = b"\x00" + nonce_raw
    nonce_tlv = _der_tlv(0x02, nonce_raw)
    cert_req_true = b"\x01\x01\xff"

    return _der_tlv(0x30, version_v1 + message_imprint + nonce_tlv + cert_req_true)


def _is_valid_rfc3161_granted_response(tsr_bytes: bytes) -> bool:
    """Prüft minimalen ASN.1-DER-Aufbau einer akzeptierten TimeStampResp (PKIStatus 0 oder 1)."""
    if not tsr_bytes or len(tsr_bytes) < 64 or tsr_bytes[0] != 0x30:
        return False
    # Parse outer SEQUENCE header
    idx = 1
    if tsr_bytes[idx] & 0x80:
        len_octets = tsr_bytes[idx] & 0x7F
        idx += 1 + len_octets
    else:
        idx += 1
    if idx >= len(tsr_bytes) or tsr_bytes[idx] != 0x30:  # PKIStatusInfo SEQUENCE
        return False
    idx += 1
    if tsr_bytes[idx] & 0x80:
        len_octets = tsr_bytes[idx] & 0x7F
        idx += 1 + len_octets
    else:
        idx += 1
    # PKIStatus INTEGER (0 = granted, 1 = grantedWithMods)
    if idx + 2 >= len(tsr_bytes) or tsr_bytes[idx] != 0x02 or tsr_bytes[idx + 1] != 0x01:
        return False
    return tsr_bytes[idx + 2] in (0, 1)


def request_rfc3161_timestamp(sha256_hex: str) -> tuple[Optional[str], Optional[str], Optional[datetime]]:
    """Fordert einen RFC-3161-Zeitstempel bei DigiCert TSA (Fallback: FreeTSA) an. Fehler blockieren den Upload nie."""
    try:
        tsq_der = build_rfc3161_timestamp_req(sha256_hex)
    except Exception:
        return None, None, None

    headers = {
        "Content-Type": "application/timestamp-query",
        "Accept": "application/timestamp-reply",
    }

    for provider_name, url in TSA_PROVIDERS:
        try:
            resp = requests.post(url, data=tsq_der, headers=headers, timeout=TSA_TIMEOUT_SECONDS)
            if resp.status_code == 200 and _is_valid_rfc3161_granted_response(resp.content):
                token_b64 = base64.b64encode(resp.content).decode("ascii")
                return token_b64, provider_name, datetime.utcnow()
        except Exception:
            continue

    return None, None, None


# ==========================================
# 5. МАРШРУТЫ СТРАНИЦ И API
# ==========================================

@app.get("/robots.txt", include_in_schema=False)
async def robots_txt():
    content = (
        "User-agent: *\n"
        "Allow: /\n"
        "Allow: /login\n"
        "Allow: /verify\n"
        "Allow: /datenschutz\n"
        "Allow: /impressum\n"
        "Disallow: /app\n"
        "Disallow: /inspection\n"
        "Disallow: /admin\n"
        "Disallow: /report\n"
        "Disallow: /api/\n"
        "\n"
        "Sitemap: https://packproofinspection.com/sitemap.xml\n"
    )
    return Response(content=content, media_type="text/plain; charset=utf-8")


@app.get("/sitemap.xml", include_in_schema=False)
async def sitemap_xml():
    xml_content = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        '  <url>\n'
        '    <loc>https://packproofinspection.com/</loc>\n'
        '    <changefreq>weekly</changefreq>\n'
        '    <priority>1.0</priority>\n'
        '  </url>\n'
        '  <url>\n'
        '    <loc>https://packproofinspection.com/login</loc>\n'
        '    <changefreq>monthly</changefreq>\n'
        '    <priority>0.8</priority>\n'
        '  </url>\n'
        '  <url>\n'
        '    <loc>https://packproofinspection.com/verify</loc>\n'
        '    <changefreq>monthly</changefreq>\n'
        '    <priority>0.8</priority>\n'
        '  </url>\n'
        '  <url>\n'
        '    <loc>https://packproofinspection.com/datenschutz</loc>\n'
        '    <changefreq>monthly</changefreq>\n'
        '    <priority>0.5</priority>\n'
        '  </url>\n'
        '  <url>\n'
        '    <loc>https://packproofinspection.com/impressum</loc>\n'
        '    <changefreq>monthly</changefreq>\n'
        '    <priority>0.5</priority>\n'
        '  </url>\n'
        '</urlset>\n'
    )
    return Response(content=xml_content, media_type="application/xml")


@app.get("/index.html", include_in_schema=False)
@app.get("/en/index.html", include_in_schema=False)
async def redirect_legacy_index(request: Request):
    query_part = f"?{request.url.query}" if request.url.query else ""
    return RedirectResponse(url=f"/{query_part}", status_code=301)


@app.get("/manifest.json")
async def pwa_manifest():
    manifest_data = {
        "name": "PackProof Inspection",
        "short_name": "PackProof",
        "description": "Revisionssicherer Verpackungs- und Retourennachweis für Online-Händler",
        "start_url": "/app",
        "scope": "/",
        "display": "standalone",
        "orientation": "portrait-primary",
        "background_color": "#0b1120",
        "theme_color": "#0b1120",
        "lang": "de",
        "icons": [
            {
                "src": "/ppi-icon.svg",
                "sizes": "192x192 512x512",
                "type": "image/svg+xml",
                "purpose": "any maskable",
            }
        ],
    }
    return JSONResponse(
        content=manifest_data,
        media_type="application/manifest+json",
        headers={"Cache-Control": "public, max-age=3600"},
    )


@app.get("/ppi-icon.svg")
async def pwa_icon_svg():
    svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 512 512">'
        '<rect width="512" height="512" rx="112" fill="#0b1120"/>'
        '<rect x="28" y="28" width="456" height="456" rx="92" fill="#0f172a" stroke="#22c55e" stroke-width="14"/>'
        '<path d="M256 96L388 152V252C388 338 331 402 256 428C181 402 124 338 124 252V152L256 96Z" '
        'fill="#052e16" stroke="#22c55e" stroke-width="14" stroke-linejoin="round"/>'
        '<text x="256" y="284" text-anchor="middle" font-family="Arial,Helvetica,sans-serif" '
        'font-weight="900" font-size="96" fill="#4ade80" letter-spacing="4">PPI</text>'
        '</svg>'
    )
    return Response(
        content=svg,
        media_type="image/svg+xml",
        headers={"Cache-Control": "public, max-age=86400"},
    )


@app.get("/", response_class=HTMLResponse)
async def index(request: Request, ref: Optional[str] = None, db: Session = Depends(get_db)):
    if ref and ref.strip():
        request.session["pending_ref"] = ref.strip().upper()[:32]

    hashed_videos_count = 0
    dispute_records_count = 0
    registered_sellers_count = 0
    try:
        packing_hashed = db.query(Inspection).filter(Inspection.packing_sha256.isnot(None)).count()
        retoure_hashed = db.query(Inspection).filter(Inspection.retoure_sha256.isnot(None)).count()
        hashed_videos_count = packing_hashed + retoure_hashed
        dispute_records_count = (
            db.query(Inspection)
            .filter(
                (Inspection.status == "disputed")
                | ((Inspection.dispute_note.isnot(None)) & (Inspection.dispute_note != ""))
            )
            .count()
        )
        registered_sellers_count = db.query(User).count()
    except Exception:
        pass

    is_logged_in = bool(request.session.get("user_id"))
    return templates.TemplateResponse(
        request=request,
        name="index.html",
        context={
            "is_logged_in": is_logged_in,
            "cta_url": "/inspection" if is_logged_in else "/login",
            "show_live_stats": hashed_videos_count >= 100,
            "hashed_videos_count": hashed_videos_count,
            "dispute_records_count": dispute_records_count,
            "registered_sellers_count": registered_sellers_count,
            "retention_days": VIDEO_RETENTION_DAYS,
        },
    )


@app.get("/app", response_class=HTMLResponse)
async def user_dashboard(request: Request, db: Session = Depends(get_db)):
    user_id = request.session.get("user_id")
    if not user_id:
        return RedirectResponse(url="/login", status_code=303)

    user = db.query(User).filter(User.id == user_id).first()
    if not user:
        request.session.clear()
        return RedirectResponse(url="/login", status_code=303)

    dirty = False
    if ensure_user_admin_privileges(db, user):
        dirty = True
    if not user.referral_code:
        user.referral_code = generate_referral_code(db)
        dirty = True
    if dirty:
        db.commit()
    request.session["is_admin"] = bool(user.is_admin)

    inspections = (
        db.query(Inspection)
        .filter(Inspection.user_id == user.id)
        .order_by(Inspection.created_at.desc())
        .all()
    )
    pins_backfilled = False
    for item in inspections:
        if not re.fullmatch(r"\d{6}", (item.verify_pin or "").strip()):
            item.verify_pin = generate_verify_pin()
            pins_backfilled = True
    if pins_backfilled:
        db.commit()
    month_start = datetime.utcnow().replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    monthly_used = (
        db.query(Inspection)
        .filter(Inspection.user_id == user.id, Inspection.created_at >= month_start)
        .count()
    )

    quota = get_user_quota_summary(user)
    referred_count = db.query(User).filter(User.referred_by_id == user.id).count()
    paid_referrals_count = (
        db.query(User)
        .filter(User.referred_by_id == user.id, User.referral_bonus_paid == True)
        .count()
    )
    referral_url = f"{APP_BASE_URL.rstrip('/')}/login?ref={quote(user.referral_code, safe='')}"
    role_label = "Administrator" if user.is_admin else user.plan
    company_name = (getattr(user, "company_name", None) or request.session.get("company_name") or "").strip()
    label_brand_line = f"Dokumentiert mit PPI • {company_name}" if company_name else "Dokumentiert mit PPI • PackProof Inspection"

    return templates.TemplateResponse(
        request=request,
        name="dashboard.html",
        context={
            "user": user,
            "email": user.email,
            "role": role_label,
            "plan_display": quota["plan_display"],
            "is_admin": bool(user.is_admin),
            "inspections": inspections,
            "monthly_used": monthly_used,
            "quota": quota,
            "referral_code": user.referral_code,
            "referral_url": referral_url,
            "referred_count": referred_count,
            "paid_referrals_count": paid_referrals_count,
            "retention_days": VIDEO_RETENTION_DAYS,
            "label_brand_line": label_brand_line,
        },
    )


@app.post("/api/promo/redeem")
async def redeem_promo_code(
    request: Request,
    code: str = Form(...),
    db: Session = Depends(get_db),
):
    client_ip = get_client_ip(request)
    if not promo_ip_limiter.allow(client_ip):
        raise HTTPException(
            status_code=429,
            detail="Zu viele Einlöseversuche. Bitte warten Sie 15 Minuten.",
            headers={"Retry-After": "900"},
        )

    user_id = request.session.get("user_id")
    if not user_id:
        raise HTTPException(status_code=401, detail="Bitte melden Sie sich an, um einen Promo-Code einzulösen.")

    user = db.query(User).filter(User.id == user_id).first()
    if not user:
        raise HTTPException(status_code=401, detail="Benutzer nicht gefunden.")

    clean_code = (code or "").strip().upper()
    if not clean_code:
        raise HTTPException(status_code=400, detail="Bitte geben Sie einen gültigen Promo-Code ein.")

    promo = db.query(PromoCode).filter(PromoCode.code == clean_code).first()
    if not promo:
        raise HTTPException(status_code=404, detail="Ungültiger Promo-Code. Bitte prüfen Sie die Schreibweise.")

    now_utc = datetime.utcnow()
    if promo.expires_at:
        exp = promo.expires_at.replace(tzinfo=None) if promo.expires_at.tzinfo else promo.expires_at
        if exp < now_utc:
            raise HTTPException(status_code=400, detail="Dieser Promo-Code ist leider bereits abgelaufen.")

    if int(promo.used_count or 0) >= int(promo.max_uses or 1):
        raise HTTPException(status_code=400, detail="Das Einlöselimit dieses Promo-Codes wurde bereits erreicht.")

    already_used = (
        db.query(PromoRedemption)
        .filter(PromoRedemption.user_id == user.id, PromoRedemption.promo_id == promo.id)
        .first()
    )
    if already_used:
        raise HTTPException(status_code=409, detail="Sie haben diesen Promo-Code bereits eingelöst.")

    if promo.bonus_type == "credits":
        user.video_credits = int(user.video_credits or 0) + int(promo.bonus_value)
        success_msg = f"Promo-Code {promo.code} eingelöst: +{promo.bonus_value} Prüfungen wurden Ihrem Konto gutgeschrieben."
    elif promo.bonus_type == "days":
        current_until = None
        if user.unlimited_until:
            current_until = user.unlimited_until.replace(tzinfo=None) if user.unlimited_until.tzinfo else user.unlimited_until
        base_dt = current_until if (current_until and current_until > now_utc) else now_utc
        user.unlimited_until = base_dt + timedelta(days=int(promo.bonus_value))
        success_msg = (
            f"Promo-Code {promo.code} eingelöst: Unbegrenzter Pro-Zugang für +{promo.bonus_value} Tage "
            f"(aktiv bis {user.unlimited_until.strftime('%d.%m.%Y')}) freigeschaltet."
        )
    else:
        raise HTTPException(status_code=400, detail="Unbekannter Promo-Code-Typ.")

    promo.used_count = int(promo.used_count or 0) + 1
    db.add(PromoRedemption(user_id=user.id, promo_id=promo.id))
    db.commit()
    db.refresh(user)

    quota = get_user_quota_summary(user)
    return JSONResponse({
        "success": True,
        "message": success_msg,
        "quota": quota,
    })


@app.get("/inspection", response_class=HTMLResponse)
async def inspection_page(
    request: Request,
    mode: Optional[str] = None,
    tracking_id: Optional[str] = None,
    db: Session = Depends(get_db),
):
    active_mode = "retoure" if (mode or "").strip().lower() == "retoure" else "packing"
    prefill_tracking = (tracking_id or "").strip()
    existing_inspection = None
    retoure_already_done = False
    retoure_error = None

    user_id = request.session.get("user_id")
    user = db.query(User).filter(User.id == user_id).first() if user_id else None
    if user and ensure_user_admin_privileges(db, user):
        db.commit()
        request.session["is_admin"] = bool(user.is_admin)

    if active_mode == "retoure":
        if not user:
            request.session.clear()
            return RedirectResponse(url="/login", status_code=303)

        if not prefill_tracking:
            retoure_error = "Keine Sendungs- oder Auftragsnummer für die Retouren-Eingangsprüfung angegeben."
        else:
            found = db.query(Inspection).filter(Inspection.tracking_id == prefill_tracking).first()
            if not found:
                retoure_error = f"Sendung #{prefill_tracking} wurde nicht gefunden."
            elif found.user_id != user.id and not user.is_admin:
                retoure_error = "Zugriff verweigert: Diese Sendung gehört zu einem anderen Konto."
            elif not found.packing_video_url:
                retoure_error = f"Für #{found.tracking_id} liegt noch kein Ausgangs-Verpackungsvideo vor."
            else:
                existing_inspection = found
                prefill_tracking = found.tracking_id
                retoure_already_done = bool(found.retoure_video_url)

    quota = get_user_quota_summary(user) if user else None
    quota_exhausted = bool(user and not quota["can_record"])

    return templates.TemplateResponse(
        request=request,
        name="inspection.html",
        context={
            "user": user,
            "mode": active_mode,
            "prefill_tracking_id": prefill_tracking,
            "existing_inspection": existing_inspection,
            "retoure_already_done": retoure_already_done,
            "retoure_error": retoure_error,
            "quota": quota,
            "quota_exhausted": quota_exhausted,
        },
    )


@app.get("/api/check-tracking")
async def check_tracking_availability(
    request: Request,
    tracking_id: str,
    is_order_id: bool = False,
    mode: str = "packing",
    db: Session = Depends(get_db),
):
    user_id = request.session.get("user_id")
    if not user_id:
        raise HTTPException(status_code=401, detail="Bitte melden Sie sich an, um eine Prüfung zu erstellen.")

    user = db.query(User).filter(User.id == user_id).first()
    if not user:
        raise HTTPException(status_code=401, detail="Benutzer nicht gefunden.")

    if not tracking_check_limiter.allow(f"user:{user.id}"):
        raise HTTPException(
            status_code=429,
            detail="Zu viele Prüfungsanfragen pro Minute. Bitte warten Sie einen Moment.",
            headers={"Retry-After": "60"},
        )

    if not user_can_record(user):
        raise HTTPException(
            status_code=403,
            detail="Ihr Prüfkontingent ist aufgebraucht (0 Prüfungen verfügbar). Bitte lösen Sie im Dashboard einen Promo-Code ein oder empfehlen Sie PackProof weiter.",
        )

    active_mode = (mode or "packing").strip().lower()
    if active_mode == "retoure":
        clean_id = tracking_id.strip()
        existing = db.query(Inspection).filter(Inspection.tracking_id == clean_id).first()
        if not existing:
            raise HTTPException(status_code=404, detail="Ursprüngliche Sendung nicht gefunden.")
        if existing.user_id != user.id and not user.is_admin:
            raise HTTPException(status_code=403, detail="Zugriff verweigert.")
        encoded_id = quote(existing.tracking_id, safe="")
        return JSONResponse({
            "tracking_id": existing.tracking_id,
            "exists": True,
            "retoure_exists": bool(existing.retoure_video_url),
            "report_url": f"/report/{encoded_id}",
            "customer_ref": existing.customer_ref or "",
        })

    clean_id = validate_tracking_id(tracking_id, is_order_id=is_order_id)
    existing = db.query(Inspection).filter(Inspection.tracking_id == clean_id).first()
    encoded_id = quote(clean_id, safe="")
    return JSONResponse({
        "tracking_id": clean_id,
        "exists": existing is not None,
        "report_url": f"/report/{encoded_id}" if existing else None,
    })


def resolve_video_extension_and_mime(upload: UploadFile) -> tuple[str, str]:
    raw_ct = (upload.content_type or "").lower()
    raw_name = (upload.filename or "").lower()
    if "mp4" in raw_ct or raw_name.endswith(".mp4") or raw_name.endswith(".m4v"):
        return "mp4", "video/mp4"
    return "webm", "video/webm"


@app.post("/api/upload")
async def upload_packing_video(
    request: Request,
    file: UploadFile = File(...),
    tracking_id: str = Form(...),
    secret_pin: Optional[str] = Form(None),
    is_order_id: bool = Form(False),
    client_sha256: Optional[str] = Form(None),
    customer_ref: Optional[str] = Form(None),
    db: Session = Depends(get_db),
):
    user_id = request.session.get("user_id")
    if not user_id:
        raise HTTPException(status_code=401, detail="Bitte melden Sie sich an, um eine Prüfung zu erstellen.")

    user = db.query(User).filter(User.id == user_id).first()
    if not user:
        raise HTTPException(status_code=401, detail="Benutzer nicht gefunden.")

    if not upload_rate_limiter.allow(f"user:{user.id}"):
        raise HTTPException(
            status_code=429,
            detail="Zu viele Video-Uploads pro Minute. Bitte warten Sie einen Moment.",
            headers={"Retry-After": "60"},
        )

    clean_id = validate_tracking_id(tracking_id, is_order_id=is_order_id)
    clean_customer_ref = customer_ref.strip()[:255] if customer_ref and customer_ref.strip() else None
    encoded_id = quote(clean_id, safe="")
    report_path = f"/report/{encoded_id}"
    certificate_url = f"{APP_BASE_URL.rstrip('/')}{report_path}"

    existing = db.query(Inspection).filter(Inspection.tracking_id == clean_id).first()
    if existing:
        # Idempotenter Retry nach Verbindungsabbruch: gleicher Verkäufer + identischer SHA-256-Hash
        if (
            existing.user_id == user.id
            and client_sha256
            and existing.packing_sha256
            and existing.packing_sha256.lower() == client_sha256.strip().lower()
        ):
            pin_val = ensure_inspection_verify_pin(db, existing, commit=True)
            return JSONResponse({
                "success": True,
                "tracking_id": existing.tracking_id,
                "verify_pin": pin_val,
                "verify_url": f"{CANONICAL_ORIGIN}/verify?order={encoded_id}",
                "sha256": existing.packing_sha256,
                "report_url": report_path,
                "certificate_url": certificate_url,
                "already_sealed": True,
                "quota": get_user_quota_summary(user),
            })
        raise HTTPException(
            status_code=409,
            detail="Für diese Sendungs- oder Auftragsnummer existiert bereits ein versiegelter Verpackungsnachweis. Eine Überschreibung ist ausgeschlossen.",
        )

    if not user_can_record(user):
        raise HTTPException(
            status_code=403,
            detail="Ihr Prüfkontingent ist aufgebraucht (0 Prüfungen verfügbar). Bitte lösen Sie im Dashboard einen Promo-Code ein oder laden Sie einen Kollegen per Empfehlungslink ein.",
        )

    plan_cfg = get_user_plan_config(user)
    video_bytes = await file.read()
    if not video_bytes:
        raise HTTPException(status_code=400, detail="Leere Videodatei: Keine Aufnahmedaten empfangen.")

    sha256_hash = hashlib.sha256(video_bytes).hexdigest()
    if client_sha256 and client_sha256.strip().lower() != sha256_hash:
        raise HTTPException(
            status_code=400,
            detail="Integritätsprüfung fehlgeschlagen: Der übertragene Videostream stimmt nicht mit dem lokalen SHA-256-Prüfwert überein.",
        )

    ext, video_mime = resolve_video_extension_and_mime(file)
    filename = f"{plan_cfg['r2_prefix']}/pack_{clean_id}_{uuid.uuid4().hex[:6]}.{ext}"
    video_url = upload_bytes_to_storage(video_bytes, filename, video_mime)

    # Unabhängiger RFC-3161-Zeitstempel (nicht-blockierend; bei Ausfall wird Video trotzdem gespeichert)
    tsa_token_b64, tsa_provider, tsa_stamped_at = await run_in_threadpool(request_rfc3161_timestamp, sha256_hash)

    pin_val = generate_verify_pin()
    new_item = Inspection(
        tracking_id=clean_id,
        user_id=user.id,
        secret_pin=(secret_pin.strip() if secret_pin else ""),
        verify_pin=pin_val,
        customer_ref=clean_customer_ref,
        packing_video_url=video_url,
        packing_sha256=sha256_hash,
        tsa_token_b64=tsa_token_b64,
        tsa_provider=tsa_provider,
        tsa_stamped_at=tsa_stamped_at,
        status="verified",
    )
    db.add(new_item)
    db.flush()

    ref_result = consume_credit_and_process_referral(user, db)
    db.commit()
    db.refresh(user)

    return JSONResponse({
        "success": True,
        "tracking_id": clean_id,
        "verify_pin": pin_val,
        "verify_url": f"{CANONICAL_ORIGIN}/verify?order={encoded_id}",
        "sha256": sha256_hash,
        "tsa_verified": bool(tsa_token_b64),
        "tsa_provider": tsa_provider,
        "report_url": report_path,
        "certificate_url": certificate_url,
        "referral_bonus_awarded": ref_result["referral_bonus_awarded"],
        "referral_bonus_credits": ref_result["bonus_credits"],
        "quota": get_user_quota_summary(user),
    })


@app.post("/api/upload-retoure")
async def upload_retoure_video(
    request: Request,
    file: UploadFile = File(...),
    tracking_id: str = Form(...),
    client_sha256: Optional[str] = Form(None),
    db: Session = Depends(get_db),
):
    user_id = request.session.get("user_id")
    if not user_id:
        raise HTTPException(status_code=401, detail="Bitte melden Sie sich an, um eine Retouren-Prüfung zu speichern.")

    user = db.query(User).filter(User.id == user_id).first()
    if not user:
        raise HTTPException(status_code=401, detail="Benutzer nicht gefunden.")

    if not upload_rate_limiter.allow(f"user:{user.id}"):
        raise HTTPException(
            status_code=429,
            detail="Zu viele Video-Uploads pro Minute. Bitte warten Sie einen Moment.",
            headers={"Retry-After": "60"},
        )

    clean_id = tracking_id.strip()
    inspection = db.query(Inspection).filter(Inspection.tracking_id == clean_id).first()
    if not inspection:
        raise HTTPException(status_code=404, detail="Ursprüngliche Sendung nicht gefunden.")

    if inspection.user_id != user.id and not user.is_admin:
        raise HTTPException(status_code=403, detail="Zugriff verweigert: Diese Sendung gehört zu einem anderen Konto.")

    if not inspection.packing_video_url:
        raise HTTPException(status_code=400, detail="Für diese Sendung existiert noch kein Ausgangs-Verpackungsvideo.")

    encoded_id = quote(inspection.tracking_id, safe="")
    report_path = f"/report/{encoded_id}"
    certificate_url = f"{APP_BASE_URL.rstrip('/')}{report_path}"

    # Ein-Take-Sperre für Retouren (max. 1 Retouren-Video pro Sendung)
    if inspection.retoure_video_url:
        if (
            client_sha256
            and inspection.retoure_sha256
            and inspection.retoure_sha256.lower() == client_sha256.strip().lower()
        ):
            return JSONResponse({
                "success": True,
                "mode": "retoure",
                "tracking_id": inspection.tracking_id,
                "sha256": inspection.retoure_sha256,
                "report_url": report_path,
                "certificate_url": certificate_url,
                "already_sealed": True,
                "quota": get_user_quota_summary(user),
            })
        raise HTTPException(
            status_code=409,
            detail="Für diese Sendung existiert bereits eine versiegelte Retouren-Eingangsprüfung. Eine Überschreibung ist ausgeschlossen.",
        )

    if not user_can_record(user):
        raise HTTPException(
            status_code=403,
            detail="Ihr Prüfkontingent ist aufgebraucht (0 Prüfungen verfügbar). Bitte lösen Sie im Dashboard einen Promo-Code ein oder nutzen Sie Ihren Empfehlungslink.",
        )

    video_bytes = await file.read()
    if not video_bytes:
        raise HTTPException(status_code=400, detail="Leere Videodatei: Keine Aufnahmedaten empfangen.")

    sha256_hash = hashlib.sha256(video_bytes).hexdigest()
    if client_sha256 and client_sha256.strip().lower() != sha256_hash:
        raise HTTPException(
            status_code=400,
            detail="Integritätsprüfung fehlgeschlagen: Der übertragene Videostream stimmt nicht mit dem lokalen SHA-256-Prüfwert überein.",
        )

    owner = db.query(User).filter(User.id == inspection.user_id).first() if inspection.user_id else user
    plan_cfg = get_user_plan_config(owner)
    ext, video_mime = resolve_video_extension_and_mime(file)
    filename = f"{plan_cfg['r2_prefix']}/retoure_{inspection.tracking_id}_{uuid.uuid4().hex[:6]}.{ext}"
    video_url = upload_bytes_to_storage(video_bytes, filename, video_mime)

    ensure_inspection_verify_pin(db, inspection, commit=False)
    inspection.retoure_video_url = video_url
    inspection.retoure_sha256 = sha256_hash
    inspection.retoure_created_at = datetime.utcnow()
    db.flush()

    ref_result = consume_credit_and_process_referral(user, db)
    db.commit()
    db.refresh(user)

    return JSONResponse({
        "success": True,
        "mode": "retoure",
        "tracking_id": inspection.tracking_id,
        "verify_pin": inspection.verify_pin,
        "verify_url": f"{CANONICAL_ORIGIN}/verify?order={encoded_id}",
        "sha256": sha256_hash,
        "report_url": report_path,
        "certificate_url": certificate_url,
        "referral_bonus_awarded": ref_result["referral_bonus_awarded"],
        "referral_bonus_credits": ref_result["bonus_credits"],
        "quota": get_user_quota_summary(user),
    })

@app.get("/api/qr-verify")
async def get_universal_verify_qr():
    """Hochkontrast-QR-Code (ErrorCorrectionLevel.H) für universelle A4-Etiketten -> https://packproofinspection.com/verify."""
    qr = qrcode.QRCode(
        version=None,
        error_correction=qrcode.constants.ERROR_CORRECT_H,
        box_size=16,
        border=2,
    )
    qr.add_data(f"{CANONICAL_ORIGIN}/verify")
    qr.make(fit=True)
    img = qr.make_image(fill_color="black", back_color="white")

    buf = io.BytesIO()
    img.save(buf, format="PNG")
    png_bytes = buf.getvalue()
    return Response(
        content=png_bytes,
        media_type="image/png",
        headers={"Cache-Control": "public, max-age=86400"},
    )


@app.get("/api/qr/{tracking_id}")
async def get_qr_image(tracking_id: str, target: Optional[str] = None):
    encoded_id = quote(tracking_id.strip(), safe="")
    qr_target_url = f"{CANONICAL_ORIGIN}/verify?order={encoded_id}"
    qr = qrcode.QRCode(version=None, error_correction=qrcode.constants.ERROR_CORRECT_H, box_size=12, border=2)
    qr.add_data(qr_target_url)
    qr.make(fit=True)
    img = qr.make_image(fill_color="black", back_color="white")

    buf = io.BytesIO()
    img.save(buf, format="PNG")
    buf.seek(0)
    return StreamingResponse(buf, media_type="image/png")


@app.get("/api/verify/{tracking_id}")
async def get_verify_data(tracking_id: str, db: Session = Depends(get_db)):
    clean_id = tracking_id.strip()
    inspection = db.query(Inspection).filter(Inspection.tracking_id == clean_id).first()
    if not inspection:
        raise HTTPException(status_code=404, detail="Sendung nicht gefunden")

    tmp_file = safe_tmp_path(clean_id)
    partial_url = None
    if os.path.exists(tmp_file) and os.path.getsize(tmp_file) > 0 and not inspection.unboxing_video_url:
        partial_url = f"/videos/tmp/{os.path.basename(tmp_file)}"

    return {
        "tracking_id": inspection.tracking_id,
        "video_url": inspection.packing_video_url,
        "sha256": inspection.packing_sha256,
        "unboxing_video_url": inspection.unboxing_video_url,
        "unboxing_sha256": inspection.unboxing_sha256,
        "status": inspection.status,
        "uploaded_chunks": get_uploaded_chunk_count(clean_id),
        "partial_video_url": partial_url,
    }


@app.get("/verify", response_class=HTMLResponse)
async def verify_page(
    request: Request,
    order: Optional[str] = None,
    id: Optional[str] = None,
):
    prefill_order = (order or id or "").strip()[:120]
    return templates.TemplateResponse(
        request=request,
        name="verify.html",
        context={
            "prefill_order": prefill_order,
            "error": None,
        },
    )


@app.post("/verify", response_class=HTMLResponse)
async def verify_submit(
    request: Request,
    order_number: str = Form(""),
    verify_pin: str = Form(""),
    db: Session = Depends(get_db),
):
    client_ip = get_client_ip(request)
    raw_order = (order_number or "").strip()[:120]

    if not verify_pin_ip_limiter.allow(client_ip):
        accept = (request.headers.get("accept") or "").lower()
        msg_429 = "Zu viele Prüfversuche. Bitte warten Sie eine Minute."
        if "application/json" in accept:
            return JSONResponse({"detail": msg_429}, status_code=429, headers={"Retry-After": "60"})
        return templates.TemplateResponse(
            request=request,
            name="verify.html",
            context={"prefill_order": raw_order, "error": msg_429},
            status_code=429,
            headers={"Retry-After": "60"},
        )

    norm_key = normalize_verify_order_key(raw_order)
    clean_pin = re.sub(r"\s+", "", (verify_pin or "").strip())

    error_not_found = "Kein Nachweis gefunden. Bitte prüfen Sie Nummer und 6-stelligen Prüfcode."
    if not norm_key or not re.fullmatch(r"\d{6}", clean_pin):
        return templates.TemplateResponse(
            request=request,
            name="verify.html",
            context={"prefill_order": raw_order, "error": error_not_found},
            status_code=400,
        )

    db_norm_expr = func.upper(
        func.replace(
            func.replace(Inspection.tracking_id, " ", ""),
            "-",
            "",
        )
    )
    candidates = db.query(Inspection).filter(
        (db_norm_expr == norm_key) | (db_norm_expr == f"#{norm_key}")
    ).all()

    matched_inspection = None
    for cand in candidates:
        stored_pin = ensure_inspection_verify_pin(db, cand, commit=True)
        if stored_pin and secrets.compare_digest(stored_pin, clean_pin):
            matched_inspection = cand
            break

    if not matched_inspection:
        return templates.TemplateResponse(
            request=request,
            name="verify.html",
            context={"prefill_order": raw_order, "error": error_not_found},
            status_code=400,
        )

    verified_ids = list(request.session.get("verified_reports") or [])
    if matched_inspection.id not in verified_ids:
        verified_ids.append(matched_inspection.id)
    request.session["verified_reports"] = verified_ids[-30:]

    encoded_id = quote(matched_inspection.tracking_id, safe="")
    return RedirectResponse(url=f"/report/{encoded_id}", status_code=303)


@app.post("/api/start-unboxing")
async def start_unboxing_attempt(
    tracking_id: str = Form(...),
    secret_pin: str = Form(...),
    db: Session = Depends(get_db),
):
    clean_id = tracking_id.strip()
    inspection = db.query(Inspection).filter(Inspection.tracking_id == clean_id).first()
    if not inspection:
        raise HTTPException(status_code=404, detail="Sendung nicht gefunden")
    if inspection.secret_pin != secret_pin.strip():
        raise HTTPException(status_code=403, detail="Falscher Sicherheits-PIN")
    if inspection.unboxing_video_url or inspection.status in ("unboxing_started", "unboxed", "disputed"):
        raise HTTPException(
            status_code=409,
            detail="Ihre einzige Aufnahme-Berechtigung für diese Sendung wurde bereits verbraucht.",
        )

    inspection.status = "unboxing_started"
    db.commit()
    set_uploaded_chunk_count(clean_id, 0)
    return JSONResponse({"success": True})


@app.post("/api/upload-unboxing-chunk")
async def upload_unboxing_chunk(
    tracking_id: str = Form(...),
    secret_pin: str = Form(...),
    chunk_index: int = Form(...),
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
):
    clean_id = tracking_id.strip()
    inspection = db.query(Inspection).filter(Inspection.tracking_id == clean_id).first()
    if not inspection:
        raise HTTPException(status_code=404, detail="Sendung nicht gefunden")
    if inspection.secret_pin != secret_pin.strip():
        raise HTTPException(status_code=403, detail="Falscher Sicherheits-PIN")
    if inspection.unboxing_video_url or inspection.status in ("unboxed", "disputed"):
        raise HTTPException(
            status_code=409,
            detail="Das Auspack-Video wurde bereits versiegelt.",
        )

    current_count = get_uploaded_chunk_count(clean_id)
    if chunk_index < current_count:
        return JSONResponse({"success": True, "uploaded_chunks": current_count, "duplicate": True})

    if chunk_index > current_count:
        raise HTTPException(
            status_code=409,
            detail=f"Erwarteter Chunk {current_count}, aber {chunk_index} erhalten.",
        )

    chunk_bytes = await file.read()
    tmp_file = safe_tmp_path(clean_id)
    with open(tmp_file, "ab") as f:
        f.write(chunk_bytes)

    new_count = current_count + 1
    set_uploaded_chunk_count(clean_id, new_count)
    return JSONResponse({"success": True, "uploaded_chunks": new_count})


@app.post("/api/finalize-unboxing")
async def finalize_unboxing_video(
    tracking_id: str = Form(...),
    secret_pin: str = Form(...),
    outcome: str = Form("accepted"),  # "accepted" oder "disputed"
    dispute_note: str = Form(""),
    db: Session = Depends(get_db),
):
    clean_id = tracking_id.strip()
    inspection = db.query(Inspection).filter(Inspection.tracking_id == clean_id).first()
    if not inspection:
        raise HTTPException(status_code=404, detail="Sendung nicht gefunden")
    if inspection.secret_pin != secret_pin.strip():
        raise HTTPException(status_code=403, detail="Falscher Sicherheits-PIN")
    if inspection.unboxing_video_url or inspection.status in ("unboxed", "disputed"):
        raise HTTPException(
            status_code=409,
            detail="Das Auspack-Video wurde bereits versiegelt.",
        )

    if outcome == "disputed" and not dispute_note.strip():
        raise HTTPException(
            status_code=400,
            detail="Bitte geben Sie eine Begründung für die Reklamation an.",
        )

    tmp_file = safe_tmp_path(clean_id)
    if not os.path.exists(tmp_file) or os.path.getsize(tmp_file) == 0:
        raise HTTPException(
            status_code=400,
            detail="Keine aufgezeichneten Videodaten auf dem Server gefunden.",
        )

    with open(tmp_file, "rb") as f:
        full_video_bytes = f.read()

    sha256_hash = hashlib.sha256(full_video_bytes).hexdigest()
    owner = db.query(User).filter(User.id == inspection.user_id).first() if inspection.user_id else None
    plan_cfg = get_user_plan_config(owner)
    filename = f"{plan_cfg['r2_prefix']}/unbox_{clean_id}_{uuid.uuid4().hex[:6]}.webm"
    video_url = upload_bytes_to_storage(full_video_bytes, filename, "video/webm")

    inspection.unboxing_video_url = video_url
    inspection.unboxing_sha256 = sha256_hash

    if outcome == "disputed":
        inspection.status = "disputed"
        inspection.dispute_note = dispute_note.strip()
    else:
        inspection.status = "unboxed"

    db.commit()

    # Удаляем временные файлы после успешной герметизации
    try:
        os.remove(tmp_file)
    except OSError:
        pass
    try:
        os.remove(tmp_file + ".meta")
    except OSError:
        pass

    return JSONResponse({
        "success": True,
        "status": inspection.status,
        "report_url": f"/report/{inspection.tracking_id}",
    })


@app.post("/api/dispute")
async def open_dispute(
    request: Request,
    tracking_id: str = Form(...),
    description: str = Form(...),
    db: Session = Depends(get_db),
):
    inspection = db.query(Inspection).filter(Inspection.tracking_id == tracking_id.strip()).first()
    if not inspection:
        raise HTTPException(status_code=404, detail="Sendung nicht gefunden")
    inspection.status = "disputed"
    inspection.dispute_note = description.strip()
    db.commit()
    return RedirectResponse(url="/app", status_code=303)


@app.get("/api/tsa/{tracking_id}")
async def download_tsa_token(tracking_id: str, db: Session = Depends(get_db)):
    clean_id = tracking_id.strip()
    inspection = db.query(Inspection).filter(Inspection.tracking_id == clean_id).first()
    if not inspection or not inspection.tsa_token_b64:
        raise HTTPException(status_code=404, detail="Kein RFC-3161-Zeitstempel-Token für diese Sendung vorhanden.")

    try:
        tsr_bytes = base64.b64decode(inspection.tsa_token_b64)
    except Exception:
        raise HTTPException(status_code=500, detail="Zeitstempel-Token konnte nicht dekodiert werden.")

    safe_file_id = re.sub(r"[^A-Za-z0-9._\-]", "_", inspection.tracking_id)
    return Response(
        content=tsr_bytes,
        media_type="application/timestamp-reply",
        headers={
            "Content-Disposition": f'attachment; filename="packproof_{safe_file_id}.tsr"',
        },
    )


@app.get("/report/{tracking_id}", response_class=HTMLResponse)
async def report_page(
    request: Request,
    tracking_id: str,
    pin: Optional[str] = None,
    db: Session = Depends(get_db),
):
    clean_id = tracking_id.strip()
    inspection = db.query(Inspection).filter(Inspection.tracking_id == clean_id).first()
    if not inspection:
        raise HTTPException(status_code=404, detail="Zertifikat nicht gefunden")

    pin_value = ensure_inspection_verify_pin(db, inspection, commit=True)
    encoded_id = quote(inspection.tracking_id, safe="")

    session_user_id = request.session.get("user_id")
    current_user = db.query(User).filter(User.id == session_user_id).first() if session_user_id else None
    if current_user and ensure_user_admin_privileges(db, current_user):
        db.commit()
        request.session["is_admin"] = bool(current_user.is_admin)

    is_seller_view = bool(
        current_user and (current_user.id == inspection.user_id or current_user.is_admin)
    )
    verified_ids = list(request.session.get("verified_reports") or [])
    if pin and re.fullmatch(r"\d{6}", pin.strip()) and secrets.compare_digest(pin_value, pin.strip()):
        if inspection.id not in verified_ids:
            verified_ids.append(inspection.id)
            request.session["verified_reports"] = verified_ids[-30:]

    is_pin_verified = inspection.id in (request.session.get("verified_reports") or [])
    if not is_seller_view and not is_pin_verified:
        return RedirectResponse(url=f"/verify?order={encoded_id}", status_code=303)

    timestamps = format_certificate_timestamps(inspection.created_at)
    has_video_url = bool(inspection.packing_video_url and inspection.packing_video_url.strip())

    if timestamps["age_expired"]:
        video_expired = True
        video_available = False
    elif not has_video_url:
        video_expired = True
        video_available = False
    else:
        video_exists = await run_in_threadpool(check_video_available, inspection.packing_video_url)
        video_expired = not video_exists
        video_available = video_exists

    reference_info = detect_reference_info(inspection.tracking_id)
    certificate_url = f"{APP_BASE_URL.rstrip('/')}/report/{encoded_id}"
    verify_share_url = f"{CANONICAL_ORIGIN}/verify?order={encoded_id}"
    qr_url = f"/api/qr/{encoded_id}?target=report"
    cert_year = inspection.created_at.year if inspection.created_at else datetime.utcnow().year
    certificate_id = f"PPI-{cert_year}-{inspection.id:06d}"
    masked_customer_ref = mask_customer_ref_dsgvo(inspection.customer_ref)

    has_tsa = bool(inspection.tsa_token_b64)
    tsa_timestamps = format_certificate_timestamps(inspection.tsa_stamped_at) if inspection.tsa_stamped_at else None
    tsa_download_url = f"/api/tsa/{encoded_id}" if has_tsa else None

    has_retoure = bool(inspection.retoure_video_url or inspection.retoure_sha256)
    retoure_timestamps = None
    retoure_video_expired = False
    retoure_video_available = False

    if has_retoure:
        retoure_timestamps = format_certificate_timestamps(inspection.retoure_created_at or inspection.created_at)
        has_retoure_url = bool(inspection.retoure_video_url and inspection.retoure_video_url.strip())
        if retoure_timestamps["age_expired"] or not has_retoure_url:
            retoure_video_expired = True
            retoure_video_available = False
        else:
            retoure_exists = await run_in_threadpool(check_video_available, inspection.retoure_video_url)
            retoure_video_expired = not retoure_exists
            retoure_video_available = retoure_exists

    return templates.TemplateResponse(
        request=request,
        name="report.html",
        context={
            "user": current_user,
            "quota": get_user_quota_summary(current_user) if current_user else None,
            "inspection": inspection,
            "verify_pin": pin_value,
            "verify_share_url": verify_share_url,
            "is_seller_view": is_seller_view,
            "certificate_id": certificate_id,
            "certificate_url": certificate_url,
            "qr_url": qr_url,
            "reference_info": reference_info,
            "masked_customer_ref": masked_customer_ref,
            "timestamps": timestamps,
            "video_expired": video_expired,
            "video_available": video_available,
            "has_tsa": has_tsa,
            "tsa_timestamps": tsa_timestamps,
            "tsa_download_url": tsa_download_url,
            "has_retoure": has_retoure,
            "retoure_timestamps": retoure_timestamps,
            "retoure_video_expired": retoure_video_expired,
            "retoure_video_available": retoure_video_available,
            "retention_days": VIDEO_RETENTION_DAYS,
            "is_logged_in": bool(current_user),
        },
    )


def _get_verified_admin(request: Request, db: Session) -> Optional[User]:
    user_id = request.session.get("user_id")
    if not user_id:
        return None
    user = db.query(User).filter(User.id == user_id).first()
    if not user:
        return None
    if ensure_user_admin_privileges(db, user):
        db.commit()
        request.session["is_admin"] = bool(user.is_admin)
    if not user.is_admin:
        return None
    return user


@app.get("/admin", response_class=HTMLResponse)
async def admin_panel(request: Request, db: Session = Depends(get_db)):
    user_id = request.session.get("user_id")
    if not user_id:
        return RedirectResponse(url="/login", status_code=303)
    current_user = db.query(User).filter(User.id == user_id).first()
    if not current_user:
        request.session.clear()
        return RedirectResponse(url="/login", status_code=303)
    admin_user = _get_verified_admin(request, db)
    if not admin_user:
        raise HTTPException(status_code=403, detail="Zugriff verweigert: Administratorrechte erforderlich.")
    all_inspections = db.query(Inspection).order_by(Inspection.created_at.desc()).all()
    all_users = db.query(User).order_by(User.created_at.desc()).all()
    return templates.TemplateResponse(
        request=request,
        name="admin.html",
        context={"user": admin_user, "quota": get_user_quota_summary(admin_user), "inspections": all_inspections, "users": all_users},
    )


@app.post("/admin/status/{inspection_id}")
async def admin_change_status(
    request: Request,
    inspection_id: int,
    status: str = Form(...),
    db: Session = Depends(get_db),
):
    if not _get_verified_admin(request, db):
        raise HTTPException(status_code=403, detail="Zugriff verweigert")
    insp = db.query(Inspection).filter(Inspection.id == inspection_id).first()
    if insp:
        insp.status = status
        db.commit()
    return RedirectResponse(url="/admin", status_code=303)


@app.get("/admin/promos", response_class=HTMLResponse)
async def admin_promos_page(
    request: Request,
    created: Optional[str] = None,
    updated: Optional[str] = None,
    error: Optional[str] = None,
    db: Session = Depends(get_db),
):
    user_id = request.session.get("user_id")
    if not user_id:
        return RedirectResponse(url="/login", status_code=303)
    current_user = db.query(User).filter(User.id == user_id).first()
    if not current_user:
        request.session.clear()
        return RedirectResponse(url="/login", status_code=303)
    admin_user = _get_verified_admin(request, db)
    if not admin_user:
        raise HTTPException(status_code=403, detail="Zugriff verweigert: Administratorrechte erforderlich.")

    promos = db.query(PromoCode).order_by(PromoCode.created_at.desc()).all()
    users = db.query(User).order_by(User.created_at.desc()).all()

    user_rows = []
    for u in users:
        insp_count = db.query(Inspection).filter(Inspection.user_id == u.id).count()
        user_rows.append({
            "user": u,
            "quota": get_user_quota_summary(u),
            "inspections_count": insp_count,
        })

    return templates.TemplateResponse(
        request=request,
        name="admin_promos.html",
        context={
            "user": admin_user,
            "quota": get_user_quota_summary(admin_user),
            "admin_email": admin_user.email,
            "promos": promos,
            "user_rows": user_rows,
            "created_code": created,
            "updated_msg": updated,
            "error_msg": error,
        },
    )


@app.post("/admin/promos/create")
async def admin_create_promo(
    request: Request,
    bonus_type: str = Form(...),
    bonus_value: int = Form(...),
    max_uses: int = Form(1),
    prefix: Optional[str] = Form(None),
    expires_days: Optional[str] = Form(None),
    db: Session = Depends(get_db),
):
    if not _get_verified_admin(request, db):
        raise HTTPException(status_code=403, detail="Zugriff verweigert")

    clean_type = (bonus_type or "").strip().lower()
    if clean_type not in ("credits", "days"):
        return RedirectResponse(url="/admin/promos?error=Ung%C3%BCltiger+Bonus-Typ", status_code=303)

    if bonus_value <= 0 or bonus_value > 100000:
        return RedirectResponse(url="/admin/promos?error=Bonuswert+muss+gr%C3%B6%C3%9Fer+als+0+sein", status_code=303)

    if max_uses <= 0 or max_uses > 100000:
        return RedirectResponse(url="/admin/promos?error=Anzahl+Aktivierungen+muss+mindestens+1+sein", status_code=303)

    expires_at = None
    if expires_days and expires_days.strip():
        try:
            d_int = int(expires_days.strip())
            if d_int > 0:
                expires_at = datetime.utcnow() + timedelta(days=d_int)
        except ValueError:
            pass

    code_val = generate_promo_code_value(db, prefix=prefix)
    promo = PromoCode(
        code=code_val,
        bonus_type=clean_type,
        bonus_value=bonus_value,
        max_uses=max_uses,
        used_count=0,
        expires_at=expires_at,
    )
    db.add(promo)
    db.commit()
    return RedirectResponse(url=f"/admin/promos?created={quote(code_val, safe='')}", status_code=303)


@app.post("/admin/users/{target_user_id}/toggle-unlimited")
async def admin_toggle_user_unlimited(
    request: Request,
    target_user_id: int,
    db: Session = Depends(get_db),
):
    if not _get_verified_admin(request, db):
        raise HTTPException(status_code=403, detail="Zugriff verweigert")

    target = db.query(User).filter(User.id == target_user_id).first()
    if not target:
        raise HTTPException(status_code=404, detail="Benutzer nicht gefunden")

    target.is_unlimited = not bool(target.is_unlimited)
    db.commit()
    status_txt = "VIP-Unbegrenzt+aktiviert" if target.is_unlimited else "VIP-Unbegrenzt+deaktiviert"
    return RedirectResponse(url=f"/admin/promos?updated={quote(target.email, safe='')}+({status_txt})", status_code=303)


@app.get("/impressum.html", include_in_schema=False)
async def redirect_legacy_impressum():
    return RedirectResponse(url="/impressum", status_code=301)


@app.get("/impressum", response_class=HTMLResponse)
async def impressum(request: Request):
    return templates.TemplateResponse(request=request, name="impressum.html")


@app.get("/datenschutz.html", include_in_schema=False)
async def redirect_legacy_datenschutz():
    return RedirectResponse(url="/datenschutz", status_code=301)


@app.get("/datenschutz", response_class=HTMLResponse)
async def datenschutz(request: Request):
    return templates.TemplateResponse(request=request, name="datenschutz.html")