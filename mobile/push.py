"""Web Push for the mono-flow mobile mirror.

The mobile page is a PWA. On iOS 16.4+ it can receive standard Web Push when it
is added to the Home Screen and the user grants notification permission there.
This module owns the VAPID keys, the device subscriptions and the notifier that
watches the shared flow for new open cards.

Runtime material lives next to flow.db and is never committed:

    vapid.json                  VAPID private/public key, 0600
    push_subscriptions.json     browser subscriptions, 0600
    push_state.json             last poll and notified card ids, 0600
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import threading
import time
from pathlib import Path
from typing import Any

POLL_SECONDS = max(5, int(os.environ.get("MONO_FLOW_PUSH_POLL", "20")))
VAPID_SUBJECT = os.environ.get(
    "MONO_FLOW_VAPID_SUBJECT", "https://github.com/filipkillander/mono-flow"
)
MAX_SUBSCRIPTIONS = 10
MAX_SEEN = 500
MAX_ATTEMPTS = 5


def _atomic_write(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
    os.chmod(tmp, 0o600)
    tmp.replace(path)


def _load_json(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def ensure_vapid(root: Path) -> dict[str, str] | None:
    """Load the VAPID key, or generate it once. Never prints the private key."""
    path = root / "vapid.json"
    data = _load_json(path, None)
    if isinstance(data, dict) and data.get("private_key") and data.get("public_key"):
        return {"private_key": str(data["private_key"]), "public_key": str(data["public_key"])}

    try:
        import py_vapid
        from cryptography.hazmat.primitives import serialization
    except Exception:
        return None

    vapid = py_vapid.Vapid()
    vapid.generate_keys()
    raw = vapid.public_key.public_bytes(
        serialization.Encoding.X962,
        serialization.PublicFormat.UncompressedPoint,
    )
    public_key = py_vapid.b64urlencode(raw)
    if isinstance(public_key, bytes):
        public_key = public_key.decode("ascii")
    private_key = vapid.private_pem()
    if isinstance(private_key, bytes):
        private_key = private_key.decode("ascii")
    data = {"private_key": private_key, "public_key": public_key}

    # A new key invalidates old subscriptions. Keep the old file as evidence
    # instead of silently trying to sign for a key Apple no longer accepts.
    subscriptions = root / "push_subscriptions.json"
    if subscriptions.exists():
        try:
            subscriptions.replace(subscriptions.with_name("push_subscriptions.json.stale"))
        except OSError:
            pass
    _atomic_write(path, data)
    return data


def available(root: Path) -> bool:
    if not (root / "vapid.json").is_file():
        return False
    try:
        import py_vapid  # noqa: F401
        import pywebpush  # noqa: F401
    except Exception:  # noqa: BLE001
        return False
    return True

def _valid_subscription(sub: Any) -> bool:
    if not isinstance(sub, dict):
        return False
    endpoint = str(sub.get("endpoint") or "")
    keys = sub.get("keys")
    return (
        endpoint.startswith("https://")
        and isinstance(keys, dict)
        and bool(keys.get("p256dh"))
        and bool(keys.get("auth"))
    )


def load_subscriptions(root: Path) -> list[dict[str, Any]]:
    path = root / "push_subscriptions.json"
    data = _load_json(path, {"subscriptions": []})
    raw = data if isinstance(data, list) else data.get("subscriptions", [])
    seen: set[str] = set()
    subscriptions: list[dict[str, Any]] = []
    for sub in raw if isinstance(raw, list) else []:
        if not _valid_subscription(sub):
            continue
        endpoint = str(sub["endpoint"])
        if endpoint in seen:
            continue
        seen.add(endpoint)
        subscriptions.append(
            {
                "endpoint": endpoint,
                "keys": {
                    "p256dh": str(sub["keys"]["p256dh"]),
                    "auth": str(sub["keys"]["auth"]),
                },
                "created_at": float(sub.get("created_at") or 0),
            }
        )
    return subscriptions


def add_subscription(root: Path, subscription: Any) -> int:
    if not _valid_subscription(subscription):
        raise ValueError("invalid subscription")
    endpoint = str(subscription["endpoint"])
    keys = subscription["keys"]
    subscriptions = [sub for sub in load_subscriptions(root) if sub["endpoint"] != endpoint]
    subscriptions.append(
        {
            "endpoint": endpoint,
            "keys": {"p256dh": str(keys["p256dh"]), "auth": str(keys["auth"])},
            "created_at": time.time(),
        }
    )
    subscriptions = subscriptions[-MAX_SUBSCRIPTIONS:]
    _atomic_write(root / "push_subscriptions.json", {"subscriptions": subscriptions})
    return len(subscriptions)


def remove_subscription(root: Path, endpoint: str) -> int:
    endpoint = str(endpoint or "").strip()
    subscriptions = [sub for sub in load_subscriptions(root) if sub["endpoint"] != endpoint]
    _atomic_write(root / "push_subscriptions.json", {"subscriptions": subscriptions})
    return len(subscriptions)


def card_payload(card: dict[str, Any]) -> dict[str, Any]:
    topic = str(card.get("topic") or "").strip()
    body = f"{topic}: a new card is waiting" if topic else "A new card is waiting."
    return {
        "title": "Mono-flow",
        "body": body,
        "url": "/",
        "tag": str(card.get("id") or "mono-flow"),
        "priority": int(card.get("priority") or 0),
    }


def notice_payload(notice: dict[str, Any]) -> dict[str, Any]:
    severity = str(notice.get("severity") or "info")
    return {
        "title": str(notice.get("source") or "Mono-flow"),
        "body": str(notice.get("title") or "New notice."),
        "url": "/",
        "tag": str(notice.get("id") or "mono-flow-notice"),
        "priority": 2 if severity in ("warning", "critical") else 1,
    }


def _open_cards_since(db_path: Path, since: float, limit: int = 5) -> list[dict[str, Any]]:
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=2.0)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            "SELECT id, question, topic, priority, created_at FROM cards "
            "WHERE status='open' AND created_at > ? ORDER BY created_at ASC LIMIT ?",
            (since, limit),
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        conn.close()


def _notices_since(db_path: Path, since: float, limit: int = 5) -> list[dict[str, Any]]:
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=2.0)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            "SELECT id, title, severity, source, created_at FROM notices "
            "WHERE archived_at IS NULL AND created_at > ? ORDER BY created_at ASC LIMIT ?",
            (since, limit),
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        conn.close()


def send_card(
    root: Path,
    card: dict[str, Any],
    subscriptions: list[dict[str, Any]] | None = None,
    payload_override: dict[str, Any] | None = None,
) -> tuple[int, int]:
    """Send one encrypted push to every device. Returns (sent, removed)."""
    vapid = ensure_vapid(root)
    if not vapid:
        return 0, 0
    subscriptions = subscriptions if subscriptions is not None else load_subscriptions(root)
    if not subscriptions:
        return 0, 0
    try:
        from py_vapid import Vapid
        from pywebpush import WebPushException, webpush
    except Exception:
        return 0, 0
    try:
        vapid_key = Vapid.from_pem(vapid["private_key"].encode("ascii"))
    except Exception as exc:  # noqa: BLE001 - a bad key must not crash the notifier
        print(f"push: invalid VAPID key: {type(exc).__name__}", file=sys.stderr, flush=True)
        return 0, 0

    payload = json.dumps(payload_override or card_payload(card), ensure_ascii=False)
    sent = 0
    removed = 0
    for sub in subscriptions:
        try:
            webpush(
                subscription_info={"endpoint": sub["endpoint"], "keys": sub["keys"]},
                data=payload,
                vapid_private_key=vapid_key,
                vapid_claims={"sub": VAPID_SUBJECT},
                ttl=86400,
                timeout=10,
            )
            sent += 1
        except WebPushException as exc:
            status = getattr(getattr(exc, "response", None), "status_code", None)
            print(f"push: delivery failed status={status}", file=sys.stderr, flush=True)
            if status in (404, 410):
                remove_subscription(root, sub["endpoint"])
                removed += 1
        except Exception as exc:  # noqa: BLE001 - one bad device must not stop the rest
            print(
                f"push: delivery error {type(exc).__name__}: {str(exc)[:200]}",
                file=sys.stderr,
                flush=True,
            )
    return sent, removed


def _state_path(root: Path) -> Path:
    return root / "push_state.json"


def load_state(root: Path) -> dict[str, Any]:
    data = _load_json(_state_path(root), {})
    now = time.time()
    last_poll = float(data.get("last_poll") or 0)
    if last_poll <= 0:
        # First run: do not blast the existing backlog into the lock screen.
        last_poll = now - 600
    seen = data.get("seen") if isinstance(data.get("seen"), dict) else {}
    attempts = data.get("attempts") if isinstance(data.get("attempts"), dict) else {}
    seen = dict(sorted(seen.items(), key=lambda item: float(item[1] or 0))[-MAX_SEEN:])
    attempts = dict(list(attempts.items())[-MAX_SEEN:])
    return {
        "last_poll": last_poll,
        "seen": seen,
        "attempts": attempts,
        "notices_poll": float(data.get("notices_poll") or now - 600),
    }


def save_state(root: Path, state: dict[str, Any]) -> None:
    _atomic_write(_state_path(root), state)


def _poll_notices(root: Path, db_path: Path, state: dict[str, Any]) -> None:
    """Push new notices on their own cursor so a card batch cannot skip one."""
    since = float(state.get("notices_poll") or 0)
    if since <= 0:
        since = time.time() - 60
        state["notices_poll"] = since
    notices = _notices_since(db_path, since, limit=5)
    if not notices:
        return
    subscriptions = load_subscriptions(root)
    for notice in notices:
        notice_id = str(notice["id"])
        created_at = float(notice.get("created_at") or 0)
        if notice_id in state["seen"]:
            state["notices_poll"] = max(float(state.get("notices_poll") or 0), created_at)
            continue
        if subscriptions:
            sent, removed = send_card(
                root, notice, subscriptions, payload_override=notice_payload(notice)
            )
            if removed:
                subscriptions = load_subscriptions(root)
            if sent == 0:
                attempts = state["attempts"]
                attempts[notice_id] = int(attempts.get(notice_id, 0)) + 1
                save_state(root, state)
                if attempts[notice_id] < MAX_ATTEMPTS:
                    return
        state["seen"][notice_id] = time.time()
        state["attempts"].pop(notice_id, None)
        state["notices_poll"] = max(float(state.get("notices_poll") or 0), created_at)
        save_state(root, state)


def poll_once(root: Path, db_path: Path, state: dict[str, Any]) -> dict[str, Any]:
    _poll_notices(root, db_path, state)
    cards = _open_cards_since(db_path, float(state.get("last_poll") or 0), limit=5)
    if not cards:
        state["last_poll"] = max(float(state.get("last_poll") or 0), time.time() - 60)
        save_state(root, state)
        return state

    subscriptions = load_subscriptions(root)
    for card in cards:
        card_id = str(card["id"])
        created_at = float(card.get("created_at") or 0)
        if card_id in state["seen"]:
            state["last_poll"] = max(float(state["last_poll"]), created_at)
            continue
        if subscriptions:
            sent, removed = send_card(root, card, subscriptions)
            if removed:
                subscriptions = load_subscriptions(root)
            if sent == 0:
                attempts = state["attempts"]
                attempts[card_id] = int(attempts.get(card_id, 0)) + 1
                if attempts[card_id] < MAX_ATTEMPTS:
                    save_state(root, state)
                    return state
                print(f"push: giving up on {card_id} after {MAX_ATTEMPTS} attempts", file=sys.stderr, flush=True)
        state["seen"][card_id] = time.time()
        state["attempts"].pop(card_id, None)
        state["last_poll"] = max(float(state["last_poll"]), created_at)
        save_state(root, state)
    return state


def run_notifier(db_path: Path, root: Path, stop: threading.Event | None = None) -> None:
    state = load_state(root)
    while not (stop and stop.is_set()):
        try:
            poll_once(root, db_path, state)
        except Exception as exc:  # noqa: BLE001 - the notifier must survive one bad poll
            print(f"push notifier: {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
        if stop is not None:
            stop.wait(POLL_SECONDS)
        else:
            time.sleep(POLL_SECONDS)


def start_notifier(db_path: Path, root: Path) -> threading.Thread | None:
    if os.environ.get("MONO_FLOW_PUSH_DISABLED") == "1":
        return None
    if not ensure_vapid(root):
        print("push notifier: py_vapid is unavailable; push disabled", file=sys.stderr, flush=True)
        return None
    if not available(root):
        print("push notifier: pywebpush/py_vapid is unavailable; push disabled", file=sys.stderr, flush=True)
        return None
    thread = threading.Thread(
        target=run_notifier, args=(db_path, root), name="mono-flow-push", daemon=True
    )
    thread.start()
    return thread
