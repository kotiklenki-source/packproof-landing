import os
import re
import io
import uuid
import base64
import secrets
import hashlib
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

from sqlalchemy import create_engine, Column, Integer, String, Boolean, DateTime, ForeignKey, Text, text
from sqlalchemy.orm import declarative_base, sessionmaker, Session

# ==========================================
# 1. НАСТРОЙКИ И ПЕРЕМЕННЫЕ ОКРУЖЕНИЯ (.env)
# ==========================================
SECRET_KEY = os.getenv("SECRET_KEY", "super-secret-packproof-key-change-in-prod")
DATABASE_URL = os.getenv("DATABASE_URL", "sqlite:///./temp_local.db")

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
    is_admin = Column(Boolean, default=False)
    plan = Column(String(50), default="Free")
    created_at = Column(DateTime, default=datetime.utcnow)


class Inspection(Base):
    __tablename__ = "inspections"
    id = Column(Integer, primary_key=True, index=True)
    tracking_id = Column(String(100), unique=True, index=True, nullable=False)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    secret_pin = Column(String(20), nullable=True, default="")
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


def run_safe_schema_migrations() -> None:
    """Sichere, idempotente Schema-Migrationen für bestehende Neon-PostgreSQL- und SQLite-Tabellen."""
    if DATABASE_URL.startswith("sqlite"):
        sqlite_columns = [
            ("customer_ref", "ALTER TABLE inspections ADD COLUMN customer_ref VARCHAR(255)"),
            ("tsa_token_b64", "ALTER TABLE inspections ADD COLUMN tsa_token_b64 TEXT"),
            ("tsa_provider", "ALTER TABLE inspections ADD COLUMN tsa_provider VARCHAR(120)"),
            ("tsa_stamped_at", "ALTER TABLE inspections ADD COLUMN tsa_stamped_at DATETIME"),
            ("retoure_video_url", "ALTER TABLE inspections ADD COLUMN retoure_video_url TEXT"),
            ("retoure_sha256", "ALTER TABLE inspections ADD COLUMN retoure_sha256 VARCHAR(64)"),
            ("retoure_created_at", "ALTER TABLE inspections ADD COLUMN retoure_created_at DATETIME"),
        ]
        try:
            with engine.begin() as conn:
                existing_cols = {row[1] for row in conn.execute(text("PRAGMA table_info(inspections)")).fetchall()}
                for col_name, ddl in sqlite_columns:
                    if col_name not in existing_cols:
                        conn.execute(text(ddl))
        except Exception:
            pass
    else:
        pg_statements = [
            "ALTER TABLE inspections ALTER COLUMN secret_pin DROP NOT NULL",
            "ALTER TABLE inspections ADD COLUMN IF NOT EXISTS customer_ref VARCHAR(255)",
            "ALTER TABLE inspections ADD COLUMN IF NOT EXISTS tsa_token_b64 TEXT",
            "ALTER TABLE inspections ADD COLUMN IF NOT EXISTS tsa_provider VARCHAR(120)",
            "ALTER TABLE inspections ADD COLUMN IF NOT EXISTS tsa_stamped_at TIMESTAMP",
            "ALTER TABLE inspections ADD COLUMN IF NOT EXISTS retoure_video_url TEXT",
            "ALTER TABLE inspections ADD COLUMN IF NOT EXISTS retoure_sha256 VARCHAR(64)",
            "ALTER TABLE inspections ADD COLUMN IF NOT EXISTS retoure_created_at TIMESTAMP",
        ]
        for ddl in pg_statements:
            try:
                with engine.begin() as conn:
                    conn.execute(text(ddl))
            except Exception:
                pass


run_safe_schema_migrations()


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


# ==========================================
# 3. ИНИЦИАЛИЗАЦИЯ FASTAPI
# ==========================================
app = FastAPI(title="PackProof Inspection", version="2.2.0")
app.add_middleware(SessionMiddleware, secret_key=SECRET_KEY)

os.makedirs("videos", exist_ok=True)
os.makedirs("videos/tmp", exist_ok=True)
os.makedirs("templates", exist_ok=True)

app.mount("/videos", StaticFiles(directory="videos"), name="videos")
templates = Jinja2Templates(directory="templates")

try:
    import auth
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

@app.get("/", response_class=HTMLResponse)
async def index(request: Request, db: Session = Depends(get_db)):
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

    inspections = (
        db.query(Inspection)
        .filter(Inspection.user_id == user.id)
        .order_by(Inspection.created_at.desc())
        .all()
    )
    month_start = datetime.utcnow().replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    monthly_used = (
        db.query(Inspection)
        .filter(Inspection.user_id == user.id, Inspection.created_at >= month_start)
        .count()
    )
    plan_cfg = get_user_plan_config(user)
    if user.is_admin:
        plan_display = "Administrator"
    elif (user.plan or "Free").strip().lower() == "free":
        plan_display = "Starter / Beta-Zugang"
    else:
        plan_display = user.plan

    role_label = "Administrator" if user.is_admin else user.plan
    return templates.TemplateResponse(
        request=request,
        name="dashboard.html",
        context={
            "email": user.email,
            "role": role_label,
            "plan_display": plan_display,
            "is_admin": user.is_admin,
            "inspections": inspections,
            "monthly_used": monthly_used,
            "monthly_limit": plan_cfg["monthly_limit"],
            "retention_days": VIDEO_RETENTION_DAYS,
        },
    )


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

    if active_mode == "retoure":
        user_id = request.session.get("user_id")
        if not user_id:
            return RedirectResponse(url="/login", status_code=303)
        user = db.query(User).filter(User.id == user_id).first()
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

    return templates.TemplateResponse(
        request=request,
        name="inspection.html",
        context={
            "mode": active_mode,
            "prefill_tracking_id": prefill_tracking,
            "existing_inspection": existing_inspection,
            "retoure_already_done": retoure_already_done,
            "retoure_error": retoure_error,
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
            return JSONResponse({
                "success": True,
                "tracking_id": existing.tracking_id,
                "sha256": existing.packing_sha256,
                "report_url": report_path,
                "certificate_url": certificate_url,
                "already_sealed": True,
            })
        raise HTTPException(
            status_code=409,
            detail="Für diese Sendungs- oder Auftragsnummer existiert bereits ein versiegelter Verpackungsnachweis. Eine Überschreibung ist ausgeschlossen.",
        )

    plan_cfg = get_user_plan_config(user)
    month_start = datetime.utcnow().replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    monthly_used = (
        db.query(Inspection)
        .filter(Inspection.user_id == user.id, Inspection.created_at >= month_start)
        .count()
    )
    if monthly_used >= plan_cfg["monthly_limit"]:
        raise HTTPException(
            status_code=403,
            detail=f"Monatslimit erreicht ({plan_cfg['monthly_limit']} Prüfungen im Tarif {plan_cfg['label']}).",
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

    filename = f"{plan_cfg['r2_prefix']}/pack_{clean_id}_{uuid.uuid4().hex[:6]}.webm"
    video_url = upload_bytes_to_storage(video_bytes, filename, file.content_type or "video/webm")

    # Unabhängiger RFC-3161-Zeitstempel (nicht-blockierend; bei Ausfall wird Video trotzdem gespeichert)
    tsa_token_b64, tsa_provider, tsa_stamped_at = await run_in_threadpool(request_rfc3161_timestamp, sha256_hash)

    new_item = Inspection(
        tracking_id=clean_id,
        user_id=user.id,
        secret_pin=(secret_pin.strip() if secret_pin else ""),
        customer_ref=clean_customer_ref,
        packing_video_url=video_url,
        packing_sha256=sha256_hash,
        tsa_token_b64=tsa_token_b64,
        tsa_provider=tsa_provider,
        tsa_stamped_at=tsa_stamped_at,
        status="verified",
    )
    db.add(new_item)
    db.commit()

    return JSONResponse({
        "success": True,
        "tracking_id": clean_id,
        "sha256": sha256_hash,
        "tsa_verified": bool(tsa_token_b64),
        "tsa_provider": tsa_provider,
        "report_url": report_path,
        "certificate_url": certificate_url,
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
            })
        raise HTTPException(
            status_code=409,
            detail="Für diese Sendung existiert bereits eine versiegelte Retouren-Eingangsprüfung. Eine Überschreibung ist ausgeschlossen.",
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
    filename = f"{plan_cfg['r2_prefix']}/retoure_{inspection.tracking_id}_{uuid.uuid4().hex[:6]}.webm"
    video_url = upload_bytes_to_storage(video_bytes, filename, file.content_type or "video/webm")

    inspection.retoure_video_url = video_url
    inspection.retoure_sha256 = sha256_hash
    inspection.retoure_created_at = datetime.utcnow()
    db.commit()

    return JSONResponse({
        "success": True,
        "mode": "retoure",
        "tracking_id": inspection.tracking_id,
        "sha256": sha256_hash,
        "report_url": report_path,
        "certificate_url": certificate_url,
    })

@app.get("/api/qr/{tracking_id}")
async def get_qr_image(tracking_id: str, target: Optional[str] = None):
    encoded_id = quote(tracking_id.strip(), safe="")
    qr_target_url = f"{APP_BASE_URL.rstrip('/')}/report/{encoded_id}"
    qr = qrcode.QRCode(version=1, error_correction=qrcode.constants.ERROR_CORRECT_H, box_size=10, border=2)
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
async def verify_page(request: Request, id: Optional[str] = None, db: Session = Depends(get_db)):
    inspection = None
    if id:
        inspection = db.query(Inspection).filter(Inspection.tracking_id == id.strip()).first()
    return templates.TemplateResponse(
        request=request,
        name="verify.html",
        context={"tracking_id": id or "", "inspection": inspection},
    )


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
async def report_page(request: Request, tracking_id: str, db: Session = Depends(get_db)):
    clean_id = tracking_id.strip()
    inspection = db.query(Inspection).filter(Inspection.tracking_id == clean_id).first()
    if not inspection:
        raise HTTPException(status_code=404, detail="Zertifikat nicht gefunden")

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
    encoded_id = quote(inspection.tracking_id, safe="")
    certificate_url = f"{APP_BASE_URL.rstrip('/')}/report/{encoded_id}"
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
            "inspection": inspection,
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
            "is_logged_in": bool(request.session.get("user_id")),
        },
    )


@app.get("/admin", response_class=HTMLResponse)
async def admin_panel(request: Request, db: Session = Depends(get_db)):
    if not request.session.get("is_admin"):
        return RedirectResponse(url="/login", status_code=303)
    all_inspections = db.query(Inspection).order_by(Inspection.created_at.desc()).all()
    all_users = db.query(User).order_by(User.created_at.desc()).all()
    return templates.TemplateResponse(
        request=request,
        name="admin.html",
        context={"inspections": all_inspections, "users": all_users},
    )


@app.post("/admin/status/{inspection_id}")
async def admin_change_status(
    request: Request,
    inspection_id: int,
    status: str = Form(...),
    db: Session = Depends(get_db),
):
    if not request.session.get("is_admin"):
        raise HTTPException(status_code=403, detail="Zugriff verweigert")
    insp = db.query(Inspection).filter(Inspection.id == inspection_id).first()
    if insp:
        insp.status = status
        db.commit()
    return RedirectResponse(url="/admin", status_code=303)


@app.get("/impressum.html", response_class=HTMLResponse)
@app.get("/impressum", response_class=HTMLResponse)
async def impressum(request: Request):
    return templates.TemplateResponse(request=request, name="impressum.html")


@app.get("/datenschutz.html", response_class=HTMLResponse)
@app.get("/datenschutz", response_class=HTMLResponse)
async def datenschutz(request: Request):
    return templates.TemplateResponse(request=request, name="datenschutz.html")