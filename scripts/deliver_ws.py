#!/usr/bin/env python3
"""Deliver mono-flow answers to the runtime that owns the chat.

A profile can have two running Hermes runtimes at the same time: the dashboard
HDA talks to (the loopback port in `ai.hermes.dashboard-<profile>`) and the
external gateway with the profile's control socket. An answer left with the
wrong runtime takes the turn lock in a session the Desktop view shows, and then
the chat gets `SESSION_NOT_OWNED` on every new message: it looks paused while
the turn runs.

The path therefore picks the same runtime the chat lives in:

1. A Desktop session (`source` = `desktop`, `tui`) is delivered to the profile's
   dashboard, with `?token=` from its own loopback page. The turn shows in the
   chat there, and the next message queues behind it instead of being refused.
2. If the dashboard refuses because another runtime already owns the turn, the
   answer is delivered there instead.
3. If no dashboard exists, or it does not answer at all, the gateway is used as before.

Upstream refuses `hermes --resume <sid> -z` (unattended) for sessions whose
policy platform is not `cli` (Desktop/TUI: `_may_run_unattended`); both paths
use an ordinary (attended) `prompt.submit` instead.

If the target session is ended/read-only, a new recovery session is started
instead with the same card and answer — but only when the answer carried
explicit consent, because a recovery run is a new, billable Hermes turn. Then
the answer is not lost: an agent gets it, does the work and reports. Exit 0 =
the answer was handled; exit 4 = recovery needed but not consented.

Usage: deliver_ws.py [--allow-recovery] <profile> <session_id> <prompt-file>
"""
from __future__ import annotations

import asyncio
import re
import os
import shutil
import sqlite3
import subprocess
import sys
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from urllib.parse import quote

_LIB = Path(__file__).resolve().parents[1] / "lib"
if str(_LIB) not in sys.path:
    sys.path.insert(0, str(_LIB))

import mono_flow_core as core  # noqa: E402

REPO_ROOT = Path(os.environ.get("HERMES_AGENT_HOME") or (Path.home() / ".hermes" / "hermes-agent"))
#: Optional chat target for mono-flow notices, passed to `hermes send --to`
#: (for example `discord:<channel-id>`). Empty means no notice is sent.
NOTIFY_CHANNEL = os.environ.get("MONO_FLOW_NOTIFY_CHANNEL", "").strip()
RECOVERY_TIMEOUT = max(60, int(os.environ.get("MONO_FLOW_RECOVERY_TIMEOUT", "240")))
DEFAULT_DASHBOARD_PORT = 9119
TERMINAL_MARKERS = (
    "read_only",
    "session_read_only",
    "invalid_params",
    "session_not_found",
    "session not found",
    "not_found",
    "request_failed",
)
#: Sessions a Desktop runtime renders. Everything else (cron, kanban, workers)
#: stays on the gateway that owns it.
UI_SOURCES = ("desktop", "tui")
#: Refusals that mean "another runtime owns this session's turn". The answer is
#: then delivered to that owner instead, where it queues behind the turn.
OWNED_ELSEWHERE = ("SESSION_NOT_OWNED", "SESSION_COORDINATION_UNAVAILABLE")
TOKEN_RE = re.compile(r'__HERMES_SESSION_TOKEN__\s*=\s*"([^"]+)"')
MAX_FRAME = 8 * 1024 * 1024


def _hermes_bin() -> str:
    return shutil.which("hermes") or str(Path.home() / ".local" / "bin" / "hermes")


def profile_home(profile: str) -> Path:
    """The profile's own Hermes home, from the core resolver.

    The default profile lives in the Hermes root, not under ``profiles/``; one
    resolver keeps the store, the child environment and this helper pointing
    at the same directory.
    """
    return core.profile_home(profile)


def card_ids_from_prompt(prompt: str) -> list[str]:
    return sorted(set(re.findall(r"Card\s+(c[0-9a-f]{6,})", prompt)))


def build_recovery_prompt(prompt: str, profile: str, session_id: str) -> str:
    ids = ", ".join(card_ids_from_prompt(prompt)) or "unknown"
    return (
        prompt.rstrip()
        + "\n\n"
        + "[RECOVERY] The original session "
        + session_id
        + " has ended and cannot receive the answer. The above is the user's real answer and must not be lost.\n"
        + "Do the work now, within the same mandate and permissions that applied. Read the original session read-only if you need context; change nothing in it.\n"
        + "Do not create a new mono-flow card for the same question. If you need the user, ask in the session's own channel or post a new mono-flow card.\n"
        + "Finish with exactly one line: RECOVERY_OK "
        + ids
        + " or RECOVERY_BLOCKED <reason>.\n"
    )


# --- Which runtime owns the chat? ------------------------------------------


def session_source(profile: str, session_id: str) -> str:
    """The session's source (desktop, cron, kanban), read read-only from the profile's state.db."""
    db = profile_home(profile) / "state.db"
    try:
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=2)
    except sqlite3.Error:
        return ""
    try:
        row = conn.execute("SELECT source FROM sessions WHERE id=?", (session_id,)).fetchone()
    except sqlite3.Error:
        return ""
    finally:
        conn.close()
    return str(row[0]) if row else ""


def port_from_command(command: str) -> int | None:
    """The port a `hermes dashboard` runtime names, otherwise None.

    `ps` shows both a real CLI call (`--port 9119`) and a Python wrapper
    (`'--port', '9119'`), so the separator between flag and value may vary.
    """
    if "dashboard" not in command:
        return None
    match = re.search(r"--port[^0-9]{0,4}(\d{2,5})\b", command)
    if not match:
        return None
    port = int(match.group(1))
    return port if 0 < port < 65536 else None


def _serves_profile(command: str, profile: str) -> bool:
    tail = r"(?![A-Za-z0-9_-])"
    if re.search(r"--profile[^A-Za-z0-9_-]{0,4}" + re.escape(profile) + tail, command):
        return True
    return bool(re.search(r"profiles/" + re.escape(profile) + tail, command))


def dashboard_port_for_profile(profile: str) -> int | None:
    """The loopback port for the profile's dashboard runtime, otherwise None.

    Only a real dashboard starts with `--host`/`--port`; a side process whose
    path happens to contain `dashboard` (e.g. a reverse proxy) is skipped.
    """
    try:
        done = subprocess.run(  # noqa: S603 - fixed arguments, no shell
            ["ps", "-Ao", "pid=,command="],
            capture_output=True, text=True, timeout=10, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    for line in (done.stdout or "").splitlines():
        _pid_text, _, command = line.strip().partition(" ")
        if "dashboard" not in command or not _serves_profile(command, profile):
            continue
        if "--host" not in command and "--port" not in command:
            continue
        return port_from_command(command) or DEFAULT_DASHBOARD_PORT
    return None


def ui_runtime(profile: str, session_id: str) -> tuple[int, int] | None:
    """``(pid, port)`` for the Desktop runtime showing the session, otherwise None."""
    if session_source(profile, session_id) not in UI_SOURCES:
        return None
    port = dashboard_port_for_profile(profile)
    return (0, port) if port is not None else None


# --- The dashboard's loopback transport ------------------------------------


def dashboard_token(port: int, *, timeout: float = 5) -> str | None:
    """The dashboard's own session token, read from the page it serves on loopback.

    The value is kept only in memory here; it is never printed, logged or stored.
    """
    request = urllib.request.Request(f"http://127.0.0.1:{port}/", headers={"Accept": "text/html"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as answer:  # noqa: S310 - loopback only
            html = answer.read(200_000).decode("utf-8", "replace")
    except (OSError, urllib.error.URLError, ValueError):
        return None
    match = TOKEN_RE.search(html)
    return match.group(1) if match else None


def _reason_of(exc: Exception) -> str:
    data = getattr(exc, "data", None) or {}
    if isinstance(data, dict) and data.get("reason"):
        return str(data["reason"])
    return str(exc)


async def _submit_prompt(client, session_id: str, prompt: str) -> dict:
    """``prompt.submit`` that tolerates both the current and older Hermes schema.

    ``queued=True`` forces Hermes to place the answer behind a running turn
    instead of redirecting or interrupting it (``_handle_busy_submit`` reads
    the flag before ``display.busy_input_mode``). An answer from the flow must never
    hijack work already running, and it is the same queue ``/queue`` uses.

    The current backend does not know ``input_id`` and rejects it as an extra
    field; an older gateway requires it. A refused call has not started any
    turn, so a try in the next form is safe. The last form drops ``queued``
    for a gateway that does not know the flag at all.
    """
    from hermes_cli.gateway_client import GatewayRPCError

    attempts: list[dict] = [
        {"session_id": session_id, "text": prompt, "queued": True},
        {"session_id": session_id, "input_id": uuid.uuid4().hex, "text": prompt, "queued": True},
        {"session_id": session_id, "input_id": uuid.uuid4().hex, "text": prompt},
    ]
    for index, payload in enumerate(attempts):
        try:
            return await client.rpc("prompt.submit", **payload)
        except GatewayRPCError as exc:
            # An older gateway replies `invalid_params` without a numeric code.
            if getattr(exc, "code", None) != 4000 and str(exc) != "invalid_params":
                raise
            if index == len(attempts) - 1:
                raise
    raise RuntimeError("prompt.submit: no call forms left")


def _dashboard_delivery(port: int, token: str, session_id: str, prompt: str) -> tuple[int, str, str]:
    """Send the answer to the dashboard runtime. ``(rc, detail, reason)``.

    ``delivery_unknown`` separates a connection error *before* the prompt was sent
    from one that happens *after*: in the latter case the session may already have
    received the prompt, and another try (gateway or recovery) could
    give a double answer.
    """
    from websockets.asyncio.client import connect
    from hermes_cli.gateway_client import GatewayClient, GatewayClientError, GatewayRPCError

    url = f"ws://127.0.0.1:{port}/api/ws?token={quote(token, safe='')}"
    phase = {"submitted": False}

    async def run() -> str:
        async with connect(url, open_timeout=10, max_size=MAX_FRAME, proxy=None) as ws:
            async with GatewayClient(ws) as client:
                resumed = await client.rpc("session.resume", session_id=session_id)
                # The dashboard runtime names its live session in the resume answer; the
                # stored id opens the chat, but the submit must address the live id.
                live_id = str((resumed or {}).get("session_id") or session_id)
                phase["submitted"] = True
                receipt = await _submit_prompt(client, live_id, prompt)
                return str((receipt or {}).get("status", "?"))

    try:
        status = asyncio.run(asyncio.wait_for(run(), timeout=60))
    except GatewayRPCError as exc:
        return 1, f"refused: {exc} data={getattr(exc, 'data', {})}", _reason_of(exc)
    except (GatewayClientError, OSError, TimeoutError, asyncio.TimeoutError) as exc:
        reason = "delivery_unknown" if phase["submitted"] else "dashboard_unreachable"
        return 1, f"refused: dashboard transport {type(exc).__name__}: {exc}", reason
    except Exception as exc:  # noqa: BLE001 - a broken dashboard must not look like a successful delivery
        reason = "delivery_unknown" if phase["submitted"] else "dashboard_unreachable"
        return 1, f"refused: dashboard {type(exc).__name__}: {exc}", reason
    return 0, f"admitted status={status} session={session_id} via=dashboard port={port}", ""


def _gateway_delivery(profile: str, session_id: str, prompt: str) -> tuple[int, str, str]:
    """Send the answer to the profile's gateway owner. ``(rc, detail, reason)``."""
    home = str(REPO_ROOT)
    if home not in sys.path:
        sys.path.insert(0, home)
    from hermes_cli.gateway_client import GatewayClientError, GatewayRPCError, connect_gateway

    async def run() -> str:
        async with connect_gateway() as client:
            await client.rpc("session.resume", session_id=session_id)
            receipt = await _submit_prompt(client, session_id, prompt)
            return str((receipt or {}).get("status", "?"))

    try:
        status = asyncio.run(asyncio.wait_for(run(), timeout=60))
    except GatewayRPCError as exc:
        return 1, f"refused: {exc} data={getattr(exc, 'data', {})}", _reason_of(exc)
    except GatewayClientError as exc:
        return 1, f"refused: {exc} data={getattr(exc, 'data', {})}", _reason_of(exc)
    except (OSError, TimeoutError, asyncio.TimeoutError) as exc:
        return 1, f"refused: gateway transport {type(exc).__name__}: {exc}", "gateway_unreachable"
    return 0, f"admitted status={status} session={session_id} via=gateway", ""


# --- Delivery and recovery -------------------------------------------------


def _notify_channel() -> str:
    """The notice target: the env var wins, then the module default."""
    return (os.environ.get("MONO_FLOW_NOTIFY_CHANNEL") or NOTIFY_CHANNEL).strip()


def _notify(text: str, profile: str = "") -> None:
    channel = _notify_channel()
    if not channel:
        return
    try:
        subprocess.run(
            [_hermes_bin(), "send", "--to", channel, text],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
            env=core.child_env(profile or core.active_profile()),
        )
    except Exception:
        pass


#: Exit code when the target session has ended and no explicit consent to start
#: a new, billable recovery run was given.
RECOVERY_NOT_CONSENTED = 4


def _recover(profile: str, session_id: str, prompt: str) -> tuple[int, str]:
    """Run a fresh one-shot session with the card and the answer.

    Returns (0, output) only when the agent finished and printed RECOVERY_OK.
    A missing marker is a failure, not a silent success. The child gets a
    minimal, profile-scoped environment: the target profile's ``HERMES_HOME``
    and nothing inherited from the launcher, so no credential of another
    profile follows along.
    """
    recovery_prompt = build_recovery_prompt(prompt, profile, session_id)
    env = core.child_env(profile)
    workspace = profile_home(profile) / "workspace"
    try:
        proc = subprocess.run(
            [_hermes_bin(), "-p", profile, "-z", recovery_prompt],
            capture_output=True,
            text=True,
            timeout=RECOVERY_TIMEOUT,
            check=False,
            env=env,
            cwd=str(workspace) if workspace.is_dir() else None,
        )
    except subprocess.TimeoutExpired:
        return 1, f"recovery timeout after {RECOVERY_TIMEOUT}s"
    except OSError as exc:
        return 1, f"recovery spawn failed: {exc}"
    output = (proc.stdout or "").strip()
    errors = (proc.stderr or "").strip()
    if proc.returncode == 0 and "RECOVERY_OK" in output:
        return 0, output[-2000:]
    detail = (output + ("\n" + errors if errors else "")).strip()
    return 1, f"exit={proc.returncode} marker={'yes' if 'RECOVERY_OK' in output else 'no'} {detail[-1500:]}"


def _needs_recovery(detail: str) -> bool:
    lowered = detail.lower()
    return any(marker in lowered for marker in TERMINAL_MARKERS)


def _recover_or_fail(
    profile: str, session_id: str, prompt: str, detail: str, allow_recovery: bool = False
) -> int:
    ids = ", ".join(card_ids_from_prompt(prompt)) or "unknown"
    if not allow_recovery:
        # A recovery run is a new Hermes turn and costs tokens. It starts only
        # when the answer itself carried explicit consent.
        print(
            "recovery_not_consented: the target session has ended; starting a new "
            "recovery run needs explicit consent on the answer",
            file=sys.stderr,
        )
        return RECOVERY_NOT_CONSENTED
    rc, output = _recover(profile, session_id, prompt)
    if rc == 0:
        print(f"recovered session={session_id} detail={output[-300:]}")
        _notify(
            "mono-flow: answer handled\n"
            f"- Card {ids} was delivered via a new recovery session.\n"
            f"- Original session {session_id} was read-only.",
            profile,
        )
        return 0
    print(f"recovery_failed: {output}", file=sys.stderr)
    _notify(
        "mono-flow: recovery failed\n"
        f"- 🔴 Card {ids} could not be delivered; original session {session_id} is read-only.\n"
        f"- {output[-500:]}\n\n"
        "**Suggested fix**\n"
        "Open mono-flow and rerun the card manually.",
        profile,
    )
    return 1


def deliver(profile: str, session_id: str, prompt: str, allow_recovery: bool = False) -> int:
    """Deliver to the right runtime. Returns the process exit code."""
    runtime = ui_runtime(profile, session_id)
    if runtime is not None:
        _pid, port = runtime
        token = dashboard_token(port)
        if token is None:
            # No token: the dashboard does not answer on loopback. Then no
            # chat shows either, so the gateway is a safe way back.
            print(f"note: dashboard on port {port} served no token; using the gateway", file=sys.stderr)
        else:
            rc, detail, reason = _dashboard_delivery(port, token, session_id, prompt)
            if rc == 0:
                print(detail)
                return 0
            print(detail, file=sys.stderr)
            if reason == "delivery_unknown":
                # The prompt may already be in the session. A second try via
                # the gateway could then give the user the same answer twice.
                print(
                    f"delivery_unknown: the prompt may have reached session {session_id}; no retry",
                    file=sys.stderr,
                )
                return 3
            if reason not in OWNED_ELSEWHERE and reason != "dashboard_unreachable":
                if _needs_recovery(f"{detail} {reason}"):
                    return _recover_or_fail(
                        profile, session_id, prompt, detail, allow_recovery=allow_recovery
                    )
                return 1
            if reason in OWNED_ELSEWHERE:
                # Another runtime already owns the turn. Deliver there: there the
                # answer queues behind the turn instead of two runtimes fighting over the lock.
                print("note: another runtime owns the turn; delivering to it", file=sys.stderr)

    rc, detail, _reason = _gateway_delivery(profile, session_id, prompt)
    if rc == 0:
        print(detail)
        return 0
    print(detail, file=sys.stderr)
    if _needs_recovery(f"{detail} {_reason}"):
        return _recover_or_fail(profile, session_id, prompt, detail, allow_recovery=allow_recovery)
    return 1


def main(argv: list[str] | None = None) -> int:
    """``deliver_ws.py [--allow-recovery] <profile> <session_id> <prompt-file>``."""
    args = list(sys.argv[1:] if argv is None else argv)
    allow_recovery = False
    while "--allow-recovery" in args:
        args.remove("--allow-recovery")
        allow_recovery = True
    if len(args) != 3:
        print(
            "usage: deliver_ws.py [--allow-recovery] <profile> <session_id> <prompt-file>",
            file=sys.stderr,
        )
        return 2
    profile, session_id, prompt_path = args
    os.environ["HERMES_HOME"] = str(profile_home(profile))
    os.environ.setdefault("HERMES_QUIET", "1")
    prompt = Path(prompt_path).read_text(encoding="utf-8")
    return deliver(profile, session_id, prompt, allow_recovery=allow_recovery)


if __name__ == "__main__":
    sys.exit(main())
