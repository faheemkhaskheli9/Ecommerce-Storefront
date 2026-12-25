"""Routes for the admin area, moved verbatim from main.py (issue #57)."""

from datetime import timedelta
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session
from database import get_db
from email_worker import worker_status
from models import AbuseReport, AuditLog, Customer, EmailOutbox, LoginSession, Order, Product, Store, StoreMember, User
from schemas import AbuseReportCreate, AbuseReportResolution, SuspensionUpdate
import main
from main import (
    PAGE_LIMIT_DEFAULT,
    PAGE_LIMIT_MAX,
    admin_audit,
    admin_store_row,
    admin_user_row,
    apply_suspension,
    as_utc,
    ip_bucket,
    mask_email,
    platform_admin,
    record_auth_attempts,
    utcnow,
)

router = APIRouter()


@router.post("/stores/{slug}/reports", status_code=202)
def report_store(slug: str, data: AbuseReportCreate, request: Request, db: Session = Depends(get_db)):
    """Anyone can report a store or product; the report is only ever readable by platform admins."""
    store = main.public_store_or_404(slug, db)
    record_auth_attempts(db, main.enforce_auth_limit(db, "report-ip", ip_bucket(main.client_ip(request))))
    product_id = (
        data.product_id if data.product_id and db.scalar(select(Product.id).where(Product.id == data.product_id, Product.store_id == store.id)) else None
    )
    db.add(AbuseReport(store_id=store.id, product_id=product_id, reporter_email=data.reporter_email, reason=data.reason, details=data.details))
    db.commit()
    return {"received": True}


@router.get("/admin/search")
def admin_search(q: str = Query(min_length=2, max_length=120), admin: User = Depends(platform_admin), db: Session = Depends(get_db)):
    like = f"%{q.strip().lower()}%"
    stores = db.execute(
        select(Store, User.email)
        .join(User, Store.owner_id == User.id)
        .where(
            or_(
                func.lower(Store.slug).like(like),
                func.lower(Store.name).like(like),
                func.lower(User.email).like(like),
                func.lower(func.coalesce(Store.custom_domain, "")).like(like),
            )
        )
        .order_by(Store.id)
        .limit(25)
    ).all()
    users = db.scalars(select(User).where(func.lower(User.email).like(like)).order_by(User.id).limit(25)).all()
    orders = db.execute(
        select(Order, Store.slug)
        .join(Store, Order.store_id == Store.id)
        .where(or_(func.lower(Order.order_number).like(like), func.lower(Order.buyer_email).like(like)))
        .order_by(Order.id.desc())
        .limit(25)
    ).all()
    return {
        "stores": [admin_store_row(store, email) for store, email in stores],
        "accounts": [admin_user_row(user) for user in users],
        "orders": [
            {
                "order_number": order.order_number,
                "store_slug": slug,
                "status": order.status,
                "payment_status": order.payment_status,
                "total": float(order.total),
                "currency": order.currency,
                "buyer_email": mask_email(order.buyer_email),
                "created_at": order.created_at.isoformat(),
            }
            for order, slug in orders
        ],
    }


@router.get("/admin/stores/{slug}")
def admin_store_detail(slug: str, admin: User = Depends(platform_admin), db: Session = Depends(get_db)):
    store = db.scalar(select(Store).where(Store.slug == slug.lower()))  # suspended stores must stay visible here
    if not store:
        raise HTTPException(404, "Store not found")
    owner = db.get(User, store.owner_id)
    counts = {
        name: db.scalar(select(func.count()).select_from(model).where(model.store_id == store.id))
        for name, model in (("products", Product), ("orders", Order), ("customers", Customer))
    }
    counts["open_reports"] = db.scalar(
        select(func.count()).select_from(AbuseReport).where(AbuseReport.store_id == store.id, AbuseReport.status.in_(["open", "reviewing"]))
    )
    return {
        **admin_store_row(store, owner.email if owner else ""),
        "owner": admin_user_row(owner) if owner else None,
        "counts": counts,
        "failed_emails": db.scalar(select(func.count()).select_from(EmailOutbox).where(EmailOutbox.store_id == store.id, EmailOutbox.status == "failed")),
        "team": [
            {"email": member.email, "role": member.role}
            for member in db.scalars(select(StoreMember).where(StoreMember.store_id == store.id).order_by(StoreMember.id))
        ],
    }


@router.post("/admin/stores/{slug}/suspension")
def admin_suspend_store(slug: str, data: SuspensionUpdate, admin: User = Depends(platform_admin), db: Session = Depends(get_db)):
    store = db.scalar(select(Store).where(Store.slug == slug.lower()))
    if not store:
        raise HTTPException(404, "Store not found")
    return apply_suspension(db, admin, store, data, "store", store.slug)


@router.post("/admin/accounts/{user_id}/suspension")
def admin_suspend_account(user_id: int, data: SuspensionUpdate, admin: User = Depends(platform_admin), db: Session = Depends(get_db)):
    target = db.get(User, user_id)
    if not target:
        raise HTTPException(404, "Account not found")
    if target.id == admin.id:
        raise HTTPException(422, "You cannot suspend your own account")
    result = apply_suspension(db, admin, target, data, "account", target.email)
    if data.suspended:  # after the password check, so a rejected request never signs the account out
        db.query(LoginSession).filter(LoginSession.user_id == target.id).delete(synchronize_session=False)
        db.commit()
    return result


@router.get("/admin/reports")
def admin_reports(
    status: str = "open", limit: int = PAGE_LIMIT_DEFAULT, before_id: int | None = None, admin: User = Depends(platform_admin), db: Session = Depends(get_db)
):
    if status not in {"open", "reviewing", "resolved", "dismissed", "all"}:
        raise HTTPException(422, "Unsupported report status")
    stmt = select(AbuseReport, Store.slug).join(Store, AbuseReport.store_id == Store.id)
    if status != "all":
        stmt = stmt.where(AbuseReport.status == status)
    if before_id:
        stmt = stmt.where(AbuseReport.id < before_id)
    rows = db.execute(stmt.order_by(AbuseReport.id.desc()).limit(min(max(limit, 1), PAGE_LIMIT_MAX))).all()
    return [
        {
            "id": report.id,
            "store_slug": slug,
            "product_id": report.product_id,
            "reason": report.reason,
            "details": report.details,
            "reporter_email": mask_email(report.reporter_email),
            "status": report.status,
            "resolution": report.resolution,
            "created_at": report.created_at.isoformat(),
            "resolved_at": report.resolved_at.isoformat() if report.resolved_at else None,
        }
        for report, slug in rows
    ]


@router.patch("/admin/reports/{report_id}")
def admin_resolve_report(report_id: int, data: AbuseReportResolution, admin: User = Depends(platform_admin), db: Session = Depends(get_db)):
    report = db.get(AbuseReport, report_id)
    if not report:
        raise HTTPException(404, "Report not found")
    if data.status in {"resolved", "dismissed"} and not data.resolution:
        raise HTTPException(422, "Record what you did before closing a report")
    report.status = data.status
    report.resolution = data.resolution
    report.resolved_by_user_id = admin.id
    report.resolved_at = utcnow() if data.status in {"resolved", "dismissed"} else None
    admin_audit(db, admin, f"admin.report.{data.status}", "abuse_report", report.id)
    db.commit()
    return {"id": report.id, "status": report.status, "resolution": report.resolution}


@router.get("/admin/diagnostics")
def admin_diagnostics(admin: User = Depends(platform_admin), db: Session = Depends(get_db)):
    """Support view of what is silently broken across tenants: undelivered mail, stuck jobs, unverified domains."""
    stuck_since = utcnow() - timedelta(hours=1)
    failed = db.execute(
        select(EmailOutbox, Store.slug)
        .outerjoin(Store, EmailOutbox.store_id == Store.id)
        .where(EmailOutbox.status == "failed")
        .order_by(EmailOutbox.id.desc())
        .limit(25)
    ).all()
    pending_domains = db.scalars(
        select(Store).where(Store.custom_domain.is_not(None), Store.domain_verification_token.is_not(None)).order_by(Store.id).limit(50)
    ).all()
    status, seen_at = worker_status(db)
    pending, oldest_pending = db.execute(select(func.count(), func.min(EmailOutbox.created_at)).where(EmailOutbox.status == "pending")).one()
    return {
        "worker": status,
        "worker_seen_at": seen_at.isoformat() if seen_at else None,
        "email_pending": pending,
        "email_oldest_pending_minutes": int((utcnow() - as_utc(oldest_pending)).total_seconds() // 60) if oldest_pending else None,
        "email_failed": db.scalar(select(func.count()).select_from(EmailOutbox).where(EmailOutbox.status == "failed")),
        "email_stuck_pending": db.scalar(
            select(func.count()).select_from(EmailOutbox).where(EmailOutbox.status == "pending", EmailOutbox.next_attempt_at < stuck_since)
        ),
        "open_reports": db.scalar(select(func.count()).select_from(AbuseReport).where(AbuseReport.status.in_(["open", "reviewing"]))),
        "suspended_stores": db.scalar(select(func.count()).select_from(Store).where(Store.suspended_at.is_not(None))),
        "suspended_accounts": db.scalar(select(func.count()).select_from(User).where(User.suspended_at.is_not(None))),
        "unverified_domains": [{"slug": store.slug, "custom_domain": store.custom_domain} for store in pending_domains],
        "recent_failures": [
            {
                "id": row.id,
                "store_slug": slug or "",
                "subject": row.subject,
                "attempts": row.attempts,
                "last_error": row.last_error or "",
                "recipient": mask_email(row.recipient),
                "created_at": row.created_at.isoformat(),
            }
            for row, slug in failed
        ],
    }


@router.get("/admin/audit-logs")
def admin_audit_logs(limit: int = PAGE_LIMIT_DEFAULT, before_id: int | None = None, admin: User = Depends(platform_admin), db: Session = Depends(get_db)):
    stmt = select(AuditLog, User.email).outerjoin(User, AuditLog.actor_user_id == User.id).where(AuditLog.store_id.is_(None))
    if before_id:
        stmt = stmt.where(AuditLog.id < before_id)
    rows = db.execute(stmt.order_by(AuditLog.id.desc()).limit(min(max(limit, 1), PAGE_LIMIT_MAX))).all()
    return [
        {
            "id": row.id,
            "actor_email": email or "",
            "action": row.action,
            "resource_type": row.resource_type,
            "resource_id": row.resource_id,
            "created_at": row.created_at.isoformat(),
        }
        for row, email in rows
    ]
