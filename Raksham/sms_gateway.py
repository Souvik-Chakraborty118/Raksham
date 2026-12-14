import asyncio
import json
import os
import re
import sqlite3
import time
import uuid
from typing import List, Optional

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

try:
    import psycopg2
except ImportError:
    psycopg2 = None

router = APIRouter()

SMS_GATEWAY_SECRET = os.getenv("SMS_GATEWAY_SECRET", "raksham-gateway-secret-change-me")
DATABASE_URL = os.getenv("DATABASE_URL", "").strip()
SQLITE_PATH = os.path.join(os.path.dirname(__file__), "raksham.db")

# Active gateway phone WebSockets (supports 1 or multiple phones in round-robin)
active_gateways: List[WebSocket] = []
_rr_index = 0
_event_loop: Optional[asyncio.AbstractEventLoop] = None


# --- DATABASE QUEUE (Auto-uses Neon PostgreSQL if DATABASE_URL is set, else SQLite) ---
def _is_postgres() -> bool:
    return bool(DATABASE_URL and psycopg2 is not None and DATABASE_URL.startswith(("postgres://", "postgresql://")))


def _get_conn():
    if _is_postgres():
        return psycopg2.connect(DATABASE_URL)
    return sqlite3.connect(SQLITE_PATH)


def init_sms_queue_table():
    conn = _get_conn()
    try:
        cur = conn.cursor()
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS sms_queue (
                job_id TEXT PRIMARY KEY,
                recipients_json TEXT NOT NULL,
                message TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'PENDING',
                created_at REAL NOT NULL
            )
            """
        )
        conn.commit()
    finally:
        conn.close()


def _db_insert_job(job_id: str, recipients: List[str], message: str):
    conn = _get_conn()
    try:
        cur = conn.cursor()
        placeholder = "%s" if _is_postgres() else "?"
        cur.execute(
            f"INSERT INTO sms_queue (job_id, recipients_json, message, status, created_at) "
            f"VALUES ({placeholder}, {placeholder}, {placeholder}, {placeholder}, {placeholder})",
            (job_id, json.dumps(recipients), message, "PENDING", time.time()),
        )
        conn.commit()
    finally:
        conn.close()


def _db_update_status(job_id: str, status: str):
    conn = _get_conn()
    try:
        cur = conn.cursor()
        placeholder = "%s" if _is_postgres() else "?"
        cur.execute(
            f"UPDATE sms_queue SET status = {placeholder} WHERE job_id = {placeholder}",
            (status, job_id),
        )
        conn.commit()
    finally:
        conn.close()


def _db_fetch_pending() -> List[dict]:
    conn = _get_conn()
    try:
        cur = conn.cursor()
        cur.execute(
            "SELECT job_id, recipients_json, message FROM sms_queue "
            "WHERE status = 'PENDING' ORDER BY created_at ASC LIMIT 50"
        )
        rows = cur.fetchall()
        return [
            {"job_id": r[0], "recipients": json.loads(r[1]), "message": r[2]}
            for r in rows
        ]
    finally:
        conn.close()


# --- ASCII SANITIZER (Prevents Emoji UCS-2 Penalty: 160 chars/SMS instead of 70) ---
def sanitize_sms_ascii(text: str) -> str:
    if not text:
        return ""
    replacements = {
        "🚨": "[SOS]",
        "📍": "Loc:",
        "🏥": "Hospital:",
        "🚓": "Police:",
        "🚑": "Ambulance:",
        "📞": "Call:",
        "⚠️": "[ALERT]",
        "✅": "[OK]",
        "–": "-",
        "—": "-",
        "’": "'",
        "“": '"',
        "”": '"',
    }
    for k, v in replacements.items():
        text = text.replace(k, v)
    # Strip any remaining non-ASCII characters cleanly
    cleaned = text.encode("ascii", "ignore").decode("ascii")
    return re.sub(r"[ \t]{2,}", " ", cleaned).strip()


def _pick_gateway() -> Optional[WebSocket]:
    global _rr_index
    if not active_gateways:
        return None
    ws = active_gateways[_rr_index % len(active_gateways)]
    _rr_index += 1
    return ws


async def send_own_sms(recipients: List[str], message: str) -> dict:
    """Async drop-in replacement for send_textbee_sms()."""
    clean_recipients = [str(r).strip() for r in recipients if str(r).strip()]
    if not clean_recipients:
        return {"status": "skipped", "reason": "no_recipients"}

    ascii_msg = sanitize_sms_ascii(message)
    job_id = str(uuid.uuid4())
    _db_insert_job(job_id, clean_recipients, ascii_msg)

    payload = {
        "type": "SEND_SMS",
        "payload": {
            "job_id": job_id,
            "recipients": clean_recipients,
            "message": ascii_msg,
        },
    }

    ws = _pick_gateway()
    if ws is None:
        print(f"[SMS Gateway] No phone online. Queued job {job_id}")
        return {"status": "queued", "job_id": job_id}

    try:
        await ws.send_text(json.dumps(payload))
        return {"status": "dispatched", "job_id": job_id}
    except Exception as exc:
        print(f"[SMS Gateway] Push failed, kept in DB queue: {exc}")
        return {"status": "queued", "job_id": job_id}


def send_own_sms_sync(recipients: List[str], message: str) -> dict:
    """Sync wrapper for regular `def` routes or BackgroundTasks threads."""
    global _event_loop
    if _event_loop and _event_loop.is_running():
        future = asyncio.run_coroutine_threadsafe(send_own_sms(recipients, message), _event_loop)
        try:
            return future.result(timeout=5)
        except Exception as exc:
            print(f"[SMS Gateway] Sync dispatch timeout/error: {exc}")
            return {"status": "queued"}
    # Fallback if no phone has connected yet: still persists job to DB queue
    clean_recipients = [str(r).strip() for r in recipients if str(r).strip()]
    if not clean_recipients:
        return {"status": "skipped", "reason": "no_recipients"}
    job_id = str(uuid.uuid4())
    _db_insert_job(job_id, clean_recipients, sanitize_sms_ascii(message))
    return {"status": "queued", "job_id": job_id}


@router.get("/gateway/status")
async def gateway_status():
    pending = _db_fetch_pending()
    return {
        "connected_phones": len(active_gateways),
        "pending_jobs": len(pending),
        "storage": "postgresql" if _is_postgres() else "sqlite",
    }


@router.post("/gateway/test_sms")
async def gateway_test_sms(payload: dict):
    if payload.get("token") != SMS_GATEWAY_SECRET:
        return {"error": "Unauthorized"}
    phone = payload.get("phone", "").strip()
    msg = payload.get("message", "Raksham Self-Hosted SMS Gateway test OK.")
    if not phone:
        return {"error": "Missing phone"}
    return await send_own_sms([phone], msg)


@router.websocket("/ws/sms-gateway")
async def sms_gateway_socket(websocket: WebSocket):
    global _event_loop
    token = websocket.query_params.get("token", "")
    if token != SMS_GATEWAY_SECRET:
        await websocket.close(code=4001)
        return

    _event_loop = asyncio.get_running_loop()
    await websocket.accept()
    active_gateways.append(websocket)
    print(f"[SMS Gateway] Phone connected. Active gateways: {len(active_gateways)}")

    try:
        # Immediately drain any SMS queued while phone was offline
        for job in _db_fetch_pending():
            await websocket.send_text(json.dumps({"type": "SEND_SMS", "payload": job}))

        while True:
            raw = await websocket.receive_text()
            data = json.loads(raw)
            msg_type = data.get("type")

            if msg_type == "PING":
                await websocket.send_text(json.dumps({"type": "PONG"}))
            elif msg_type == "ACK":
                job_id = data.get("job_id")
                status = data.get("status", "SENT")
                if job_id:
                    _db_update_status(job_id, status)
                    print(f"[SMS Gateway] Job {job_id} -> {status}")
    except WebSocketDisconnect:
        pass
    except Exception as exc:
        print(f"[SMS Gateway] Socket closed with error: {exc}")
    finally:
        if websocket in active_gateways:
            active_gateways.remove(websocket)
        print(f"[SMS Gateway] Phone disconnected. Active gateways: {len(active_gateways)}")
