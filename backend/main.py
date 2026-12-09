import io
import os
import re
import json
import hashlib
import hmac
import secrets
import smtplib
import uuid
from email.message import EmailMessage
from typing import Any, List, Optional
from datetime import datetime, timedelta, timezone

import gspread
from google.oauth2.service_account import Credentials
from fastapi import FastAPI, Depends, HTTPException, Request, Response, status, UploadFile, File, Form, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from dotenv import load_dotenv
from PIL import Image, UnidentifiedImageError
from pydantic import BaseModel, EmailStr
from sqlalchemy import text
from sqlalchemy.orm import Session

from database import Base, SessionLocal, engine, get_db
import models
import schemas
from ml_categorizer import ml_engine

load_dotenv()
Base.metadata.create_all(bind=engine)

PASSWORD_MAX_AGE_DAYS = 30
SESSION_MAX_AGE_SECONDS = 8 * 60 * 60
SESSION_COOKIE = "portfolio_admin_session"
OWNER_RECOVERY_KEY = os.getenv("OWNER_RECOVERY_KEY", "").strip()

DEFAULT_ALLOWED_ORIGINS = [
    "https://portfolio-frontend.netlify.app",
    "https://sachin-portfolio-xq2f.onrender.com",
    "http://127.0.0.1:5500",
    "http://localhost:5500",
    "http://127.0.0.1:8001",
    "http://localhost:8001",
]
EXTRA_ALLOWED_ORIGINS = [
    origin.strip().rstrip("/")
    for origin in os.getenv("PORTFOLIO_ALLOWED_ORIGINS", "").split(",")
    if origin.strip()
]
ALLOWED_ORIGINS = list(dict.fromkeys(DEFAULT_ALLOWED_ORIGINS + EXTRA_ALLOWED_ORIGINS))

PUBLIC_API_GET_PREFIXES = (
    "/api/projects", "/api/skills", "/api/websites", "/api/blogs",
    "/api/certifications", "/api/courses", "/api/photos", "/api/links"
)

def hash_password(password: str, salt: Optional[bytes] = None) -> str:
    salt = salt or secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, 310_000)
    return f"pbkdf2_sha256$310000${salt.hex()}${digest.hex()}"

def verify_password(password: str, encoded: str) -> bool:
    try:
        algorithm, iterations, salt_hex, digest_hex = encoded.split("$")
        if algorithm != "pbkdf2_sha256":
            return False
        digest = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt_hex), int(iterations))
        return hmac.compare_digest(digest.hex(), digest_hex)
    except (ValueError, TypeError):
        return False

def session_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()

def password_expired(user: Any) -> bool:
    return (datetime.utcnow() - user.password_changed_at).days >= PASSWORD_MAX_AGE_DAYS

def audit(db: Session, action: str, user_id: Optional[int], request: Request):
    db.add(models.AdminAuditLog(
        user_id=user_id,
        action=action,
        ip_address=request.client.host if request.client else None
    ))

def send_contact_emails(msg: schemas.ContactMessageCreate) -> None:
    sender_email = os.getenv("GMAIL_USERNAME", "").strip()
    app_password = os.getenv("GMAIL_APP_PASSWORD", "").strip()
    recipient_email = os.getenv("GMAIL_RECIPIENT", sender_email).strip()

    if not sender_email or not app_password or not recipient_email:
        raise RuntimeError("Gmail is not configured. Set GMAIL_USERNAME, GMAIL_APP_PASSWORD, and GMAIL_RECIPIENT.")

    notification = EmailMessage()
    notification.set_content(
        f"""
You have received a new inquiry from your portfolio website:

Name: {msg.full_name}
Email: {msg.email}
Mobile: {msg.mobile or 'Not provided'}
Subject: {msg.subject or 'No subject'}

Message:
{msg.message}
        """
    )
    notification["To"] = recipient_email
    notification["From"] = sender_email
    notification["Reply-To"] = msg.email
    notification["Subject"] = f"Portfolio Inquiry: {msg.subject or 'New Message'}"

    acknowledgement = EmailMessage()
    acknowledgement.set_content(
        f"Hello {msg.full_name},\n\n"
        "Thank you for contacting me. I received your inquiry and will reply soon.\n\n"
        "Your message:\n"
        f"{msg.message}\n\n"
        "Best regards"
    )
    acknowledgement["To"] = msg.email
    acknowledgement["From"] = sender_email
    acknowledgement["Subject"] = "Thanks for contacting me"

    with smtplib.SMTP("smtp.gmail.com", 587, timeout=20) as server:
        server.starttls()
        server.login(sender_email, app_password)
        server.send_message(notification)
        server.send_message(acknowledgement)

def current_admin(request: Request, db: Session) -> Optional[Any]:
    token = request.cookies.get(SESSION_COOKIE)
    if not token:
        return None
    session = db.query(models.AdminSession).filter(
        models.AdminSession.token_hash == session_hash(token),
        models.AdminSession.expires_at > datetime.utcnow()
    ).first()
    if not session:
        return None
    user = db.query(models.AdminUser).filter(models.AdminUser.id == session.user_id).first()
    if not user or password_expired(user):
        return None
    session.last_seen_at = datetime.utcnow()
    return user

# ==============================================================================
# FastAPI Application & Middleware
# ==============================================================================
app = FastAPI(
    title="Sachin Burman Portfolio Backend",
    description="Portfolio backend with Supabase PostgreSQL and Google Sheets inquiry storage",
    version="1.0.0"
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

@app.middleware("http")
async def protect_admin_api(request: Request, call_next):
    """Temporary dev override: disable admin-only API locking for the portfolio app."""
    return await call_next(request)

# ==============================================================================
# In-memory initial seeder
# ==============================================================================
def seed_initial_data():
    db = SessionLocal()
    try:
        if db.query(models.Project).count() == 0:
            initial_projects = [
                models.Project(
                    title="SE-GUARD Platform",
                    description="Automated vulnerability assessment framework, network intrusion monitoring, and real-time defense platform built with Python.",
                    category="Cyber Security",
                    tags="Cyber Security, SE-GUARD, Vulnerability Assessment, Network Defense",
                    image_url="",
                    external_url="https://github.com/Sachin8124/SE-GUARD"
                ),
                models.Project(
                    title="Food Delivering UI",
                    description="A clean, responsive food ordering mobile and web UI layout designed in Adobe XD with an intuitive cart checkout workflow.",
                    category="Web Design",
                    tags="Web Design, UI/UX Design, Adobe XD, Responsive UI",
                    image_url="",
                    external_url="https://sachinburman.netlify.app/"
                ),
                models.Project(
                    title="Cyber Forensics Report",
                    description="In-depth forensic analysis and structured investigative report on digital evidence extraction using memory analysis tools.",
                    category="Digital Forensics",
                    tags="Digital Forensics, Cyber Forensics, Evidence Analysis, Volatility",
                    image_url="",
                    external_url="https://sachinburman.netlify.app/"
                ),
                models.Project(
                    title="Food Ordering UI",
                    description="Interactive PizzaHut ordering UI designed in Figma featuring custom components and rolling pizza interactions.",
                    category="Web Design",
                    tags="Web Design, Figma, UI/UX Design, Prototyping",
                    image_url="",
                    external_url="https://sachinburman.netlify.app/"
                ),
            ]
            db.add_all(initial_projects)

        if db.query(models.Skill).count() == 0:
            initial_skills = [
                models.Skill(name="HTML5", category="Web Design", proficiency="Expert", icon="fa-brands fa-html5"),
                models.Skill(name="CSS3", category="Web Design", proficiency="Expert", icon="fa-brands fa-css3-alt"),
                models.Skill(name="Python", category="Programming", proficiency="Expert", icon="fa-brands fa-python"),
                models.Skill(name="SQL", category="Database", proficiency="Intermediate", icon="fa-solid fa-database"),
                models.Skill(name="Digital Forensics", category="Cyber Security", proficiency="Advanced", icon="fa-solid fa-fingerprint"),
                models.Skill(name="Responsive UI Design", category="Web Design", proficiency="Expert", icon="fa-solid fa-mobile-screen"),
            ]
            db.add_all(initial_skills)

        if db.query(models.LinkUrl).count() == 0:
            initial_links = [
                models.LinkUrl(title="LinkedIn", url="https://www.linkedin.com/in/sachin-burman-1bb305232", platform="LinkedIn", icon="fa-brands fa-linkedin-in"),
                models.LinkUrl(title="GitHub", url="https://github.com/Sachin8124", platform="GitHub", icon="fa-brands fa-github"),
                models.LinkUrl(title="Instagram", url="https://www.instagram.com/hackingwithsachin?igsi=bjNhbTJhbjFheHk4", platform="Instagram", icon="fa-brands fa-instagram"),
            ]
            db.add_all(initial_links)

        if db.query(models.SiteProfile).count() == 0:
            db.add(models.SiteProfile(
                brand_name="Sachin",
                full_name="Sachin Burman",
                hero_roles=json.dumps(["Cyber Security Enthusiast", "Web Developer"]),
                hero_welcome_text="Welcome to my personal portfolio. I build high-quality web UI interfaces with a focus on simplicity, security, and usability.",
                about_title="UI Designer & Cyber Security Student",
                about_description="I am a passionate Designer and Cyber Security student from Pune, Maharashtra. With a strong focus on web development, UI design, and Digital Forensics, I build intuitive and secure digital experiences. I am constantly expanding my skill set with cutting-edge technologies.",
                logo_url="colored-logo.png"
            ))

        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()

seed_initial_data()

# ==============================================================================
# Google Sheets inquiry integration
# ==============================================================================
SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/drive",
]

def get_google_sheet():
    credentials_json = os.getenv("GOOGLE_CREDENTIALS_JSON", "").strip()
    if not credentials_json:
        raise RuntimeError("GOOGLE_CREDENTIALS_JSON is not configured")
    try:
        credentials = Credentials.from_service_account_info(
            json.loads(credentials_json),
            scopes=SCOPES,
        )
    except (json.JSONDecodeError, ValueError, TypeError) as error:
        raise RuntimeError("GOOGLE_CREDENTIALS_JSON is not valid service-account JSON") from error
    return gspread.authorize(credentials).open("Portfolio_Database").worksheet("inquiries")

class PortfolioSubmission(BaseModel):
    visitor_name: str
    visitor_email: EmailStr
    mobile: Optional[str] = None
    subject: Optional[str] = None
    message: str

@app.post("/api/submit", tags=["Google Sheets"])
def save_portfolio_data(data: PortfolioSubmission, db: Session = Depends(get_db)):
    visitor_name = data.visitor_name.strip()
    visitor_email = str(data.visitor_email).strip().lower()
    mobile = (data.mobile or "").strip() or None
    subject = (data.subject or "").strip() or None
    message_text = data.message.strip()

    if len(visitor_name) < 2 or len(message_text) < 2:
        raise HTTPException(status_code=422, detail="Please enter your name and message.")

    ml_prediction = (
        "Positive / High Priority Inquiry"
        if len(message_text) > 20
        else "General Inquiry"
    )
    record_id = str(uuid.uuid4())[:8]
    now_iso = datetime.now(timezone.utc).isoformat()

    # 1. Save inquiry + contact record to Supabase PostgreSQL
    try:
        db.add(models.Inquiry(
            record_id=record_id,
            visitor_name=visitor_name,
            visitor_email=visitor_email,
            message=message_text,
            ml_result=ml_prediction,
        ))
        db.add(models.ContactMessage(
            full_name=visitor_name,
            email=visitor_email,
            mobile=mobile,
            subject=subject,
            message=message_text,
            status="pending",
        ))
        db.commit()
    except Exception as error:
        db.rollback()
        print(f"Supabase inquiry save failed: {error}")
        raise HTTPException(
            status_code=500,
            detail="Unable to save your inquiry to the database.",
        ) from error

    # 2. Append to Google Sheets
    sheets_saved = False
    sheets_error = None
    try:
        get_google_sheet().append_row(
            [
                record_id,
                visitor_name,
                visitor_email,
                message_text,
                ml_prediction,
                now_iso,
            ]
        )
        sheets_saved = True
    except Exception as error:
        sheets_error = str(error)
        print(f"Google Sheets append failed: {error}")

    # 3. Send Gmail notification + visitor acknowledgement
    email_sent = False
    email_error = None
    try:
        contact_payload = schemas.ContactMessageCreate(
            full_name=visitor_name,
            email=visitor_email,
            mobile=mobile,
            subject=subject,
            message=message_text if len(message_text) >= 10 else message_text.ljust(10),
        )
        # Preserve the exact message text for email display
        contact_payload.message = message_text
        send_contact_emails(contact_payload)
        email_sent = True
    except Exception as error:
        email_error = str(error)
        print(f"Gmail delivery failed: {error}")

    if not email_sent or not sheets_saved:
        issues = []
        if not sheets_saved:
            issues.append(f"Google Sheets: {sheets_error}")
        if not email_sent:
            issues.append(f"Email: {email_error}")
        raise HTTPException(
            status_code=502,
            detail=f"Saved to Supabase, but delivery encountered an issue ({'; '.join(issues)}).",
        )

    return {
        "status": "success",
        "message": "Saved to Supabase, Google Sheets, and email delivered!",
        "ml_output": ml_prediction,
        "sheets_saved": sheets_saved,
        "email_sent": email_sent,
    }

# ==============================================================================
# Owner Authentication
# ==============================================================================
def set_admin_cookie(response: Response, token: str):
    response.set_cookie(
        SESSION_COOKIE,
        token,
        max_age=SESSION_MAX_AGE_SECONDS,
        httponly=True,
        samesite="none" if (os.getenv("COOKIE_SECURE", "0") == "1" or os.getenv("RENDER")) else "lax",
        secure=(os.getenv("COOKIE_SECURE", "0") == "1" or bool(os.getenv("RENDER")))
    )

@app.get("/api/auth/status", response_model=schemas.AdminAuthResponse, tags=["Admin Auth"])
def auth_status(request: Request, db: Session = Depends(get_db)):
    user = db.query(models.AdminUser).first()
    if not user:
        return schemas.AdminAuthResponse(authenticated=False, setup_required=True)
    active_user = current_admin(request, db)
    return schemas.AdminAuthResponse(
        authenticated=active_user is not None,
        setup_required=False,
        password_expired=password_expired(user),
        username=user.username,
        password_expires_at=user.password_changed_at + timedelta(days=PASSWORD_MAX_AGE_DAYS)
    )

@app.post("/api/auth/setup", response_model=schemas.AdminAuthResponse, tags=["Admin Auth"])
def setup_admin(request: Request, response: Response, setup: schemas.AdminSetupRequest, db: Session = Depends(get_db)):
    if db.query(models.AdminUser).count() > 0:
        raise HTTPException(status_code=409, detail="Admin account is already configured")
    username = setup.username.strip()
    user = models.AdminUser(username=username, password_hash=hash_password(setup.password))
    db.add(user)
    db.flush()
    audit(db, "setup", user.id, request)
    token = secrets.token_urlsafe(48)
    db.add(models.AdminSession(
        user_id=user.id,
        token_hash=session_hash(token),
        expires_at=datetime.utcnow().replace(microsecond=0) + timedelta(seconds=SESSION_MAX_AGE_SECONDS)
    ))
    db.commit()
    set_admin_cookie(response, token)
    return schemas.AdminAuthResponse(authenticated=True, username=user.username, password_expired=False)

@app.post("/api/auth/login", response_model=schemas.AdminAuthResponse, tags=["Admin Auth"])
def login_admin(request: Request, response: Response, credentials: schemas.AdminLoginRequest, db: Session = Depends(get_db)):
    user = db.query(models.AdminUser).filter(models.AdminUser.username == credentials.username.strip()).first()
    if not user or not verify_password(credentials.password, user.password_hash):
        audit(db, "login_failed", user.id if user else None, request)
        db.commit()
        raise HTTPException(status_code=401, detail="Invalid username or password")
    if password_expired(user):
        raise HTTPException(status_code=403, detail="Password expired. Create a new password to continue.")
    token = secrets.token_urlsafe(48)
    db.add(models.AdminSession(
        user_id=user.id,
        token_hash=session_hash(token),
        expires_at=datetime.utcnow() + timedelta(seconds=SESSION_MAX_AGE_SECONDS)
    ))
    audit(db, "login", user.id, request)
    db.commit()
    set_admin_cookie(response, token)
    return schemas.AdminAuthResponse(authenticated=True, username=user.username, password_expired=False)

@app.post("/api/auth/rotate-password", response_model=schemas.AdminAuthResponse, tags=["Admin Auth"])
def rotate_expired_password(request: Request, response: Response, passwords: schemas.AdminPasswordChangeRequest, db: Session = Depends(get_db)):
    username = request.headers.get("X-Admin-Username", "").strip()
    user = db.query(models.AdminUser).filter(models.AdminUser.username == username).first()
    if not user or not verify_password(passwords.current_password, user.password_hash):
        raise HTTPException(status_code=401, detail="Invalid username or current password")
    user.password_hash = hash_password(passwords.new_password)
    user.password_changed_at = datetime.utcnow()
    token = secrets.token_urlsafe(48)
    db.add(models.AdminSession(
        user_id=user.id,
        token_hash=session_hash(token),
        expires_at=datetime.utcnow() + timedelta(seconds=SESSION_MAX_AGE_SECONDS)
    ))
    audit(db, "password_change", user.id, request)
    db.commit()
    set_admin_cookie(response, token)
    return schemas.AdminAuthResponse(authenticated=True, username=user.username, password_expired=False)

@app.post("/api/auth/recover-password", response_model=schemas.AdminAuthResponse, tags=["Admin Auth"])
def recover_owner_password(request: Request, response: Response, recovery: schemas.AdminRecoveryRequest, db: Session = Depends(get_db)):
    if not OWNER_RECOVERY_KEY or not hmac.compare_digest(recovery.recovery_key, OWNER_RECOVERY_KEY):
        raise HTTPException(status_code=401, detail="Recovery key is invalid or not configured")

    user = db.query(models.AdminUser).filter(
        models.AdminUser.username == recovery.username.strip()
    ).first()
    if not user:
        raise HTTPException(status_code=401, detail="Recovery key is invalid or not configured")

    user.password_hash = hash_password(recovery.new_password)
    user.password_changed_at = datetime.utcnow()
    db.query(models.AdminSession).filter(models.AdminSession.user_id == user.id).delete()
    audit(db, "password_recovery", user.id, request)

    token = secrets.token_urlsafe(48)
    db.add(models.AdminSession(
        user_id=user.id,
        token_hash=session_hash(token),
        expires_at=datetime.utcnow() + timedelta(seconds=SESSION_MAX_AGE_SECONDS)
    ))
    db.commit()
    set_admin_cookie(response, token)
    return schemas.AdminAuthResponse(authenticated=True, username=user.username, password_expired=False)

@app.post("/api/auth/logout", response_model=schemas.AdminAuthResponse, tags=["Admin Auth"])
def logout_admin(request: Request, response: Response, db: Session = Depends(get_db)):
    token = request.cookies.get(SESSION_COOKIE)
    user = current_admin(request, db)
    if user:
        audit(db, "logout", user.id, request)
    if token:
        db.query(models.AdminSession).filter(models.AdminSession.token_hash == session_hash(token)).delete()
    db.commit()
    response.delete_cookie(SESSION_COOKIE)
    return schemas.AdminAuthResponse(authenticated=False)

@app.post("/api/auth/change-password", response_model=schemas.AdminAuthResponse, tags=["Admin Auth"])
def change_admin_password(request: Request, response: Response, passwords: schemas.AdminPasswordChangeRequest, db: Session = Depends(get_db)):
    user = current_admin(request, db)
    if not user:
        raise HTTPException(status_code=401, detail="Admin authentication required")
    if not verify_password(passwords.current_password, user.password_hash):
        raise HTTPException(status_code=400, detail="Current password is incorrect")
    user.password_hash = hash_password(passwords.new_password)
    user.password_changed_at = datetime.utcnow()
    audit(db, "password_change", user.id, request)
    db.commit()
    return schemas.AdminAuthResponse(authenticated=True, username=user.username, password_expired=False)

# ==============================================================================
# Health Check Endpoint
# ==============================================================================
@app.get("/api/health", tags=["Health"])
def health_check(db: Session = Depends(get_db)):
    try:
        db.execute(text("SELECT 1"))
    except Exception as error:
        raise HTTPException(status_code=503, detail="Database connection failed") from error
    return {
        "status": "online",
        "database": "connected",
        "timestamp": datetime.utcnow().isoformat(),
        "storage": "postgresql",
        "ml_model_loaded": ml_engine.is_trained,
    }

# ==============================================================================
# ==============================================================================
# 0. SITE PROFILE ENDPOINTS
# ==============================================================================
def _parse_hero_roles(raw_roles: Optional[str]) -> List[str]:
    if not raw_roles:
        return ["Cyber Security Enthusiast", "Web Developer"]
    try:
        parsed = json.loads(raw_roles)
        if isinstance(parsed, list):
            roles = [str(role).strip() for role in parsed if str(role).strip()]
            if roles:
                return roles
    except (json.JSONDecodeError, TypeError):
        pass
    roles = [role.strip() for role in raw_roles.split(",") if role.strip()]
    return roles or ["Cyber Security Enthusiast", "Web Developer"]


def _serialize_profile(profile: models.SiteProfile) -> schemas.SiteProfileResponse:
    return schemas.SiteProfileResponse(
        id=profile.id,
        brand_name=profile.brand_name,
        full_name=profile.full_name,
        hero_roles=_parse_hero_roles(profile.hero_roles),
        hero_welcome_text=profile.hero_welcome_text,
        about_title=profile.about_title,
        about_description=profile.about_description,
        logo_url=profile.logo_url or "colored-logo.png",
        updated_at=profile.updated_at,
    )


def _get_or_create_profile(db: Session) -> models.SiteProfile:
    profile = db.query(models.SiteProfile).order_by(models.SiteProfile.id.asc()).first()
    if not profile:
        profile = models.SiteProfile(
            brand_name="Sachin",
            full_name="Sachin Burman",
            hero_roles=json.dumps(["Cyber Security Enthusiast", "Web Developer"]),
            hero_welcome_text="Welcome to my personal portfolio. I build high-quality web UI interfaces with a focus on simplicity, security, and usability.",
            about_title="UI Designer & Cyber Security Student",
            about_description="I am a passionate Designer and Cyber Security student from Pune, Maharashtra. With a strong focus on web development, UI design, and Digital Forensics, I build intuitive and secure digital experiences. I am constantly expanding my skill set with cutting-edge technologies.",
            logo_url="colored-logo.png",
        )
        db.add(profile)
        db.commit()
        db.refresh(profile)
    return profile


@app.get("/api/profile", response_model=schemas.SiteProfileResponse, tags=["Profile"])
def get_site_profile(db: Session = Depends(get_db)):
    return _serialize_profile(_get_or_create_profile(db))


@app.put("/api/profile", response_model=schemas.SiteProfileResponse, tags=["Profile"])
def update_site_profile(profile_in: schemas.SiteProfileUpdate, db: Session = Depends(get_db)):
    profile = _get_or_create_profile(db)
    cleaned_roles = [role.strip() for role in profile_in.hero_roles if role.strip()]
    if not cleaned_roles:
        raise HTTPException(status_code=422, detail="At least one hero role is required")

    profile.brand_name = profile_in.brand_name.strip()
    profile.full_name = profile_in.full_name.strip()
    profile.hero_roles = json.dumps(cleaned_roles)
    profile.hero_welcome_text = profile_in.hero_welcome_text.strip()
    profile.about_title = profile_in.about_title.strip()
    profile.about_description = profile_in.about_description.strip()
    if profile_in.logo_url is not None:
        profile.logo_url = profile_in.logo_url
    profile.updated_at = datetime.utcnow()

    db.commit()
    db.refresh(profile)
    return _serialize_profile(profile)


# 1. PROJECTS ENDPOINTS
# ==============================================================================
@app.get("/api/projects", response_model=List[schemas.ProjectResponse], tags=["Projects"])
def get_projects(
    category: Optional[str] = None,
    search: Optional[str] = None,
    db: Session = Depends(get_db)
):
    query = db.query(models.Project)
    if category and category.lower() != "all":
        query = query.filter(models.Project.category.ilike(f"%{category}%"))
    if search:
        search_fmt = f"%{search}%"
        query = query.filter(
            (models.Project.title.ilike(search_fmt)) |
            (models.Project.description.ilike(search_fmt)) |
            (models.Project.tags.ilike(search_fmt))
        )
    return query.order_by(models.Project.id.desc()).all()

@app.get("/api/projects/{project_id}", response_model=schemas.ProjectResponse, tags=["Projects"])
def get_project(project_id: int, db: Session = Depends(get_db)):
    project = db.query(models.Project).filter(models.Project.id == project_id).first()
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    return project

@app.post("/api/projects", response_model=schemas.ProjectResponse, status_code=status.HTTP_201_CREATED, tags=["Projects"])
def create_project(project_in: schemas.ProjectCreate, db: Session = Depends(get_db)):
    category = project_in.category
    tags = project_in.tags

    if not category or category in ["General", ""]:
        ml_res = ml_engine.categorize_and_tag(project_in.title, project_in.description or "")
        category = ml_res["category"]
        if not tags:
            tags = ", ".join(ml_res["suggested_tags"])

    new_project = models.Project(
        title=project_in.title,
        description=project_in.description,
        category=category,
        tags=tags,
        image_url=project_in.image_url,
        external_url=project_in.external_url
    )
    db.add(new_project)
    db.commit()
    db.refresh(new_project)
    return new_project

@app.put("/api/projects/{project_id}", response_model=schemas.ProjectResponse, tags=["Projects"])
def update_project(project_id: int, project_update: schemas.ProjectUpdate, db: Session = Depends(get_db)):
    project = db.query(models.Project).filter(models.Project.id == project_id).first()
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    update_data = project_update.model_dump(exclude_unset=True)
    for key, value in update_data.items():
        setattr(project, key, value)

    db.commit()
    db.refresh(project)
    return project

@app.delete("/api/projects/{project_id}", status_code=status.HTTP_204_NO_CONTENT, tags=["Projects"])
def delete_project(project_id: int, db: Session = Depends(get_db)):
    project = db.query(models.Project).filter(models.Project.id == project_id).first()
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    db.delete(project)
    db.commit()
    return None

# ==============================================================================
# 2. SKILLS ENDPOINTS
# ==============================================================================
@app.get("/api/skills", response_model=List[schemas.SkillResponse], tags=["Skills"])
def get_skills(category: Optional[str] = None, db: Session = Depends(get_db)):
    query = db.query(models.Skill)
    if category and category.lower() != "all":
        query = query.filter(models.Skill.category.ilike(f"%{category}%"))
    return query.order_by(models.Skill.id.asc()).all()

@app.get("/api/skills/{skill_id}", response_model=schemas.SkillResponse, tags=["Skills"])
def get_skill(skill_id: int, db: Session = Depends(get_db)):
    skill = db.query(models.Skill).filter(models.Skill.id == skill_id).first()
    if not skill:
        raise HTTPException(status_code=404, detail="Skill not found")
    return skill

@app.post("/api/skills", response_model=schemas.SkillResponse, status_code=status.HTTP_201_CREATED, tags=["Skills"])
def create_skill(skill_in: schemas.SkillCreate, db: Session = Depends(get_db)):
    new_skill = models.Skill(**skill_in.model_dump())
    db.add(new_skill)
    db.commit()
    db.refresh(new_skill)
    return new_skill

@app.put("/api/skills/{skill_id}", response_model=schemas.SkillResponse, tags=["Skills"])
def update_skill(skill_id: int, skill_update: schemas.SkillUpdate, db: Session = Depends(get_db)):
    skill = db.query(models.Skill).filter(models.Skill.id == skill_id).first()
    if not skill:
        raise HTTPException(status_code=404, detail="Skill not found")

    update_data = skill_update.model_dump(exclude_unset=True)
    for key, value in update_data.items():
        setattr(skill, key, value)

    db.commit()
    db.refresh(skill)
    return skill

@app.delete("/api/skills/{skill_id}", status_code=status.HTTP_204_NO_CONTENT, tags=["Skills"])
def delete_skill(skill_id: int, db: Session = Depends(get_db)):
    skill = db.query(models.Skill).filter(models.Skill.id == skill_id).first()
    if not skill:
        raise HTTPException(status_code=404, detail="Skill not found")
    db.delete(skill)
    db.commit()
    return None

# ==============================================================================
# 3. WEBSITES ENDPOINTS
# ==============================================================================
@app.get("/api/websites", response_model=List[schemas.WebsiteResponse], tags=["Websites"])
def get_websites(db: Session = Depends(get_db)):
    return db.query(models.Website).order_by(models.Website.id.desc()).all()

@app.get("/api/websites/{website_id}", response_model=schemas.WebsiteResponse, tags=["Websites"])
def get_website(website_id: int, db: Session = Depends(get_db)):
    item = db.query(models.Website).filter(models.Website.id == website_id).first()
    if not item:
        raise HTTPException(status_code=404, detail="Website not found")
    return item

@app.post("/api/websites", response_model=schemas.WebsiteResponse, status_code=status.HTTP_201_CREATED, tags=["Websites"])
def create_website(item_in: schemas.WebsiteCreate, db: Session = Depends(get_db)):
    new_item = models.Website(**item_in.model_dump())
    db.add(new_item)
    db.commit()
    db.refresh(new_item)
    return new_item

@app.put("/api/websites/{website_id}", response_model=schemas.WebsiteResponse, tags=["Websites"])
def update_website(website_id: int, item_update: schemas.WebsiteUpdate, db: Session = Depends(get_db)):
    item = db.query(models.Website).filter(models.Website.id == website_id).first()
    if not item:
        raise HTTPException(status_code=404, detail="Website not found")
    for key, value in item_update.model_dump(exclude_unset=True).items():
        setattr(item, key, value)
    db.commit()
    db.refresh(item)
    return item

@app.delete("/api/websites/{website_id}", status_code=status.HTTP_204_NO_CONTENT, tags=["Websites"])
def delete_website(website_id: int, db: Session = Depends(get_db)):
    item = db.query(models.Website).filter(models.Website.id == website_id).first()
    if not item:
        raise HTTPException(status_code=404, detail="Website not found")
    db.delete(item)
    db.commit()
    return None

# ==============================================================================
# 4. BLOGS ENDPOINTS
# ==============================================================================
@app.get("/api/blogs", response_model=List[schemas.BlogResponse], tags=["Blogs"])
def get_blogs(category: Optional[str] = None, db: Session = Depends(get_db)):
    query = db.query(models.Blog)
    if category and category.lower() != "all":
        query = query.filter(models.Blog.category.ilike(f"%{category}%"))
    return query.order_by(models.Blog.id.desc()).all()

@app.get("/api/blogs/{blog_id}", response_model=schemas.BlogResponse, tags=["Blogs"])
def get_blog(blog_id: int, db: Session = Depends(get_db)):
    item = db.query(models.Blog).filter(models.Blog.id == blog_id).first()
    if not item:
        raise HTTPException(status_code=404, detail="Blog not found")
    return item

@app.post("/api/blogs", response_model=schemas.BlogResponse, status_code=status.HTTP_201_CREATED, tags=["Blogs"])
def create_blog(blog_in: schemas.BlogCreate, db: Session = Depends(get_db)):
    category = blog_in.category
    tags = blog_in.tags

    if not category or category in ["General", ""]:
        ml_res = ml_engine.categorize_and_tag(blog_in.title, f"{blog_in.summary or ''} {blog_in.content or ''}")
        category = ml_res["category"]
        if not tags:
            tags = ", ".join(ml_res["suggested_tags"])

    new_item = models.Blog(
        title=blog_in.title,
        summary=blog_in.summary,
        content=blog_in.content,
        category=category,
        tags=tags,
        url=blog_in.url,
        image_url=blog_in.image_url
    )
    db.add(new_item)
    db.commit()
    db.refresh(new_item)
    return new_item

@app.put("/api/blogs/{blog_id}", response_model=schemas.BlogResponse, tags=["Blogs"])
def update_blog(blog_id: int, item_update: schemas.BlogUpdate, db: Session = Depends(get_db)):
    item = db.query(models.Blog).filter(models.Blog.id == blog_id).first()
    if not item:
        raise HTTPException(status_code=404, detail="Blog not found")
    for key, value in item_update.model_dump(exclude_unset=True).items():
        setattr(item, key, value)
    db.commit()
    db.refresh(item)
    return item

@app.delete("/api/blogs/{blog_id}", status_code=status.HTTP_204_NO_CONTENT, tags=["Blogs"])
def delete_blog(blog_id: int, db: Session = Depends(get_db)):
    item = db.query(models.Blog).filter(models.Blog.id == blog_id).first()
    if not item:
        raise HTTPException(status_code=404, detail="Blog not found")
    db.delete(item)
    db.commit()
    return None

# ==============================================================================
# 5. CERTIFICATIONS ENDPOINTS
# ==============================================================================
@app.get("/api/certifications", response_model=List[schemas.CertificationResponse], tags=["Certifications"])
def get_certifications(db: Session = Depends(get_db)):
    return db.query(models.Certification).order_by(models.Certification.id.desc()).all()

@app.get("/api/certifications/{cert_id}", response_model=schemas.CertificationResponse, tags=["Certifications"])
def get_certification(cert_id: int, db: Session = Depends(get_db)):
    item = db.query(models.Certification).filter(models.Certification.id == cert_id).first()
    if not item:
        raise HTTPException(status_code=404, detail="Certification not found")
    return item

@app.post("/api/certifications", response_model=schemas.CertificationResponse, status_code=status.HTTP_201_CREATED, tags=["Certifications"])
def create_certification(item_in: schemas.CertificationCreate, db: Session = Depends(get_db)):
    new_item = models.Certification(**item_in.model_dump())
    db.add(new_item)
    db.commit()
    db.refresh(new_item)
    return new_item

@app.put("/api/certifications/{cert_id}", response_model=schemas.CertificationResponse, tags=["Certifications"])
def update_certification(cert_id: int, item_update: schemas.CertificationUpdate, db: Session = Depends(get_db)):
    item = db.query(models.Certification).filter(models.Certification.id == cert_id).first()
    if not item:
        raise HTTPException(status_code=404, detail="Certification not found")
    for key, value in item_update.model_dump(exclude_unset=True).items():
        setattr(item, key, value)
    db.commit()
    db.refresh(item)
    return item

@app.delete("/api/certifications/{cert_id}", status_code=status.HTTP_204_NO_CONTENT, tags=["Certifications"])
def delete_certification(cert_id: int, db: Session = Depends(get_db)):
    item = db.query(models.Certification).filter(models.Certification.id == cert_id).first()
    if not item:
        raise HTTPException(status_code=404, detail="Certification not found")
    _cleanup_media_if_unused(db, item.image_url)
    db.delete(item)
    db.commit()
    return None

# ==============================================================================
# 6. COURSES & LICENSES ENDPOINTS
# ==============================================================================
@app.get("/api/courses", response_model=List[schemas.CourseLicenseResponse], tags=["Courses & Licenses"])
def get_courses(db: Session = Depends(get_db)):
    return db.query(models.CourseLicense).order_by(models.CourseLicense.id.desc()).all()

@app.get("/api/courses/{course_id}", response_model=schemas.CourseLicenseResponse, tags=["Courses & Licenses"])
def get_course(course_id: int, db: Session = Depends(get_db)):
    item = db.query(models.CourseLicense).filter(models.CourseLicense.id == course_id).first()
    if not item:
        raise HTTPException(status_code=404, detail="Course not found")
    return item

@app.post("/api/courses", response_model=schemas.CourseLicenseResponse, status_code=status.HTTP_201_CREATED, tags=["Courses & Licenses"])
def create_course(item_in: schemas.CourseLicenseCreate, db: Session = Depends(get_db)):
    new_item = models.CourseLicense(**item_in.model_dump())
    db.add(new_item)
    db.commit()
    db.refresh(new_item)
    return new_item

@app.put("/api/courses/{course_id}", response_model=schemas.CourseLicenseResponse, tags=["Courses & Licenses"])
def update_course(course_id: int, item_update: schemas.CourseLicenseUpdate, db: Session = Depends(get_db)):
    item = db.query(models.CourseLicense).filter(models.CourseLicense.id == course_id).first()
    if not item:
        raise HTTPException(status_code=404, detail="Course not found")
    for key, value in item_update.model_dump(exclude_unset=True).items():
        setattr(item, key, value)
    db.commit()
    db.refresh(item)
    return item

@app.delete("/api/courses/{course_id}", status_code=status.HTTP_204_NO_CONTENT, tags=["Courses & Licenses"])
def delete_course(course_id: int, db: Session = Depends(get_db)):
    item = db.query(models.CourseLicense).filter(models.CourseLicense.id == course_id).first()
    if not item:
        raise HTTPException(status_code=404, detail="Course not found")
    db.delete(item)
    db.commit()
    return None

# ==============================================================================
# 7. PHOTOS ENDPOINTS
# ==============================================================================
@app.get("/api/photos", response_model=List[schemas.PhotoResponse], tags=["Photos"])
def get_photos(db: Session = Depends(get_db)):
    return db.query(models.Photo).order_by(models.Photo.id.desc()).all()

@app.get("/api/photos/{photo_id}", response_model=schemas.PhotoResponse, tags=["Photos"])
def get_photo(photo_id: int, db: Session = Depends(get_db)):
    item = db.query(models.Photo).filter(models.Photo.id == photo_id).first()
    if not item:
        raise HTTPException(status_code=404, detail="Photo not found")
    return item

@app.post("/api/photos", response_model=schemas.PhotoResponse, status_code=status.HTTP_201_CREATED, tags=["Photos"])
def create_photo(item_in: schemas.PhotoCreate, db: Session = Depends(get_db)):
    new_item = models.Photo(**item_in.model_dump())
    db.add(new_item)
    db.commit()
    db.refresh(new_item)
    return new_item

@app.put("/api/photos/{photo_id}", response_model=schemas.PhotoResponse, tags=["Photos"])
def update_photo(photo_id: int, item_update: schemas.PhotoUpdate, db: Session = Depends(get_db)):
    item = db.query(models.Photo).filter(models.Photo.id == photo_id).first()
    if not item:
        raise HTTPException(status_code=404, detail="Photo not found")
    for key, value in item_update.model_dump(exclude_unset=True).items():
        setattr(item, key, value)
    db.commit()
    db.refresh(item)
    return item

@app.delete("/api/photos/{photo_id}", status_code=status.HTTP_204_NO_CONTENT, tags=["Photos"])
def delete_photo(photo_id: int, db: Session = Depends(get_db)):
    item = db.query(models.Photo).filter(models.Photo.id == photo_id).first()
    if not item:
        raise HTTPException(status_code=404, detail="Photo not found")
    _cleanup_media_if_unused(db, item.image_url)
    db.delete(item)
    db.commit()
    return None

# ==============================================================================
# 8. LINKS / URLS ENDPOINTS
# ==============================================================================
@app.get("/api/links", response_model=List[schemas.LinkUrlResponse], tags=["Links"])
def get_links(db: Session = Depends(get_db)):
    return db.query(models.LinkUrl).order_by(models.LinkUrl.id.asc()).all()

@app.get("/api/links/{link_id}", response_model=schemas.LinkUrlResponse, tags=["Links"])
def get_link(link_id: int, db: Session = Depends(get_db)):
    item = db.query(models.LinkUrl).filter(models.LinkUrl.id == link_id).first()
    if not item:
        raise HTTPException(status_code=404, detail="Link not found")
    return item

@app.post("/api/links", response_model=schemas.LinkUrlResponse, status_code=status.HTTP_201_CREATED, tags=["Links"])
def create_link(item_in: schemas.LinkUrlCreate, db: Session = Depends(get_db)):
    new_item = models.LinkUrl(**item_in.model_dump())
    db.add(new_item)
    db.commit()
    db.refresh(new_item)
    return new_item

@app.put("/api/links/{link_id}", response_model=schemas.LinkUrlResponse, tags=["Links"])
def update_link(link_id: int, item_update: schemas.LinkUrlUpdate, db: Session = Depends(get_db)):
    item = db.query(models.LinkUrl).filter(models.LinkUrl.id == link_id).first()
    if not item:
        raise HTTPException(status_code=404, detail="Link not found")
    for key, value in item_update.model_dump(exclude_unset=True).items():
        setattr(item, key, value)
    db.commit()
    db.refresh(item)
    return item

@app.delete("/api/links/{link_id}", status_code=status.HTTP_204_NO_CONTENT, tags=["Links"])
def delete_link(link_id: int, db: Session = Depends(get_db)):
    item = db.query(models.LinkUrl).filter(models.LinkUrl.id == link_id).first()
    if not item:
        raise HTTPException(status_code=404, detail="Link not found")
    db.delete(item)
    db.commit()
    return None

# ==============================================================================
# 9. CONTACT FORM MESSAGES ENDPOINTS
# ==============================================================================
@app.post("/api/contact", response_model=schemas.ContactMessageResponse, status_code=status.HTTP_201_CREATED, tags=["Contact"])
def submit_contact_form(msg_in: schemas.ContactMessageCreate, db: Session = Depends(get_db)):
    record = models.ContactMessage(
        full_name=msg_in.full_name,
        email=msg_in.email,
        mobile=msg_in.mobile,
        subject=msg_in.subject,
        message=msg_in.message,
        status="pending",
    )
    db.add(record)
    db.commit()
    db.refresh(record)

    try:
        send_contact_emails(msg_in)
    except Exception as error:
        print(f"Failed to send contact email: {error}")
        raise HTTPException(status_code=503, detail="Email delivery is temporarily unavailable. Please try again later.") from error

    return record

@app.get("/api/contact", response_model=List[schemas.ContactMessageResponse], tags=["Contact"])
def get_contact_messages(db: Session = Depends(get_db)):
    return db.query(models.ContactMessage).order_by(models.ContactMessage.id.desc()).all()

# ==============================================================================
# 10. MACHINE LEARNING CATEGORIZATION & TAGGING API
# ==============================================================================
@app.post("/api/ml/categorize", response_model=schemas.MLCategorizeResponse, tags=["Machine Learning"])
def ml_categorize(req: schemas.MLCategorizeRequest):
    res = ml_engine.categorize_and_tag(
        title=req.title or "",
        description=req.description or "",
        text=req.text or ""
    )
    return schemas.MLCategorizeResponse(
        category=res["category"],
        confidence=res["confidence"],
        suggested_tags=res["suggested_tags"],
        category_scores=res["category_scores"]
    )

# ==============================================================================
# 11. MEDIA UPLOAD ENDPOINT (Persistent Supabase PostgreSQL Storage)
# ==============================================================================
MAX_MEDIA_BYTES = 10 * 1024 * 1024  # 10 MB
ALLOWED_MEDIA_TYPES = {
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "image/gif": ".gif",
    "application/pdf": ".pdf",
}
EXT_TO_MEDIA_TYPE = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".pdf": "application/pdf",
}


def _sanitize_filename(filename: Optional[str], default_ext: str) -> str:
    base = os.path.basename((filename or "").strip()) or f"upload{default_ext}"
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", base).strip("._")
    if not cleaned:
        cleaned = f"upload{default_ext}"
    if "." not in cleaned:
        cleaned = f"{cleaned}{default_ext}"
    return cleaned[:200]


def _extract_media_id(url: Optional[str]) -> Optional[str]:
    if not url:
        return None
    match = re.search(r"/api/media/([A-Za-z0-9_-]+)", url)
    return match.group(1) if match else None


def _cleanup_media_if_unused(db: Session, url: Optional[str]) -> None:
    media_id = _extract_media_id(url)
    if not media_id:
        return
    media = db.query(models.MediaFile).filter(models.MediaFile.id == media_id).first()
    if media:
        db.delete(media)


@app.post("/api/upload", tags=["Media"])
async def upload_file(file: UploadFile = File(...), db: Session = Depends(get_db)):
    raw_name = file.filename or "upload"
    ext = os.path.splitext(raw_name)[1].lower()
    content_type = (file.content_type or "").split(";")[0].strip().lower()

    if content_type in ("", "application/octet-stream") and ext in EXT_TO_MEDIA_TYPE:
        content_type = EXT_TO_MEDIA_TYPE[ext]
    elif content_type == "image/jpg":
        content_type = "image/jpeg"

    if content_type not in ALLOWED_MEDIA_TYPES:
        raise HTTPException(
            status_code=415,
            detail="Unsupported file type. Upload JPG, PNG, WebP, GIF, or PDF files.",
        )

    content = await file.read(MAX_MEDIA_BYTES + 1)
    if not content:
        raise HTTPException(status_code=400, detail="Uploaded file is empty.")
    if len(content) > MAX_MEDIA_BYTES:
        raise HTTPException(status_code=413, detail="File must be 10 MB or smaller.")

    if content_type == "application/pdf":
        if not content.lstrip().startswith(b"%PDF"):
            raise HTTPException(status_code=400, detail="Invalid PDF file.")
    else:
        try:
            with Image.open(io.BytesIO(content)) as img:
                img.verify()
        except (UnidentifiedImageError, OSError, ValueError) as error:
            raise HTTPException(status_code=400, detail="Invalid or corrupted image file.") from error

    safe_name = _sanitize_filename(raw_name, ALLOWED_MEDIA_TYPES[content_type])
    file_id = uuid.uuid4().hex
    digest = hashlib.sha256(content).hexdigest()

    media = models.MediaFile(
        id=file_id,
        filename=safe_name,
        content_type=content_type,
        size_bytes=len(content),
        sha256=digest,
        data=content,
    )
    db.add(media)
    db.commit()

    media_url = f"/api/media/{file_id}"
    if content_type == "application/pdf":
        media_url = f"{media_url}?type=pdf"

    return {
        "file_id": file_id,
        "filename": safe_name,
        "content_type": content_type,
        "size_bytes": len(content),
        "url": media_url,
    }


@app.get("/api/media/{file_id}", tags=["Media"])
def serve_media_file(file_id: str, request: Request, db: Session = Depends(get_db)):
    media = db.query(models.MediaFile).filter(models.MediaFile.id == file_id).first()
    if not media:
        raise HTTPException(status_code=404, detail="Media file not found")

    etag = f'"{media.sha256}"'
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers={"ETag": etag})

    return Response(
        content=media.data,
        media_type=media.content_type,
        headers={
            "Content-Disposition": f'inline; filename="{media.filename}"',
            "Cache-Control": "public, max-age=31536000, immutable",
            "ETag": etag,
            "X-Content-Type-Options": "nosniff",
        },
    )

# ==============================================================================
# Frontend Files / Cloud Health Check
# ==============================================================================
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
FRONTEND_DIR = BASE_DIR if os.path.exists(os.path.join(BASE_DIR, "index.html")) else os.path.dirname(BASE_DIR)

@app.get("/", include_in_schema=False)
def serve_portfolio():
    index_path = os.path.join(FRONTEND_DIR, "index.html")
    if os.path.exists(index_path):
        return FileResponse(index_path)
    return JSONResponse({
        "status": "online",
        "message": "Portfolio FastAPI + ML Backend is running successfully on Render!",
        "docs_url": "/docs"
    })

@app.get("/main.js", include_in_schema=False)
def serve_main_script():
    path = os.path.join(FRONTEND_DIR, "main.js")
    if os.path.exists(path):
        return FileResponse(path, media_type="text/javascript")
    raise HTTPException(status_code=404, detail="File not found")

@app.get("/admin.html", include_in_schema=False)
def serve_admin_dashboard():
    path = os.path.join(FRONTEND_DIR, "admin.html")
    if os.path.exists(path):
        return FileResponse(path)
    raise HTTPException(status_code=404, detail="File not found")

@app.get("/colored-logo.png", include_in_schema=False)
def serve_logo():
    path = os.path.join(FRONTEND_DIR, "colored-logo.png")
    if os.path.exists(path):
        return FileResponse(path, media_type="image/png")
    raise HTTPException(status_code=404, detail="File not found")

if __name__ == "__main__":
    import socket
    import uvicorn

    port = 8001
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        if probe.connect_ex(("127.0.0.1", port)) == 0:
            port = 8002
            print("Port 8001 is already in use; starting the server on port 8002.")
    uvicorn.run("main:app", host="127.0.0.1", port=port, reload=True)
