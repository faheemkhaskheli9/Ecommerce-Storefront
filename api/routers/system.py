"""Routes for the system area, moved verbatim from main.py (issue #57)."""

import os
from fastapi import APIRouter, Depends
from sqlalchemy import text
from sqlalchemy.orm import Session
from database import get_db
from email_worker import worker_status
from main import app

router = APIRouter()


@router.get("/health")
def health(db: Session = Depends(get_db)):
    db.execute(text("SELECT 1"))
    # A stopped worker is reported, not failed: restarting a healthy API would not bring the worker back.
    return {"status": "ok", "database": "ready", "version": app.version, "worker": worker_status(db)[0]}


@router.get("/config/calls")
def call_config():
    servers = [{"urls": "stun:stun.l.google.com:19302"}]
    turn_urls = [url.strip() for url in os.getenv("TURN_URLS", "").split(",") if url.strip()]
    if turn_urls:
        turn_server = {"urls": turn_urls}
        username = os.getenv("TURN_USERNAME")
        credential = os.getenv("TURN_CREDENTIAL")
        if username:
            turn_server["username"] = username
        if credential:
            turn_server["credential"] = credential
        servers.append(turn_server)
    return {"ice_servers": servers}
