import os
import re
import json
import time
import urllib.request
import urllib.error
from collections import defaultdict

import bcrypt
from fastapi import APIRouter, Request, Form, Depends, BackgroundTasks
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from itsdangerous import URLSafeTimedSerializer, BadSignature, SignatureExpired
from sqlalchemy.orm import Session

from urllib.parse import quote

from app import (
    get_db,
    User,
    SECRET_KEY,
    APP_BASE_URL,
    STARTER_CREDITS,
    REFERRAL_BONUS_CREDITS,
    REFERRAL_TRIGGER_UPLOADS,
    generate_referral_code,
)

router = APIRouter(tags=["auth"])
templates = Jinja2Templates(directory="templates")

ADMIN_EMAIL = os.getenv("ADMIN_EMAIL", "").strip().lower()
RESEND_API_KEY = os.getenv("RESEND_API_KEY", "")
MAIL_FROM = os.getenv("MAIL_FROM", "PackProof Inspection <noreply@packproofinspection.com>")

reset_serializer = URLSafeTimedSerializer(SECRET_KEY, salt="packproof-password-reset")

DISPOSABLE_DOMAINS = {
    "tempmail.com", "temp-mail.org", "10minutemail.com", "guerrillamail.com",
    "mailinator.com", "yopmail.com", "trashmail.com", "getnada.com",
    "dispostable.com", "mohmal.com", "fakeinbox.com", "maildrop.cc",
    "tempail.com", "emailondeck.com", "sharklasers.com", "trash-mail.com",
    "byom.de", "wegwerfemail.de", "muellmail.com", "spoofmail.de",
}

EMAIL_REGEX = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


class InMemoryRateLimiter:
    def __init__(self, max_requests: int, window_seconds: int):
        self.max_requests = max_requests
        self.window_seconds = window_seconds
        self.hits: dict[str, list[float]] = defaultdict(list)

    def is_allowed(self, request: Request, scope: str) -> bool:
        forwarded = request.headers.get("x-forwarded-for")
        client_ip = (
            forwarded.split(",")[0].strip()
            if forwarded
            else (request.client.host if request.client else "unknown")
        )
        key = f"{scope}:{client_ip}"
        now = time.monotonic()

        self.hits[key] = [t for t in self.hits[key] if now - t < self.window_seconds]
        if len(self.hits[key]) >= self.max_requests:
            return False

        self.hits[key].append(now)
        return True


login_limiter = InMemoryRateLimiter(max_requests=10, window_seconds=600)      # 10 попыток за 10 мин
register_limiter = InMemoryRateLimiter(max_requests=3, window_seconds=3600)   # 3 регистрации в час с IP
forgot_limiter = InMemoryRateLimiter(max_requests=3, window_seconds=900)      # 3 запроса сброса за 15 мин


def normalize_email(raw_email: str) -> tuple[str | None, str | None]:
    clean = raw_email.strip().lower()
    if not EMAIL_REGEX.match(clean):
        return None, "Bitte geben Sie eine gültige E-Mail-Adresse ein."

    local_part, domain = clean.rsplit("@", 1)
    if domain in DISPOSABLE_DOMAINS:
        return None, "Wegwerf-E-Mail-Adressen sind für die Registrierung nicht zugelassen."

    if domain in {"gmail.com", "googlemail.com"} and "+" in local_part:
        local_part = local_part.split("+", 1)[0]

    return f"{local_part}@{domain}", None


def hash_password(password: str) -> str:
    salt = bcrypt.gensalt()
    return bcrypt.hashpw(password.encode("utf-8"), salt).decode("utf-8")


def verify_password(plain_password: str, hashed_password: str) -> bool:
    return bcrypt.checkpw(plain_password.encode("utf-8"), hashed_password.encode("utf-8"))


# ==========================================
# ОТПРАВКА ПИСЕМ (RESEND HTTPS API)
# ==========================================
def send_email_via_resend(to_email: str, subject: str, html_body: str) -> None:
    if not RESEND_API_KEY:
        print(f"[MAIL SKIPPED] RESEND_API_KEY fehlt. Empfänger: {to_email} | Betreff: {subject}")
        return

    payload = json.dumps({
        "from": MAIL_FROM,
        "to": [to_email],
        "subject": subject,
        "html": html_body,
    }).encode("utf-8")

    req = urllib.request.Request(
        "https://api.resend.com/emails",
        data=payload,
        headers={
            "Authorization": f"Bearer {RESEND_API_KEY}",
            "Content-Type": "application/json",
            "User-Agent": "PackProofInspection/1.0",
        },
        method="POST",
    )

    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            resp.read()
    except urllib.error.HTTPError as e:
        err_body = e.read().decode("utf-8", errors="ignore")
        print(f"[MAIL ERROR] HTTP {e.code} an {to_email}: {err_body}")
    except Exception as e:
        print(f"[MAIL ERROR] Fehler an {to_email}: {e}")


def build_welcome_email_html(to_email: str, referral_code: str) -> str:
    dashboard_url = f"{APP_BASE_URL.rstrip('/')}/app"
    inspection_url = f"{APP_BASE_URL.rstrip('/')}/inspection"
    referral_url = f"{APP_BASE_URL.rstrip('/')}/login?ref={quote(referral_code or '', safe='')}"
    return f"""
    <!DOCTYPE html>
    <html lang="de">
    <body style="margin:0; padding:24px 12px; background-color:#0b1222; font-family:-apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Arial, sans-serif; color:#f8fafc;">
        <table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="max-width:580px; margin:0 auto; background-color:#0f172a; border:1px solid #334155; border-radius:16px; overflow:hidden;">
            <tr>
                <td style="background-color:#1e293b; border-bottom:1px solid #334155; padding:22px 28px;">
                    <table role="presentation" cellspacing="0" cellpadding="0">
                        <tr>
                            <td style="background-color:#052e16; border:1px solid #22c55e; color:#4ade80; font-weight:900; font-size:13px; letter-spacing:1px; padding:5px 10px; border-radius:6px;">
                                PPI
                            </td>
                            <td style="padding-left:12px; font-size:20px; font-weight:800; color:#38bdf8; letter-spacing:0.3px;">
                                PackProof Inspection
                            </td>
                        </tr>
                    </table>
                </td>
            </tr>
            <tr>
                <td style="padding:28px;">
                    <h1 style="margin:0 0 12px 0; font-size:22px; color:#ffffff; line-height:1.3;">
                        Herzlich willkommen bei PackProof Inspection!
                    </h1>
                    <p style="margin:0 0 18px 0; font-size:14px; color:#cbd5e1; line-height:1.6;">
                        Herzlichen Glückwunsch — Ihr Händlerkonto (<strong style="color:#ffffff;">{to_email}</strong>) ist ab sofort aktiv.
                        Ab jetzt sichern Sie Ihren Warenausgang und Ihre Retouren-Eingangsprüfungen fälschungssicher mit
                        <strong>SHA-256-Fingerabdruck</strong>, unabhängigem <strong>RFC 3161 Zeitstempel</strong> und
                        <strong>180-Tage PayPal-Käuferschutz-Archiv</strong>.
                    </p>

                    <div style="background-color:#1e293b; border:1px solid #22c55e; border-radius:12px; padding:16px 18px; margin:0 0 22px 0;">
                        <div style="font-size:12px; text-transform:uppercase; letter-spacing:0.8px; color:#4ade80; font-weight:700; margin-bottom:4px;">
                            Ihr kostenloses Startguthaben
                        </div>
                        <div style="font-size:18px; font-weight:800; color:#ffffff;">
                            {STARTER_CREDITS} kostenlose Prüfungen zum Start
                        </div>
                        <div style="font-size:13px; color:#94a3b8; margin-top:4px;">
                            Inklusive 180-Tage-Cloud-Archiv, lokalem DSGVO-Gesichtsschutz (ohne Ton) und sofort teilbarem Verkäuferzertifikat.
                        </div>
                    </div>

                    <div style="background-color:#1e293b; border:1px solid #334155; border-radius:12px; padding:18px; margin:0 0 22px 0;">
                        <div style="font-size:13px; font-weight:700; color:#38bdf8; text-transform:uppercase; letter-spacing:0.6px; margin-bottom:10px;">
                            So starten Sie in 3 einfachen Schritten
                        </div>
                        <ol style="margin:0; padding-left:18px; color:#cbd5e1; font-size:13px; line-height:1.65;">
                            <li style="margin-bottom:6px;"><strong style="color:#ffffff;">Sendung erfassen:</strong> Sendungs- oder Auftragsnummer (optional mit Kundenname) eingeben.</li>
                            <li style="margin-bottom:6px;"><strong style="color:#ffffff;">Live verpacken:</strong> Ware und Etikett direkt im Browser aufnehmen — ohne Ton und mit automatischer Kopf-Mosaikierung.</li>
                            <li><strong style="color:#ffffff;">Zertifikat teilen:</strong> Bei Streitfällen (PayPal, eBay, Kleinanzeigen, Klarna, DHL, Hermes) einfach Ihren Zertifikatslink <code>/report/...</code> inkl. <code>.tsr</code>-Token einreichen.</li>
                        </ol>
                    </div>

                    <div style="text-align:center; margin:0 0 24px 0;">
                        <a href="{inspection_url}" style="display:inline-block; background-color:#22c55e; color:#052e16; font-weight:800; font-size:14px; text-decoration:none; padding:13px 26px; border-radius:10px; margin-right:8px;">
                            Erste Sendung dokumentieren →
                        </a>
                        <a href="{dashboard_url}" style="display:inline-block; background-color:#334155; color:#f8fafc; font-weight:700; font-size:14px; text-decoration:none; padding:13px 20px; border-radius:10px; margin-top:8px;">
                            Zum Dashboard
                        </a>
                    </div>

                    <div style="background-color:#0b1222; border:1px solid #38bdf8; border-radius:12px; padding:16px 18px;">
                        <div style="font-size:13px; font-weight:700; color:#38bdf8; margin-bottom:6px;">
                            🤝 Händler empfehlen &amp; +{REFERRAL_BONUS_CREDITS} Gratis-Prüfungen sichern
                        </div>
                        <p style="margin:0 0 10px 0; font-size:12px; color:#94a3b8; line-height:1.5;">
                            Teilen Sie Ihren persönlichen Empfehlungslink mit Händler-Kollegen. Sobald ein geworbener Händler seine {REFERRAL_TRIGGER_UPLOADS}. Sendung dokumentiert, erhalten <strong>beide Konten automatisch +{REFERRAL_BONUS_CREDITS} Prüfungen</strong> gutgeschrieben:
                        </p>
                        <div style="background-color:#0f172a; border:1px solid #334155; border-radius:8px; padding:10px 12px; font-family:monospace; font-size:12px; color:#7dd3fc; word-break:break-all;">
                            {referral_url}
                        </div>
                    </div>
                </td>
            </tr>
            <tr>
                <td style="background-color:#1e293b; border-top:1px solid #334155; padding:16px 28px; text-align:center; font-size:11px; color:#64748b;">
                    PackProof Inspection (PPI) · Revisionssicherer Verkäufernachweis · https://packproofinspection.com
                </td>
            </tr>
        </table>
    </body>
    </html>
    """


def send_welcome_email(to_email: str, referral_code: str = "") -> None:
    html = build_welcome_email_html(to_email, referral_code)
    send_email_via_resend(to_email, "Willkommen bei PackProof Inspection — Ihre 25 Gratis-Prüfungen", html)


def send_reset_email(to_email: str, reset_url: str) -> None:
    html = f"""
    <div style="font-family: Arial, sans-serif; background-color: #0f172a; color: #f8fafc; padding: 32px; border-radius: 12px; max-width: 520px; margin: 0 auto;">
        <h2 style="color: #38bdf8; margin-top: 0;">Passwort zurücksetzen</h2>
        <p style="color: #cbd5e1; line-height: 1.5;">
            Wir haben eine Anfrage zum Zurücksetzen des Passworts für Ihr Konto (<b>{to_email}</b>) erhalten.
        </p>
        <a href="{reset_url}" style="display: inline-block; background-color: #6366f1; color: #ffffff; font-weight: bold; text-decoration: none; padding: 12px 22px; border-radius: 8px; margin: 16px 0;">
            Neues Passwort festlegen
        </a>
        <p style="font-size: 13px; color: #94a3b8; line-height: 1.5;">
            Dieser Link ist <b>30 Minuten</b> gültig und kann nur einmal verwendet werden. Falls Sie diese Anfrage nicht gestellt haben, können Sie diese E-Mail ignorieren.
        </p>
    </div>
    """
    send_email_via_resend(to_email, "PackProof — Passwort zurücksetzen", html)


def create_reset_token(user: User) -> str:
    return reset_serializer.dumps({"uid": user.id, "ph": user.password_hash[:12]})


def verify_reset_token(token: str, db: Session) -> User | None:
    try:
        data = reset_serializer.loads(token, max_age=1800)
    except (BadSignature, SignatureExpired):
        return None
    user = db.query(User).filter(User.id == data.get("uid")).first()
    if not user or user.password_hash[:12] != data.get("ph"):
        return None
    return user


# ==========================================
# ANMELDUNG & REGISTRIERUNG (/login)
# ==========================================
@router.get("/login", response_class=HTMLResponse)
async def login_page(request: Request, error: str = None, success: str = None, ref: str = None):
    if request.session.get("user_id"):
        return RedirectResponse(url="/app", status_code=303)

    clean_ref = (ref or request.session.get("pending_ref") or "").strip().upper()[:32]
    if ref and ref.strip():
        request.session["pending_ref"] = clean_ref

    active_tab = "register" if clean_ref else "login"
    return templates.TemplateResponse(
        request=request,
        name="login.html",
        context={
            "error": error,
            "success": success,
            "ref_code": clean_ref,
            "active_tab": active_tab,
        },
    )


@router.post("/login")
async def login_submit(
    request: Request,
    email: str = Form(...),
    password: str = Form(...),
    db: Session = Depends(get_db),
):
    if not login_limiter.is_allowed(request, "login"):
        return templates.TemplateResponse(
            request=request,
            name="login.html",
            context={"error": "Zu viele Anmeldeversuche. Bitte warten Sie einige Minuten.", "active_tab": "login"},
            status_code=429,
        )

    email_clean, err = normalize_email(email)
    if err:
        return templates.TemplateResponse(
            request=request,
            name="login.html",
            context={"error": err, "active_tab": "login"},
            status_code=400,
        )

    user = db.query(User).filter(User.email == email_clean).first()

    if not user or not verify_password(password, user.password_hash):
        return templates.TemplateResponse(
            request=request,
            name="login.html",
            context={"error": "Ungültige E-Mail-Adresse oder falsches Passwort.", "active_tab": "login"},
            status_code=400,
        )

    # Admin-Synchronisation aus Umgebungsvariable ADMIN_EMAIL sowie Referral-Code sicherstellen
    admin_env = os.getenv("ADMIN_EMAIL", ADMIN_EMAIL).strip().lower()
    dirty = False
    if admin_env and user.email == admin_env and (not user.is_admin or not user.is_unlimited):
        user.is_admin = True
        user.is_unlimited = True
        dirty = True
    if not user.referral_code:
        user.referral_code = generate_referral_code(db)
        dirty = True
    if dirty:
        db.commit()

    request.session["user_id"] = user.id
    request.session["user_email"] = user.email
    request.session["is_admin"] = bool(user.is_admin)

    if user.is_admin:
        return RedirectResponse(url="/admin", status_code=303)
    return RedirectResponse(url="/app", status_code=303)


@router.post("/register")
async def register_submit(
    request: Request,
    background_tasks: BackgroundTasks,
    email: str = Form(...),
    password: str = Form(...),
    ref_code: str = Form(""),
    db: Session = Depends(get_db),
):
    effective_ref = (ref_code or request.session.get("pending_ref") or "").strip().upper()[:32]

    if not register_limiter.is_allowed(request, "register"):
        return templates.TemplateResponse(
            request=request,
            name="login.html",
            context={
                "error": "Zu viele Registrierungen von dieser IP-Adresse. Bitte versuchen Sie es später erneut.",
                "ref_code": effective_ref,
                "active_tab": "register",
            },
            status_code=429,
        )

    email_clean, err = normalize_email(email)
    if err:
        return templates.TemplateResponse(
            request=request,
            name="login.html",
            context={"error": err, "ref_code": effective_ref, "active_tab": "register"},
            status_code=400,
        )

    if len(password) < 6:
        return templates.TemplateResponse(
            request=request,
            name="login.html",
            context={
                "error": "Das Passwort muss mindestens 6 Zeichen lang sein.",
                "ref_code": effective_ref,
                "active_tab": "register",
            },
            status_code=400,
        )

    existing = db.query(User).filter(User.email == email_clean).first()
    if existing:
        return templates.TemplateResponse(
            request=request,
            name="login.html",
            context={
                "error": "Ein Benutzer mit dieser E-Mail-Adresse existiert bereits.",
                "ref_code": effective_ref,
                "active_tab": "register",
            },
            status_code=400,
        )

    admin_env = os.getenv("ADMIN_EMAIL", ADMIN_EMAIL).strip().lower()
    is_first_user = db.query(User).count() == 0
    if admin_env:
        is_admin = (email_clean == admin_env)
    else:
        is_admin = is_first_user
    is_unlimited = is_admin

    referred_by_id = None
    if effective_ref:
        referrer = db.query(User).filter(User.referral_code == effective_ref).first()
        if referrer:
            referred_by_id = referrer.id

    own_referral_code = generate_referral_code(db)

    new_user = User(
        email=email_clean,
        password_hash=hash_password(password),
        video_credits=STARTER_CREDITS,
        is_admin=is_admin,
        is_unlimited=is_unlimited,
        referral_code=own_referral_code,
        referred_by_id=referred_by_id,
        referral_bonus_paid=False,
        welcome_sent=False,
    )
    db.add(new_user)
    db.commit()
    db.refresh(new_user)

    if not new_user.welcome_sent:
        new_user.welcome_sent = True
        db.commit()
        background_tasks.add_task(send_welcome_email, new_user.email, new_user.referral_code)

    request.session.pop("pending_ref", None)
    request.session["user_id"] = new_user.id
    request.session["user_email"] = new_user.email
    request.session["is_admin"] = bool(new_user.is_admin)

    if is_admin:
        return RedirectResponse(url="/admin", status_code=303)
    return RedirectResponse(url="/app", status_code=303)


# ==========================================
# PASSWORT ZURÜCKSETZEN (/forgot-password)
# ==========================================
@router.get("/forgot-password", response_class=HTMLResponse)
async def forgot_password_page(request: Request):
    return templates.TemplateResponse(
        request=request,
        name="forgot_password.html",
        context={"mode": "request"},
    )


@router.post("/forgot-password", response_class=HTMLResponse)
async def forgot_password_submit(
    request: Request,
    background_tasks: BackgroundTasks,
    email: str = Form(...),
    db: Session = Depends(get_db),
):
    if not forgot_limiter.is_allowed(request, "forgot"):
        return templates.TemplateResponse(
            request=request,
            name="forgot_password.html",
            context={
                "mode": "request",
                "error": "Zu viele Anfragen. Bitte warten Sie 15 Minuten und versuchen Sie es erneut.",
            },
            status_code=429,
        )

    email_clean, err = normalize_email(email)
    if err:
        return templates.TemplateResponse(
            request=request,
            name="forgot_password.html",
            context={"mode": "request", "error": err},
            status_code=400,
        )

    user = db.query(User).filter(User.email == email_clean).first()
    if user:
        token = create_reset_token(user)
        reset_url = f"{APP_BASE_URL.rstrip('/')}/reset-password?token={token}"
        background_tasks.add_task(send_reset_email, user.email, reset_url)

    return templates.TemplateResponse(
        request=request,
        name="forgot_password.html",
        context={
            "mode": "request",
            "success": "Falls ein Konto mit dieser E-Mail-Adresse existiert, wurde ein Link zum Zurücksetzen gesendet.",
        },
    )


@router.get("/reset-password", response_class=HTMLResponse)
async def reset_password_page(request: Request, token: str = "", db: Session = Depends(get_db)):
    user = verify_reset_token(token, db)
    if not user:
        return templates.TemplateResponse(
            request=request,
            name="forgot_password.html",
            context={
                "mode": "request",
                "error": "Dieser Link ist ungültig oder abgelaufen. Bitte fordern Sie einen neuen Link an.",
            },
            status_code=400,
        )

    return templates.TemplateResponse(
        request=request,
        name="forgot_password.html",
        context={"mode": "reset", "token": token, "email": user.email},
    )


@router.post("/reset-password")
async def reset_password_submit(
    request: Request,
    token: str = Form(...),
    password: str = Form(...),
    db: Session = Depends(get_db),
):
    user = verify_reset_token(token, db)
    if not user:
        return templates.TemplateResponse(
            request=request,
            name="forgot_password.html",
            context={
                "mode": "request",
                "error": "Dieser Link ist ungültig oder abgelaufen. Bitte fordern Sie einen neuen Link an.",
            },
            status_code=400,
        )

    if len(password) < 6:
        return templates.TemplateResponse(
            request=request,
            name="forgot_password.html",
            context={
                "mode": "reset",
                "token": token,
                "email": user.email,
                "error": "Das neue Passwort muss mindestens 6 Zeichen lang sein.",
            },
            status_code=400,
        )

    user.password_hash = hash_password(password)
    db.commit()

    return RedirectResponse(
        url="/login?success=Ihr+Passwort+wurde+erfolgreich+ge%C3%A4ndert.+Bitte+melden+Sie+sich+an.",
        status_code=303,
    )


@router.get("/logout")
async def logout(request: Request):
    request.session.clear()
    return RedirectResponse(url="/", status_code=303)