"""Profile-scoped backend API for Mono-flow.

The API serves the Hermes Desktop page of one profile. The store, the queue and
the delivery heartbeat all belong to the active profile: a profile's flow shows
that profile's cards and delivers answers back to that profile's sessions. The
deterministic delivery heartbeat lives in ``lib/mono_flow_delivery.py``:
answered cards whose creating session is known are delivered back to that
session via the attended ws route (scripts/deliver_ws.py: ``session.resume`` +
``prompt.submit``). The same engine runs as a supervised standalone process, so
a dashboard restart never leaves the flow without a heartbeat.
"""

from __future__ import annotations

import logging
import sys
from pathlib import Path

from fastapi import APIRouter, HTTPException

_LIB = Path(__file__).resolve().parents[1] / "lib"
if str(_LIB) not in sys.path:
    sys.path.insert(0, str(_LIB))

import mono_flow_core as core  # noqa: E402
import mono_flow_delivery as delivery  # noqa: E402
from mono_flow_delivery import (  # noqa: E402
    TICK_SECONDS,
    _deliver_once,
    _prompt,
    ensure_worker,
)

router = APIRouter()
logger = logging.getLogger(__name__)

PLUGIN_ID = "mono-flow"


@router.get("/health")
def health() -> dict[str, object]:
    try:
        store = core.connect()
        store.execute("SELECT 1").fetchone()
        store.close()
        database = "ok"
    except Exception as exc:  # noqa: BLE001
        database = f"error: {exc}"
    return {
        "ok": database == "ok",
        "plugin": PLUGIN_ID,
        "profile": core.active_profile(),
        "profile_scoped": True,
        "database": database,
        "delivery_tick_seconds": TICK_SECONDS,
        "worker_started": delivery.worker_started,
    }


@router.get("/flow")
def get_flow() -> dict[str, object]:
    ensure_worker()
    try:
        return core.flow()
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(500, f"mono-flow store: {exc}") from None


@router.get("/cards")
def get_cards(status: str = "open", limit: int = 200) -> list[dict[str, object]]:
    ensure_worker()
    try:
        return core.list_cards(status, limit)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(500, f"mono-flow store: {exc}") from None


@router.get("/cards/{card_id}")
def get_card(card_id: str) -> dict[str, object]:
    card = core.get_card(card_id)
    if not card:
        raise HTTPException(404, "unknown card")
    return card


@router.post("/cards")
def post_card(payload: dict) -> dict[str, object]:
    ensure_worker()
    try:
        card, created = core.create_card(payload)
    except core.ValidationError as exc:
        raise HTTPException(400, str(exc)) from None
    return {"card": card, "created": created}


@router.post("/cards/{card_id}/answer")
def post_answer(card_id: str, payload: dict) -> dict[str, object]:
    ensure_worker()
    try:
        card = core.answer_card(
            card_id,
            choice=str(payload.get("choice") or ""),
            text=str(payload.get("text") or ""),
            via=str(payload.get("via") or "desktop"),
            allow_recovery=bool(payload.get("allow_recovery")),
            allow_cross_profile=bool(payload.get("allow_cross_profile")),
        )
    except core.ValidationError as exc:
        raise HTTPException(400, str(exc)) from None
    return {"card": card}


@router.post("/cards/{card_id}/park")
def post_park(card_id: str, payload: dict | None = None) -> dict[str, object]:
    ensure_worker()
    try:
        card = core.park_card(card_id, str((payload or {}).get("reason") or ""))
    except core.ValidationError as exc:
        raise HTTPException(400, str(exc)) from None
    return {"card": card}


@router.post("/cards/{card_id}/dismiss")
def post_dismiss(card_id: str, payload: dict | None = None) -> dict[str, object]:
    body = payload or {}
    try:
        card = core.dismiss_card(
            card_id,
            str(body.get("reason") or ""),
            status=str(body.get("status") or "dismissed"),
        )
    except core.ValidationError as exc:
        raise HTTPException(400, str(exc)) from None
    return {"card": card}


@router.post("/cards/{card_id}/close")
def post_close(card_id: str, payload: dict | None = None) -> dict[str, object]:
    """Close an answered card that will never be delivered.

    The answer and the whole card history stay; the card leaves the audit list
    `delivery_undeliverable` instead of sitting there forever.
    """
    body = payload or {}
    try:
        card = core.close_card(card_id, str(body.get("reason") or ""))
    except core.ValidationError as exc:
        raise HTTPException(400, str(exc)) from None
    return {"card": card}


@router.get("/audit")
def get_audit() -> dict[str, object]:
    ensure_worker()
    try:
        return core.audit()
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(500, f"mono-flow store: {exc}") from None


@router.get("/notices")
def get_notices(status: str = "unread", limit: int = 100) -> list[dict[str, object]]:
    """Notices are statements to the user: no session, no answer, no ping."""
    try:
        return core.list_notices(status, limit)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(500, f"mono-flow store: {exc}") from None


@router.post("/notices")
def post_notice(payload: dict) -> dict[str, object]:
    try:
        notice, created = core.create_notice(payload)
    except core.ValidationError as exc:
        raise HTTPException(400, str(exc)) from None
    return {"notice": notice, "created": created}


@router.post("/notices/read-all")
def post_read_all_notices() -> dict[str, object]:
    try:
        return {"marked_read": core.mark_notice_read(all_notices=True)}
    except core.ValidationError as exc:
        raise HTTPException(400, str(exc)) from None


@router.post("/notices/{notice_id}/read")
def post_read_notice(notice_id: str) -> dict[str, object]:
    try:
        marked = core.mark_notice_read(notice_id)
    except core.ValidationError as exc:
        raise HTTPException(400, str(exc)) from None
    return {"marked_read": marked}


@router.post("/notices/{notice_id}/archive")
def post_archive_notice(notice_id: str) -> dict[str, object]:
    try:
        notice = core.archive_notice(notice_id)
    except core.ValidationError as exc:
        raise HTTPException(404, str(exc)) from None
    return {"notice": notice}


ensure_worker()
