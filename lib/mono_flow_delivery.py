"""Deterministic delivery engine for mono-flow.

One heartbeat owns the store: answered cards whose creating session is known
are delivered back to that session via the attended ws route
(``scripts/deliver_ws.py``: ``session.resume`` + ``prompt.submit``).

The engine lives here, not in the Desktop plugin, because the heartbeat must
outlive a web request. Two owners start it: the desktop plugin on import
(``ensure_worker``) and the supervised standalone process
(``bin/mono-flow-delivery``). ``delivery.lock`` admits exactly one of them, so a
plugin restart never leaves the flow without a delivery heartbeat and never
runs two of them at once.

A submit is an admission, not a receipt: ``core.confirm_admissions`` moves the
card to ``delivered`` only when the session shows an assistant message written
after the admission.
"""

from __future__ import annotations

import argparse
import fcntl
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import mono_flow_core as core

TICK_SECONDS = max(15, int(os.environ.get("MONO_FLOW_TICK", "60")))
RUN_TIMEOUT = max(120, int(os.environ.get("MONO_FLOW_RUN_TIMEOUT", "1800")))
WORKER_LOCK = threading.Lock()
worker_started = False
_lock_handle = None
_skip_logged = False
_DELIVERY_PYTHON = ""


def _log(message: str) -> None:
    try:
        path = core.log_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists() and path.stat().st_size > 2_000_000:
            path.replace(path.with_suffix(".log.1"))
        with path.open("a", encoding="utf-8") as handle:
            handle.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {message}\n")
    except OSError:
        pass


def acquire_worker_lock() -> bool:
    """One heartbeat per store, even when several processes import this module."""
    global _lock_handle
    if _lock_handle is not None:
        return True
    lock_path = core.db_path().parent / "delivery.lock"
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        handle = lock_path.open("a+", encoding="utf-8")
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        handle.seek(0)
        handle.truncate()
        handle.write(f"{os.getpid()}\n")
        handle.flush()
        _lock_handle = handle
        return True
    except (BlockingIOError, OSError):
        return False


def _child_env(profile: str) -> dict[str, str]:
    """The delivery child's environment: the target profile's own, nothing inherited."""
    return core.child_env(profile)


def _prompt(cards: list[dict]) -> str:
    lines = [
        "[mono-flow] The user has answered in the flow. This is a real answer, not a reminder.",
        "Continue the work the question covered and carry out the next step. Do not just reply that you received the answer.",
        "",
    ]
    if len(cards) > 1:
        lines.append(f"{len(cards)} cards in the same session are answered:")
        lines.append("")
    for index, card in enumerate(cards, 1):
        prefix = f"{index}. " if len(cards) > 1 else ""
        lines.append(f"{prefix}Card {card['id']} · {card.get('topic') or 'general'}")
        lines.append(f"Question: {card.get('question')}")
        if card.get("context"):
            lines.append(f"Background: {card['context'][:1200]}")
        if card.get("answer_choice"):
            lines.append(f"Selected option: {card['answer_choice']}")
        if card.get("answer") and card.get("answer") != card.get("answer_choice"):
            lines.append(f"Free-text answer: {card['answer']}")
        elif not card.get("answer_choice"):
            lines.append(f"Answer: {card.get('answer')}")
        lines.append(
            "Status: the card is answered and closed in mono-flow. Do not create a new card for the same question."
        )
        lines.append("")
    lines.append("Finish or continue the task and report the result in your normal session.")
    return "\n".join(lines)


def _delivery_python() -> str:
    """Hermes' venv interpreter (the system Python lacks hermes-agent's dependencies)."""
    global _DELIVERY_PYTHON
    if _DELIVERY_PYTHON and Path(_DELIVERY_PYTHON).is_file():
        return _DELIVERY_PYTHON
    _DELIVERY_PYTHON = ""
    override = os.environ.get("MONO_FLOW_DELIVERY_PYTHON")
    if override and Path(override).is_file():
        _DELIVERY_PYTHON = override
        return override
    venvs = sorted(Path.home().glob(".hermes/installs/*/environments/*/venv/bin/python"),
                   key=lambda path: path.stat().st_mtime, reverse=True)
    for candidate in venvs:
        probe = subprocess.run(  # noqa: S603
            [str(candidate), "-c", "import ruamel"], capture_output=True, check=False)
        if probe.returncode == 0:
            _DELIVERY_PYTHON = str(candidate)
            return _DELIVERY_PYTHON
    fallback = shutil.which("python3") or "/usr/bin/python3"
    _DELIVERY_PYTHON = fallback
    return fallback


def _ws_deliver(
    profile: str,
    session_id: str,
    prompt_text: str,
    allow_recovery: bool = False,
) -> tuple[int, str]:
    """Attended ws delivery (deliver_ws.py): upstream refuses `hermes --resume -z` for
    sessions whose policy platform is not `cli` (Desktop/TUI: _may_run_unattended);
    an ordinary prompt.submit always goes through. Exit 0 = admission received."""
    script = Path(__file__).resolve().parents[1] / "scripts" / "deliver_ws.py"
    with tempfile.NamedTemporaryFile("w", suffix=".txt", encoding="utf-8", delete=False) as handle:
        handle.write(prompt_text)
        prompt_file = handle.name
    command = [_delivery_python(), str(script), profile, session_id, prompt_file]
    if allow_recovery:
        command.append("--allow-recovery")
    try:
        result = subprocess.run(  # noqa: S603 — fixed arguments, no shell
            command, text=True, capture_output=True, timeout=300,
            env=_child_env(profile), cwd=str(Path.home()), check=False)
        tail = (result.stdout or "")[-800:] + (result.stderr or "")[-1500:]
        return result.returncode, tail.strip() or "no output"
    finally:
        try:
            os.unlink(prompt_file)
        except OSError:
            pass


def _deliver_once() -> int:
    cards = core.claim_deliveries(limit=20)
    if not cards:
        return 0
    profile = cards[0]["profile"]
    session_id = cards[0]["session_id"]
    ids = [card["id"] for card in cards]
    # The worker only delivers inside its own profile. A card bound for another
    # profile was answered with explicit consent; without it, nothing is sent.
    if profile != core.active_profile() and not all(card.get("consent_cross_profile") for card in cards):
        reason = "cross-profile delivery needs explicit consent; nothing was delivered"
        core.mark_undeliverable(ids, reason)
        _log(f"rejected profile={profile} session={session_id} cards={ids}: {reason}")
        return len(ids)
    # A recovery run is a new, billable Hermes turn: only an answer that carried
    # explicit consent may start one.
    allow_recovery = all(bool(card.get("consent_recovery")) for card in cards)
    # A scheduled job chat only runs its own job. Sending a flow answer
    # there only gives a rejection, which used to look like a delivery. The same
    # question decides chat sessions: an answer may only land in the human's own
    # conversation. Another person's chat is redirected to an attended session,
    # because replying there showed them unexplained technical chatter.
    decision, reason = core.delivery_target_for_session(profile, session_id)
    target_session = session_id
    redirect_note = ""
    if decision == "block":
        core.mark_rejected(ids, reason)
        _log(f"rejected profile={profile} session={session_id} cards={ids}: {reason}")
        return len(ids)
    if decision == "redirect":
        target_session = core.recent_work_session(profile, exclude=session_id)
        if not target_session:
            core.mark_undeliverable(
                ids, f"{reason}; no attended session is available to redirect it to"
            )
            _log(f"undeliverable profile={profile} session={session_id} cards={ids}: {reason}")
            return len(ids)
        core.set_delivery_target(ids, target_session, reason)
        redirect_note = (
            "[mono-flow] This answer was kept out of another person's chat: "
            f"{reason}. Work it here instead and do not write anything into that chat."
        )
        _log(f"redirected profile={profile} session={session_id} -> {target_session} cards={ids}")
    # No busy lock: the answer is sent with `queued=True` and placed behind a
    # running turn instead of waiting it out.
    try:
        prompt = _prompt(cards)
        if redirect_note:
            prompt = f"{redirect_note}\n\n{prompt}"
        rc, tail = _ws_deliver(profile, target_session, prompt, allow_recovery=allow_recovery)
    except Exception as exc:  # noqa: BLE001 - the heartbeat must survive one bad spawn
        core.mark_delivery(ids, False, f"{type(exc).__name__}: {exc}")
        _log(f"failed profile={profile} session={session_id} cards={ids}: {exc}")
        return len(ids)
    if rc == 0:
        # Ack, not a receipt: `confirm_admissions` moves the card to delivered
        # only when the session shows an assistant reply after the admission.
        core.mark_admission(ids, f"ws-delivery exit=0 {tail}".strip())
        _log(f"admitted profile={profile} session={session_id} cards={ids}")
        return len(ids)
    if rc == 3:
        # The prompt may already have reached the session. A retry can give a
        # double answer, so the card stays in an honest unknown state.
        core.mark_delivery_unknown(ids, f"outcome unknown, no retry: {tail}".strip())
        _log(f"delivery_unknown profile={profile} session={session_id} cards={ids}")
        return len(ids)
    if rc == 4 or "recovery_not_consented" in tail.lower():
        reason = (
            "the target session has ended and starting a new recovery run needs "
            "explicit consent"
        )
        core.mark_undeliverable(ids, f"recovery_not_consented — {reason}")
        _log(f"undeliverable profile={profile} session={session_id} cards={ids}: {reason}")
        return len(ids)
    # The target session is ended/read-only: a terminal, honest state.
    if "session_read_only" in tail.lower():
        core.mark_undeliverable(
            ids,
            f"session_read_only — the target session has ended and cannot receive the answer (ws-delivery exit={rc} {tail})".strip(),
        )
        _log(f"undeliverable profile={profile} session={session_id} cards={ids}: session read-only (terminal)")
        return len(ids)
    core.mark_delivery(ids, False, f"ws-delivery exit={rc} {tail}".strip())
    _log(f"delivered=False profile={profile} session={session_id} cards={ids} ws=exit:{rc}")
    return len(ids)


def tick() -> None:
    """One full delivery tick: heartbeat, recovery, confirmation, send."""
    core.heartbeat()
    reaped = core.reap_stale_deliveries()
    if reaped:
        _log(f"reaped stale deliveries cards={reaped}")
    confirmed = core.confirm_admissions(watch_since=core.admission_watch_since())
    if confirmed:
        _log(f"confirmed deliveries cards={confirmed}")
    while _deliver_once():
        pass


def run_forever() -> None:
    _log(f"delivery heartbeat started pid={os.getpid()} tick={TICK_SECONDS}s")
    while True:
        try:
            tick()
        except Exception as exc:  # noqa: BLE001
            _log(f"heartbeat error: {type(exc).__name__}: {exc}")
        time.sleep(TICK_SECONDS)


def ensure_worker() -> None:
    """Start the heartbeat in the process that already owns the plugin module."""
    global worker_started, _skip_logged
    if os.environ.get("MONO_FLOW_DISABLE_DELIVERY") == "1":
        return
    if worker_started:
        return
    with WORKER_LOCK:
        if worker_started or getattr(sys, "_mono_flow_worker_started", False):
            return
        if not acquire_worker_lock():
            if not _skip_logged:
                _log(f"heartbeat skipped: another process owns the lock pid={os.getpid()}")
                _skip_logged = True
            return
        thread = threading.Thread(target=run_forever, name="mono-flow-delivery", daemon=True)
        thread.start()
        worker_started = True
        setattr(sys, "_mono_flow_worker_started", True)


def main(argv: list[str] | None = None) -> int:
    """Standalone heartbeat: take the lock, otherwise wait for the owner to disappear.

    ``--once`` runs one tick and exits, for a controlled diagnostic. An
    unknown argument is refused: a misunderstood ``--help`` must never become a silent
    second heartbeat process.
    """
    parser = argparse.ArgumentParser(
        prog="mono-flow-delivery",
        description="Deliver answered mono-flow cards to their sessions; one heartbeat per store.",
    )
    parser.add_argument("--once", action="store_true", help="run one tick and exit")
    args = parser.parse_args(list(sys.argv[1:] if argv is None else argv))
    if args.once:
        tick()
        return 0
    announced = False
    while not acquire_worker_lock():
        if not announced:
            _log(f"delivery heartbeat waiting: another process owns the lock pid={os.getpid()}")
            announced = True
        time.sleep(30)
    run_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
