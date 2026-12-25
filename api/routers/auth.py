"""Routes for the auth area, moved verbatim from main.py (issue #57)."""

import os
import secrets
from datetime import timedelta, timezone
from fastapi import APIRouter, Depends, Header, HTTPException, Response, Request
from sqlalchemy import select
from sqlalchemy.orm import Session
from database import get_db
from models import AuthAttempt, EmailOutbox, EmailVerificationToken, LoginSession, PasswordResetToken, StoreMember, User
from schemas import Credentials, EmailVerificationConfirm, PasswordResetConfirm, PasswordResetRequest
import main
from main import (
    SESSION_DAYS,
    auth_key,
    current_user,
    hash_password,
    ip_bucket,
    queue_email,
    queue_email_verification,
    record_auth_attempts,
    suspension_message,
    token_digest,
    utcnow,
    verify_password,
)

router = APIRouter()


@router.post("/auth/register", status_code=201)
def register(data: Credentials, request: Request, response: Response, db: Session = Depends(get_db)):
    record_auth_attempts(db, main.enforce_auth_limit(db, "register-ip", ip_bucket(main.client_ip(request))))
    if db.scalar(select(User.id).where(User.email == data.email)):
        raise HTTPException(409, "An account with this email already exists")
    user = User(email=data.email, password_hash=hash_password(data.password))
    db.add(user)
    db.flush()
    db.query(StoreMember).filter(StoreMember.email == user.email, StoreMember.user_id.is_(None)).update({StoreMember.user_id: user.id})
    raw_token = secrets.token_urlsafe(32)
    db.add(LoginSession(token_hash=token_digest(raw_token), user_id=user.id, expires_at=utcnow() + timedelta(days=SESSION_DAYS)))
    db.commit()
    response.headers["Cache-Control"] = "no-store"
    return {"token": raw_token, "user": {"id": user.id, "email": user.email, "email_verified": bool(user.email_verified_at)}}


@router.post("/auth/login")
def login(data: Credentials, request: Request, response: Response, db: Session = Depends(get_db)):
    # All buckets are checked before PBKDF2 so a locked-out request never reveals whether the password was right.
    # The strict bucket is per account per source, so an attacker elsewhere cannot lock the owner out; the loose
    # per-email ceiling (cleared by a password reset) caps distributed spraying.
    ip = ip_bucket(main.client_ip(request))
    keys = [
        main.enforce_auth_limit(db, "login-ip", ip),
        main.enforce_auth_limit(db, "login-email-ip", f"{data.email}|{ip}"),
        main.enforce_auth_limit(db, "login-email", data.email),
    ]
    user = db.scalar(select(User).where(User.email == data.email))
    if not user or not verify_password(data.password, user.password_hash):
        record_auth_attempts(db, *keys)
        raise HTTPException(401, "Email or password is incorrect")
    if user.suspended_at:
        raise HTTPException(403, suspension_message("This account is suspended", user.suspension_reason))
    db.query(AuthAttempt).filter(AuthAttempt.key_hash == keys[1]).delete(synchronize_session=False)
    raw_token = secrets.token_urlsafe(32)
    db.add(LoginSession(token_hash=token_digest(raw_token), user_id=user.id, expires_at=utcnow() + timedelta(days=SESSION_DAYS)))
    db.commit()
    response.headers["Cache-Control"] = "no-store"
    return {"token": raw_token, "user": {"id": user.id, "email": user.email, "email_verified": bool(user.email_verified_at)}}


@router.post("/auth/email-verification/request")
def request_email_verification(user: User = Depends(current_user), db: Session = Depends(get_db)):
    if user.email_verified_at:
        return {"email_verified": True}
    record_auth_attempts(db, main.enforce_auth_limit(db, "verify-user", str(user.id)))
    now = utcnow()
    recent = db.scalar(
        select(EmailOutbox.id)
        .where(
            EmailOutbox.event_key.like(f"email-verification:{user.id}:%"),
            EmailOutbox.created_at >= now - timedelta(minutes=1),
        )
        .limit(1)
    )
    if not recent:
        queue_email_verification(db, user)
        db.commit()
    return {"email_verified": False, "message": "Verification email queued."}


@router.post("/auth/email-verification/confirm")
def confirm_email_verification(data: EmailVerificationConfirm, user: User = Depends(current_user), db: Session = Depends(get_db)):
    token = db.get(EmailVerificationToken, token_digest(data.token))
    expires = token.expires_at.replace(tzinfo=timezone.utc) if token and token.expires_at.tzinfo is None else (token.expires_at if token else None)
    if not token or token.used_at or expires <= utcnow():
        raise HTTPException(400, "This verification link is invalid or expired. Request a new one.")
    # Bound to the signed-in account: otherwise someone who registered your address first could
    # get you to verify their account (and its pending team invites) by clicking the link.
    if token.user_id != user.id:
        raise HTTPException(400, "This verification link belongs to a different account. Sign in with the account that requested it.")
    token.used_at = utcnow()
    user.email_verified_at = utcnow()
    db.commit()
    return {"email_verified": True}


@router.post("/auth/password-reset/request")
def request_password_reset(data: PasswordResetRequest, request: Request, db: Session = Depends(get_db)):
    """Queue a one-time reset link without revealing whether the email is registered."""
    record_auth_attempts(db, main.enforce_auth_limit(db, "reset-ip", ip_bucket(main.client_ip(request))))
    generic = {"message": "If an account exists for that email, a reset link will be sent."}
    user = db.scalar(select(User).where(User.email == data.email))
    if not user:
        return generic
    now = utcnow()
    cutoff = now - timedelta(minutes=1)
    recent = db.scalar(
        select(EmailOutbox.id)
        .where(
            EmailOutbox.event_key.like(f"password-reset:{user.id}:%"),
            EmailOutbox.created_at >= cutoff,
        )
        .limit(1)
    )
    if recent:
        return generic
    raw_token = secrets.token_urlsafe(32)
    db.query(PasswordResetToken).filter(
        PasswordResetToken.user_id == user.id,
        PasswordResetToken.used_at.is_(None),
    ).update({PasswordResetToken.used_at: now})
    db.add(
        PasswordResetToken(
            token_hash=token_digest(raw_token),
            user_id=user.id,
            expires_at=now + timedelta(minutes=30),
        )
    )
    app_url = os.getenv("PUBLIC_APP_URL", "http://localhost:8788").rstrip("/")
    queue_email(
        db,
        f"password-reset:{user.id}:{int(now.timestamp() // 60)}",
        user.email,
        "Reset your Marketday password",
        f"Reset your Marketday password within 30 minutes: {app_url}/reset-password.html#token={raw_token}",
    )
    db.commit()
    return generic


@router.post("/auth/password-reset/confirm", status_code=204)
def confirm_password_reset(data: PasswordResetConfirm, db: Session = Depends(get_db)):
    token = db.get(PasswordResetToken, token_digest(data.token))
    expires = token.expires_at.replace(tzinfo=timezone.utc) if token and token.expires_at.tzinfo is None else (token.expires_at if token else None)
    if not token or token.used_at or expires <= utcnow():
        raise HTTPException(400, "This reset link is invalid or expired. Request a new one.")
    user = db.get(User, token.user_id)
    if not user:
        raise HTTPException(400, "This reset link is invalid or expired. Request a new one.")
    token.used_at = utcnow()
    user.password_hash = hash_password(data.new_password)
    user.email_verified_at = user.email_verified_at or utcnow()  # the reset link proved control of the address
    db.query(LoginSession).filter(LoginSession.user_id == user.id).delete()
    db.query(AuthAttempt).filter(AuthAttempt.key_hash == auth_key("login-email", user.email)).delete(synchronize_session=False)
    db.commit()
    return Response(status_code=204)


@router.get("/auth/me")
def me(user: User = Depends(current_user)):
    return {"id": user.id, "email": user.email, "email_verified": bool(user.email_verified_at)}


@router.post("/auth/logout", status_code=204)
def logout(authorization: str | None = Header(default=None), db: Session = Depends(get_db)):
    if authorization and authorization.startswith("Bearer "):
        db.query(LoginSession).filter(LoginSession.token_hash == token_digest(authorization[7:].strip())).delete()
        db.commit()
    return Response(status_code=204)
