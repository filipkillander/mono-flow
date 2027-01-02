"""Mono-flow store: one durable flow of questions, options and answers.

The store belongs to one Hermes profile: the active profile's own SQLite
database (``~/.hermes/profiles/<profile>/mono-flow/flow.db``; the default
profile keeps ``~/.hermes/mono-flow/flow.db``). The queue, the delivery worker
and the Desktop page all default to that profile. Agents write cards with the
``mono-flow`` CLI; the Hermes Desktop plugin reads and answers the same rows.
No network port, no token, no second source of truth.

Design rules that matter:

* Every card carries the creating ``profile``, ``agent`` and ``session_id`` so
  an answer can be delivered back to the session that asked. A non-empty
  ``session_id`` is checked against the profile's session ledger at post time,
  because a card whose session does not exist can never receive its answer —
  and a truncated id looks almost exactly like a real one.
* A card is never answerable without a free-text path. Options are optional;
  one option requires a reason, two or more require a recommendation.
* A card must carry information: it asks an answerable question, and when there
  is nothing to choose between it also states the background the reader needs. A
  status line or a notification is refused here instead of becoming flow noise.
* Card text is never silently truncated. Text over its cap is refused, because a
  question cut mid-sentence loses exactly the information the card exists to
  carry.
* Writes are short ``BEGIN IMMEDIATE`` transactions with WAL enabled so the
  CLI, several profile backends and the Desktop page can share the file.
"""

from __future__ import annotations

import base64
import hashlib
import json
import mimetypes
import os
import re
import shutil
import sqlite3
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

SCHEMA_VERSION = 6
MAX_QUESTION = 1200
MAX_CONTEXT = 4000
MAX_OPTIONS = 8
MAX_OPTION_LABEL = 160
MAX_OPTION_DETAIL = 600
MAX_REASON = 1200
MAX_ANSWER = 4000
MAX_TOPIC = 80
MAX_IMAGE_ALT = 300
MAX_IMAGE_SOURCE = 500

# A notice is not a card: nothing is being asked. It is one short, self-contained
# message from a job or agent to the user, with a headline that states the outcome
# and at most a few facts. It never needs a session, so it can be written by a
# script that has none.
MAX_NOTICE_TITLE = 140
MAX_NOTICE_BODY = 2000
MAX_NOTICE_FACT = 300
MAX_NOTICE_FACTS = 8
MAX_NOTICE_ACTION = 400
MAX_NOTICE_SOURCE = 80
NOTICE_SEVERITIES = ("info", "warning", "critical")

# Information floor: a card without these is noise in the flow, not a card.
MIN_QUESTION = 8
MIN_CONTEXT = 40
MIN_REASON = 20
# Closing an answered card without a delivery is a decision, so it carries a
# reason a later reader can judge.
MIN_CLOSE_REASON = 10

#: A profile name is a single directory name under the profiles root; it is
#: never a path. This keeps a payload-supplied profile from steering
#: ``profile_home()`` outside the Hermes tree.
PROFILE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")

OPEN_STATUSES = ("open", "parked")
VISIBLE_STATUSES = ("open", "answered", "parked", "dismissed", "expired")
#: Surfaces where a person answers. Recovery consent (a new, billable Hermes
#: turn) is the user's decision and is only accepted from these; an agent that
#: answers through the CLI cannot consent on the user's behalf.
RECOVERY_CONSENT_SURFACES = ("desktop", "mobile")


class ValidationError(ValueError):
    """A card or answer that would break the flow contract."""


def _root() -> Path:
    override = os.environ.get("MONO_FLOW_ROOT")
    if override:
        return Path(override).expanduser()
    hermes_root = os.environ.get("HERMES_ROOT")
    if hermes_root:
        return Path(hermes_root).expanduser()
    return Path.home() / ".hermes"


def _recorded_active_profile() -> str:
    """Hermes' own record of the active profile on this host, if there is one."""
    try:
        return (_root() / "active_profile").read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def active_profile() -> str:
    """The profile this process works for.

    The Hermes session variables win, then ``HERMES_HOME`` when it names a
    profile directory, then Hermes' ``active_profile`` record, then ``default``.
    The queue, the delivery worker and the store are all scoped to this profile
    unless a call names another one explicitly.
    """
    profile = (
        os.environ.get("HERMES_SESSION_PROFILE") or os.environ.get("HERMES_PROFILE") or ""
    ).strip()
    if not profile:
        home = (os.environ.get("HERMES_HOME") or "").strip()
        if home:
            home_path = Path(home).expanduser()
            # The root Hermes home is the default profile's home. It stays the
            # default even when another profile is recorded as active on the
            # host: an explicit HERMES_HOME naming the root wins over the record.
            try:
                if home_path.resolve() == _root().resolve():
                    return "default"
            except OSError:
                pass
            profile = home_path.name
    if profile in ("", "profiles", ".hermes", "hermes"):
        profile = _recorded_active_profile()
    profile = profile.strip()
    if profile in ("", "profiles", ".hermes", "hermes"):
        profile = "default"
    return profile


def profile_home(profile: str) -> Path:
    """The profile's own Hermes home. The default profile lives in the root.

    A profile name is a single directory name, never a path: anything that is
    not a plain name is refused here, so no caller (payload, environment or a
    named-profile API) can steer the path outside the Hermes tree.
    """
    name = (profile or "").strip()
    if name in ("", "default"):
        return _root()
    if not PROFILE_NAME_RE.match(name):
        raise ValidationError(f"invalid profile name: {name!r}")
    return profiles_root() / name


def store_path(profile: str | None = None) -> Path:
    """The store file one profile owns.

    ``MONO_FLOW_DB`` overrides the active profile's file only; another
    profile's store is always its own file under its Hermes home, so a
    cross-profile card can land in the receiving profile's queue.
    """
    name = (profile or "").strip() or active_profile()
    if name == active_profile():
        override = os.environ.get("MONO_FLOW_DB")
        if override:
            return Path(override).expanduser()
    return profile_home(name) / "mono-flow" / "flow.db"


def db_path() -> Path:
    """The active profile's own store; one queue per profile by default."""
    return store_path(active_profile())


#: The only environment a delivery child inherits from its launcher. Provider
#: keys, service tokens, secret-manager credentials and the launcher's own
#: Hermes session stay in the parent: the child authenticates with the target
#: profile's own configuration under ``HERMES_HOME``.
CHILD_ENV_ALLOWLIST = frozenset({
    "PATH",
    "HOME",
    "USER",
    "LOGNAME",
    "SHELL",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "TZ",
    "TERM",
    "TMPDIR",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "REQUESTS_CA_BUNDLE",
    "CURL_CA_BUNDLE",
    "XDG_CONFIG_HOME",
    "XDG_CACHE_HOME",
    "XDG_DATA_HOME",
    "XDG_RUNTIME_DIR",
    "VIRTUAL_ENV",
    "HERMES_AGENT_HOME",
    "HERMES_ROOT",
})
#: The plugin's own configuration namespace is allowed through: it holds
#: targets and timings, never credentials.
CHILD_ENV_PREFIXES = ("MONO_FLOW_",)


def child_env(profile: str, extra: dict[str, str] | None = None) -> dict[str, str]:
    """A minimal, profile-scoped environment for a delivery child process.

    Copying the launcher's environment and only swapping ``HERMES_HOME`` keeps
    every inherited credential: a child that starts a Hermes run would hold the
    launcher's secrets instead of the target profile's. This builds the child
    from an allowlist, points ``HERMES_HOME`` at the target profile and leaves
    credentials to that profile's own configuration.
    """
    target = (profile or "").strip() or active_profile()
    env = {
        key: value
        for key, value in os.environ.items()
        if key in CHILD_ENV_ALLOWLIST or key.startswith(CHILD_ENV_PREFIXES)
    }
    env["HERMES_HOME"] = str(profile_home(target))
    env["HERMES_PROFILE"] = target
    env["HERMES_QUIET"] = "1"
    if extra:
        env.update({key: str(value) for key, value in extra.items()})
    return env


def log_path() -> Path:
    return db_path().parent / "delivery.log"


def media_dir() -> Path:
    """Where card images live: beside the store, never inside it."""
    return db_path().parent / "media"


# One image contract for every surface. The Terminal serves the stored file over
# its own authenticated card endpoint; the Desktop and the mobile page inline it
# as a bounded data URI. Both refuse a name or a byte stream they cannot trust,
# and the stricter bound is the one kept here, so a card image that exists is an
# image both surfaces can actually show.
IMAGE_SUFFIXES = {
    "png": "image/png",
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "webp": "image/webp",
}
IMAGE_SIGNATURES = {
    "image/png": b"\x89PNG\r\n\x1a\n",
    "image/jpeg": b"\xff\xd8\xff",
    "image/webp": b"RIFF",
}
MAX_IMAGE_BYTES = 600_000


def profiles_root() -> Path:
    """Hermes' profile directory on this host: one session ledger per profile."""
    override = os.environ.get("MONO_FLOW_PROFILES_ROOT")
    if override:
        return Path(override).expanduser()
    return _root() / "profiles"


def session_db_path(profile: str) -> Path:
    """The profile's session ledger (Hermes ``state.db``).

    Built through ``profile_home()`` so a named profile is validated the same
    way as for the store: the ledger can never resolve outside the Hermes tree.
    """
    name = (profile or "").strip()
    if name in ("", "default"):
        return _root() / "state.db"
    return profile_home(name) / "state.db"


def session_status(profile: str, session_id: str) -> tuple[str, str]:
    """Is ``session_id`` a session that can actually receive an answer?

    Three answers, because the three cases need different behaviour:

    * ``none`` — no session was given. A card written by a script or a job has
      no session to ping, and that is allowed; the answer stays in the flow.
    * ``verified`` — the id is exactly one session in the profile's ledger.
    * ``invalid`` with a reason — the id is truncated, unknown, or cannot be
      checked. Posting it would create a card whose answer can never arrive, so
      the caller refuses instead.

    A length test is not enough: a truncated id keeps the prefix of the real
    one (`local-4f2a1` for `local-4f2a1c9d…`), so the ledger decides. The
    truncated case names the full id, because that is what the reader needs.
    """
    session_id = (session_id or "").strip()
    if not session_id:
        return "none", ""
    path = session_db_path(profile)
    if not path.is_file():
        return "invalid", (
            f"cannot verify session_id '{session_id}': {path} does not exist, so the "
            "session cannot be confirmed and an answer could never be delivered there"
        )
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=2.0)
        try:
            found = conn.execute(
                "SELECT 1 FROM sessions WHERE id = ?", (session_id,)
            ).fetchone()
            if found is not None:
                return "verified", ""
            longer = [
                row[0]
                for row in conn.execute(
                    "SELECT id FROM sessions WHERE substr(id, 1, ?) = ? "
                    "ORDER BY length(id) LIMIT 3",
                    (len(session_id), session_id),
                ).fetchall()
            ]
        finally:
            conn.close()
    except sqlite3.Error as exc:
        return "invalid", (
            f"cannot verify session_id '{session_id}' in {path}: {exc}"
        )
    if longer:
        return "invalid", (
            f"session_id '{session_id}' is not a session in {path}, but it is the start "
            f"of {', '.join(longer)}: a truncated session id can never receive the answer. "
            "Pass the full id (agents have it in $HERMES_SESSION_ID)"
        )
    return "invalid", (
        f"session_id '{session_id}' does not exist in {path}: a card posted for a session "
        "that does not exist can never receive its answer. Use $HERMES_SESSION_ID, or "
        "leave the session out when the card needs no delivery"
    )


def session_source(profile: str, session_id: str) -> str:
    """The session's source, read-only (``cron``, ``desktop``, ``discord`` …).

    The delivery engine uses it to refuse sending a flow answer to a
    scheduled job chat: it cannot run the prompt and only replies with a
    rejection. An empty string means the source could not be read, not that
    the session is free.
    """
    session_id = (session_id or "").strip()
    if not session_id:
        return ""
    path = session_db_path(profile)
    if not path.is_file():
        return ""
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=2.0)
        try:
            row = conn.execute(
                "SELECT source FROM sessions WHERE id = ?", (session_id,)
            ).fetchone()
        finally:
            conn.close()
    except sqlite3.Error:
        return ""
    return str(row[0]) if row else ""


def now() -> float:
    return time.time()


HUMAN_CHAT_SOURCES = frozenset({
    "photon", "imessage", "sms", "discord", "whatsapp", "signal", "telegram",
    "slack", "teams", "matrix",
})


def session_identity(profile: str, session_id: str) -> tuple[str, str]:
    """``(source, session_key)`` for one session, read-only.

    ``session_key`` names the peer a chat session belongs to (a phone number, a
    user id); an empty string means the ledger has no such column or no value.
    """
    session_id = (session_id or "").strip()
    if not session_id:
        return "", ""
    path = session_db_path(profile)
    if not path.is_file():
        return "", ""
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=2.0)
        try:
            columns = {row[1] for row in conn.execute("PRAGMA table_info(sessions)")}
            select = "source, session_key" if "session_key" in columns else "source, '' AS session_key"
            row = conn.execute(
                f"SELECT {select} FROM sessions WHERE id = ?", (session_id,)
            ).fetchone()
        finally:
            conn.close()
    except sqlite3.Error:
        return "", ""
    if row is None:
        return "", ""
    return str(row[0] or ""), str(row[1] or "")


def principals() -> dict[str, list[str]]:
    """Peer identities that are the human's own chats, per session source.

    ``principals.json`` next to the store maps a source to the identities that
    belong to the person running the flow, e.g.
    ``{"photon": ["+46…4206"], "discord": ["2367…"]}``. Every other chat is
    somebody else's conversation and is never a target for a flow answer.
    """
    path = db_path().parent / "principals.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    table: dict[str, list[str]] = {}
    for source, entries in data.items():
        if isinstance(entries, list):
            table[str(source)] = [str(item).strip() for item in entries if str(item).strip()]
    return table


def identity_is_principal(source: str, session_key: str, table: dict[str, list[str]]) -> bool:
    key = (session_key or "").strip()
    if not key:
        return False
    for entry in table.get(source, []):
        if key == entry or key.endswith(entry) or key.endswith(f";{entry}"):
            return True
    return False


def delivery_target_for_session(
    profile: str,
    session_id: str,
    table: dict[str, list[str]] | None = None,
) -> tuple[str, str]:
    """``('deliver'|'redirect'|'block', reason)`` for one card's session.

    A flow answer is work for the agent, so it may only land in the human's own
    surface. A chat session that belongs to somebody else is redirected: the
    answer is worked in an attended session instead of being replied into that
    person's conversation, where it read as unexplained technical chatter.
    """
    source, key = session_identity(profile, session_id)
    if source == "cron":
        return "block", (
            "the session belongs to a scheduled job (source=cron) and cannot "
            "run an answer from the flow"
        )
    if not source or source not in HUMAN_CHAT_SOURCES:
        return "deliver", ""
    if identity_is_principal(source, key, principals() if table is None else table):
        return "deliver", ""
    return "redirect", (
        f"source={source}: the session belongs to another person's conversation, "
        "so an answer from the flow must not be replied into it"
    )


def recent_work_session(profile: str, exclude: str = "") -> str:
    """The most recent attended session that can receive a redirected answer."""
    path = session_db_path(profile)
    if not path.is_file():
        return ""
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=2.0)
        try:
            columns = {row[1] for row in conn.execute("PRAGMA table_info(sessions)")}
            order = "last_activity_at" if "last_activity_at" in columns else "started_at"
            rows = conn.execute(
                f"SELECT id, source FROM sessions ORDER BY {order} DESC LIMIT 80"
            ).fetchall()
        finally:
            conn.close()
    except sqlite3.Error:
        return ""
    for sid, source in rows:
        source = str(source or "")
        if not sid or str(sid) == exclude:
            continue
        if source in HUMAN_CHAT_SOURCES or source in ("cron", "subagent"):
            continue
        return str(sid)
    return ""


def set_delivery_target(
    card_ids: list[str],
    target: str,
    detail: str = "",
    conn: sqlite3.Connection | None = None,
) -> None:
    """Record the session the answer was actually delivered into."""
    if not card_ids:
        return
    own = conn is None
    conn = conn or connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            ts = now()
            for card_id in card_ids:
                conn.execute(
                    "UPDATE cards SET delivery_target=?, updated_at=? WHERE id=?",
                    (target, ts, card_id),
                )
                if detail:
                    conn.execute(
                        "INSERT INTO card_events(card_id, ts, kind, detail) VALUES(?,?,?,?)",
                        (card_id, ts, "delivery_redirect", detail),
                    )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    finally:
        if own:
            conn.close()


def iso(ts: float | None) -> str:
    if not ts:
        return ""
    return datetime.fromtimestamp(float(ts)).strftime("%Y-%m-%d %H:%M")


def age(ts: float | None) -> str:
    if not ts:
        return "?"
    seconds = max(0, int(now() - float(ts)))
    if seconds < 60:
        return "just now"
    minutes = seconds // 60
    if minutes < 60:
        return f"{minutes} min"
    hours = minutes // 60
    if hours < 36:
        return f"{hours} h"
    days = hours // 24
    return f"{days} d"


def connect(path: Path | None = None) -> sqlite3.Connection:
    target = Path(path) if path else db_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(target.parent, 0o700)
    except OSError:
        pass
    conn = sqlite3.connect(target, timeout=15.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA busy_timeout=15000")
    conn.execute("PRAGMA foreign_keys=ON")
    try:
        os.chmod(target, 0o600)
    except OSError:
        pass
    init_db(conn)
    return conn


_SCHEMA = """
CREATE TABLE IF NOT EXISTS cards (
    id TEXT PRIMARY KEY,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    profile TEXT NOT NULL DEFAULT '',
    agent TEXT NOT NULL DEFAULT '',
    session_id TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL DEFAULT '',
    topic TEXT NOT NULL DEFAULT '',
    question TEXT NOT NULL,
    context TEXT NOT NULL DEFAULT '',
    options_json TEXT NOT NULL DEFAULT '[]',
    recommended TEXT NOT NULL DEFAULT '',
    recommendation_reason TEXT NOT NULL DEFAULT '',
    single_reason TEXT NOT NULL DEFAULT '',
    priority INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'open',
    answer TEXT NOT NULL DEFAULT '',
    answer_choice TEXT NOT NULL DEFAULT '',
    answered_at REAL,
    answered_via TEXT NOT NULL DEFAULT '',
    delivery_state TEXT NOT NULL DEFAULT 'none',
    delivery_attempts INTEGER NOT NULL DEFAULT 0,
    delivered_at REAL,
    delivery_error TEXT NOT NULL DEFAULT '',
    next_attempt_at REAL,
    last_delivery_at REAL,
    dedupe_key TEXT,
    image_path TEXT NOT NULL DEFAULT '',
    image_alt TEXT NOT NULL DEFAULT '',
    image_source TEXT NOT NULL DEFAULT '',
    session_verified INTEGER NOT NULL DEFAULT 0,
    session_unbound INTEGER NOT NULL DEFAULT 0,
    consent_recovery INTEGER NOT NULL DEFAULT 0,
    consent_recovery_via TEXT NOT NULL DEFAULT '',
    consent_cross_profile INTEGER NOT NULL DEFAULT 0,
    answered_profile TEXT NOT NULL DEFAULT ''
);
CREATE UNIQUE INDEX IF NOT EXISTS cards_dedupe_open
    ON cards(dedupe_key) WHERE dedupe_key IS NOT NULL;
CREATE INDEX IF NOT EXISTS cards_status ON cards(status, priority, created_at);
CREATE INDEX IF NOT EXISTS cards_delivery ON cards(delivery_state, next_attempt_at);

CREATE TABLE IF NOT EXISTS card_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    card_id TEXT NOT NULL,
    ts REAL NOT NULL,
    kind TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS card_events_card ON card_events(card_id, ts);

CREATE TABLE IF NOT EXISTS notices (
    id TEXT PRIMARY KEY,
    created_at REAL NOT NULL,
    profile TEXT NOT NULL DEFAULT '',
    agent TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL DEFAULT '',
    topic TEXT NOT NULL DEFAULT '',
    severity TEXT NOT NULL DEFAULT 'info',
    title TEXT NOT NULL,
    body TEXT NOT NULL DEFAULT '',
    facts_json TEXT NOT NULL DEFAULT '[]',
    action TEXT NOT NULL DEFAULT '',
    dedupe_key TEXT,
    read_at REAL,
    archived_at REAL
);
CREATE INDEX IF NOT EXISTS notices_created ON notices(archived_at, created_at DESC);
CREATE UNIQUE INDEX IF NOT EXISTS notices_dedupe
    ON notices(dedupe_key) WHERE dedupe_key IS NOT NULL AND archived_at IS NULL;

CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""

# Columns added after the first release. Each is applied only when
# PRAGMA table_info(cards) says it is missing, so an existing store is migrated
# in place and every older card keeps working with an empty value.
_CARD_MIGRATIONS = (
    ("image_path", "TEXT NOT NULL DEFAULT ''"),
    ("image_alt", "TEXT NOT NULL DEFAULT ''"),
    ("image_source", "TEXT NOT NULL DEFAULT ''"),
    ("closed_at", "REAL"),
    ("close_reason", "TEXT NOT NULL DEFAULT ''"),
    ("session_verified", "INTEGER NOT NULL DEFAULT 0"),
    ("consent_recovery", "INTEGER NOT NULL DEFAULT 0"),
    ("consent_cross_profile", "INTEGER NOT NULL DEFAULT 0"),
    ("answered_profile", "TEXT NOT NULL DEFAULT ''"),
    ("session_unbound", "INTEGER NOT NULL DEFAULT 0"),
    ("consent_recovery_via", "TEXT NOT NULL DEFAULT ''"),
    ("delivery_target", "TEXT NOT NULL DEFAULT ''"),
)


def _migrate(conn: sqlite3.Connection) -> None:
    columns = {row[1] for row in conn.execute("PRAGMA table_info(cards)")}
    added: set[str] = set()
    for name, declaration in _CARD_MIGRATIONS:
        if name not in columns:
            conn.execute(f"ALTER TABLE cards ADD COLUMN {name} {declaration}")
            added.add(name)
    if "session_unbound" in added:
        # Older rows have no session at all; they are unbound by definition.
        conn.execute("UPDATE cards SET session_unbound=1 WHERE COALESCE(session_id, '')=''")


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(_SCHEMA)
    _migrate(conn)
    conn.execute(
        "INSERT OR IGNORE INTO meta(key, value) VALUES('schema_version', ?)",
        (str(SCHEMA_VERSION),),
    )
    conn.execute(
        "UPDATE meta SET value=? WHERE key='schema_version' AND CAST(value AS INTEGER) < ?",
        (str(SCHEMA_VERSION), SCHEMA_VERSION),
    )


def migrate_store(source: str | Path, profile: str | None = None) -> dict[str, int]:
    """Copy one profile's rows from a legacy shared store into this store.

    Earlier versions kept one ``flow.db`` for every profile on the host. The
    store now belongs to one profile, so an existing install may import its own
    rows once. The old file is left untouched, rows already present are kept as
    they are, and nothing that belongs to another profile is copied.
    """
    want = (profile or "").strip() or active_profile()
    source_path = Path(source).expanduser()
    if not source_path.is_file():
        raise ValidationError(f"no store to import from: {source_path}")
    if source_path.resolve() == db_path().resolve():
        raise ValidationError("the source is already this profile's store")
    src = sqlite3.connect(f"file:{source_path}?mode=ro", uri=True, timeout=5.0)
    src.row_factory = sqlite3.Row
    try:
        cards = src.execute("SELECT * FROM cards WHERE profile = ?", (want,)).fetchall()
        notices = src.execute("SELECT * FROM notices WHERE profile = ?", (want,)).fetchall()
        events: dict[str, list[sqlite3.Row]] = {}
        for card in cards:
            events[card["id"]] = src.execute(
                "SELECT ts, kind, detail FROM card_events WHERE card_id = ? ORDER BY id",
                (card["id"],),
            ).fetchall()
    except sqlite3.Error as exc:
        raise ValidationError(f"cannot read {source_path}: {exc}") from None
    finally:
        src.close()
    copied = {"cards": 0, "events": 0, "notices": 0}
    conn = connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            for table, rows, counter in (
                ("cards", cards, "cards"),
                ("notices", notices, "notices"),
            ):
                for row in rows:
                    payload = dict(row)
                    columns = ", ".join(payload)
                    marks = ",".join("?" for _ in payload)
                    cur = conn.execute(
                        f"INSERT OR IGNORE INTO {table}({columns}) VALUES({marks})",
                        tuple(payload.values()),
                    )
                    if not cur.rowcount:
                        continue
                    copied[counter] += 1
                    if table == "cards":
                        for event in events.get(row["id"], []):
                            conn.execute(
                                "INSERT INTO card_events(card_id, ts, kind, detail) "
                                "VALUES(?,?,?,?)",
                                (row["id"], event["ts"], event["kind"], event["detail"]),
                            )
                            copied["events"] += 1
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    finally:
        conn.close()
    return copied


def _event(conn: sqlite3.Connection, card_id: str, kind: str, detail: str = "") -> None:
    conn.execute(
        "INSERT INTO card_events(card_id, ts, kind, detail) VALUES(?,?,?,?)",
        (card_id, now(), kind, detail[:800]),
    )


def _clean(value: Any, limit: int) -> str:
    return str(value or "").strip()[:limit]


def _text(value: Any, limit: int, field: str) -> str:
    """Card text that must never lose meaning to a silent cut."""
    text = str(value or "").strip()
    if len(text) > limit:
        raise ValidationError(
            f"{field} is {len(text)} characters and the cap is {limit}: shorten it "
            "so the card says what it means instead of being cut off"
        )
    return text


def _normalize_question(value: str) -> str:
    return re.sub(r"\s+", " ", value.strip().lower())


def _normalize_options(raw: Any) -> list[dict[str, Any]]:
    if raw is None:
        return []
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, Iterable) or isinstance(raw, (dict, bytes)):
        raise ValidationError("options must be a list of strings or objects")
    options: list[dict[str, Any]] = []
    for item in raw:
        if isinstance(item, str):
            label = _clean(item, MAX_OPTION_LABEL)
            detail = ""
            recommended = False
        elif isinstance(item, dict):
            label = _clean(item.get("label") or item.get("text") or item.get("value"), MAX_OPTION_LABEL)
            detail = _clean(item.get("detail") or item.get("description"), MAX_OPTION_DETAIL)
            recommended = bool(item.get("recommended"))
        else:
            raise ValidationError("each option must be a string or an object with a label")
        if not label:
            raise ValidationError("an option cannot be empty")
        if any(existing["label"].casefold() == label.casefold() for existing in options):
            raise ValidationError(f"duplicate option: {label}")
        options.append({"label": label, "detail": detail, "recommended": recommended})
    if len(options) > MAX_OPTIONS:
        raise ValidationError(f"at most {MAX_OPTIONS} options are allowed")
    return options


def _context_default() -> tuple[str, str, str, str]:
    profile = active_profile()
    session_id = os.environ.get("HERMES_SESSION_ID", "")
    source = os.environ.get("HERMES_SESSION_SOURCE", "") or "agent"
    agent = profile
    return profile, agent, session_id, source


def validate_card(payload: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValidationError("card must be an object")
    question = _text(payload.get("question"), MAX_QUESTION, "question")
    if not question:
        raise ValidationError("question is required")
    if len(question) < MIN_QUESTION:
        raise ValidationError(
            f"question must be at least {MIN_QUESTION} characters: a card has to ask "
            "something the user can answer"
        )
    if "?" not in question:
        raise ValidationError(
            "question must ask something the user can answer, so it has to contain a "
            "'?': a status line or a notification is not a card, put it in the thread"
        )
    options = _normalize_options(payload.get("options"))
    recommended = _clean(payload.get("recommended") or payload.get("recommendation"), MAX_OPTION_LABEL)
    explicit = [item["label"] for item in options if item.get("recommended")]
    if recommended and explicit and recommended.casefold() not in {item.casefold() for item in explicit}:
        raise ValidationError("recommended disagrees with the option marked recommended")
    if not recommended and explicit:
        recommended = explicit[0]
    if options and recommended and recommended.casefold() not in {item["label"].casefold() for item in options}:
        raise ValidationError("recommended must match one of the options")
    if len(options) >= 2 and not recommended:
        raise ValidationError(
            "two or more options require 'recommended' naming the option you advise, "
            "or present a single option with 'single_reason'"
        )
    if recommended:
        chosen = recommended.casefold()
        for item in options:
            item["recommended"] = item["label"].casefold() == chosen
    single_reason = _text(
        payload.get("single_reason") or payload.get("only_reason"), MAX_REASON, "single_reason"
    )
    if len(options) <= 1 and re.search(r"\b(eller|or)\b", question, re.IGNORECASE):
        raise ValidationError(
            "the question names the answer paths itself ('eller'/'or'): those paths "
            "are the alternatives, so post them as '--option' entries with a "
            "recommendation instead of a zero/one-option card; 'single_reason' exists "
            "when there is genuinely only one way"
        )
    context = _text(payload.get("context") or payload.get("details"), MAX_CONTEXT, "context")
    if len(options) <= 1 and not single_reason:
        raise ValidationError(
            "a card with zero or one option must explain why in 'single_reason'"
        )
    if len(options) <= 1:
        if len(single_reason) < MIN_REASON:
            raise ValidationError(
                f"'single_reason' must be at least {MIN_REASON} characters: say why this "
                "is the only path"
            )
        if _normalize_question(single_reason) == _normalize_question(question):
            raise ValidationError(
                "'single_reason' must explain the choice, not repeat the question"
            )
    if len(context) < MIN_CONTEXT:
        raise ValidationError(
            "every card must carry the background in 'context' of at least "
            f"{MIN_CONTEXT} characters: what the user needs in order to answer. "
            "A card whose reader cannot see what it concerns is noise in the "
            "only decision flow"
        )
    recommendation_reason = _text(
        payload.get("recommendation_reason") or payload.get("why"), MAX_REASON, "recommendation_reason"
    )
    profile, agent, session_id, source = _context_default()
    origin_session = session_id
    requested_profile = _clean(payload.get("profile"), 40)
    if requested_profile and not PROFILE_NAME_RE.match(requested_profile):
        raise ValidationError(
            "profile must be a plain profile name (letters, digits, '.', '_' or '-', "
            f"no path): '{requested_profile}'"
        )
    profile = requested_profile or profile
    agent = _clean(payload.get("agent"), 80) or agent
    payload_session = _clean(payload.get("session_id") or payload.get("session"), 120)
    session_id = payload_session or session_id
    source = _clean(payload.get("source"), 40) or source
    priority = payload.get("priority", 0)
    try:
        priority = max(0, min(3, int(priority)))
    except (TypeError, ValueError):
        priority = 0
    dedupe_key = _clean(payload.get("dedupe_key"), 120)
    if not dedupe_key:
        fingerprint = "|".join(
            [agent.casefold(), session_id, _normalize_question(question)]
        )
        dedupe_key = "auto-" + hashlib.sha256(fingerprint.encode("utf-8")).hexdigest()[:20]
    return {
        "profile": profile,
        "agent": agent,
        "session_id": session_id,
        "origin_session_id": origin_session,
        "session_supplied": bool(payload_session),
        "source": source,
        "consent_cross_profile": payload.get("consent_cross_profile") is True,
        "topic": _clean(payload.get("topic"), MAX_TOPIC),
        "question": question,
        "context": context,
        "options": options,
        "recommended": recommended,
        "recommendation_reason": recommendation_reason,
        "single_reason": single_reason,
        "priority": priority,
        "dedupe_key": dedupe_key,
        "image_path": _clean(os.path.basename(str(payload.get("image_path") or "")), 200),
        "image_alt": _text(payload.get("image_alt"), MAX_IMAGE_ALT, "image_alt"),
        "image_source": _text(payload.get("image_source"), MAX_IMAGE_SOURCE, "image_source"),
    }


def create_card(payload: dict[str, Any], conn: sqlite3.Connection | None = None) -> tuple[dict[str, Any], bool]:
    """Insert one card bound to its active profile and a verified session.

    The card is bound to the posting session (``$HERMES_SESSION_ID``): a
    different ``session_id`` in the payload is refused, because an answer must
    reach the session that asked. A non-empty ``session_id`` must exist in the
    profile's ledger; a truncated or unknown id would leave a card whose answer
    can never be delivered, so it is refused here instead. A card without a
    verified session is marked unbound and its answer stays in the flow.

    The card belongs to the active profile and is written into its own store.
    Posting for another profile is refused unless the caller passes
    ``consent_cross_profile: true`` and the card's own ``session_id``, verified
    in that profile's ledger; the card is then written into the receiving
    profile's own store, so it lands in that profile's queue and its worker
    delivers the answer to that profile's session.
    """
    data = validate_card(payload)
    origin_profile = active_profile()
    target_profile = data["profile"]
    cross = target_profile != origin_profile
    consent_cross = bool(data.get("consent_cross_profile"))
    if cross and not consent_cross:
        raise ValidationError(
            f"card profile '{target_profile}' is not the active profile '{origin_profile}': "
            "a card for another profile needs explicit consent "
            "(consent_cross_profile: true)"
        )
    if cross and not data.get("session_supplied"):
        raise ValidationError(
            "a card for another profile needs its own session_id, verified in that "
            "profile's ledger, so the answer has somewhere to go; the posting session "
            "is never used for another profile"
        )
    if cross and data.get("image_path"):
        raise ValidationError(
            "a card for another profile cannot carry a picture: the media directory "
            "belongs to one profile; post the picture from the receiving profile"
        )
    if not cross and data["origin_session_id"] and data["session_id"] != data["origin_session_id"]:
        raise ValidationError(
            "the card must bind to the session that posts it ($HERMES_SESSION_ID): "
            f"'{data['session_id']}' is not the posting session "
            f"'{data['origin_session_id']}'"
        )
    state, why = session_status(target_profile, data["session_id"])
    if state == "invalid":
        raise ValidationError(why)
    session_verified = 1 if state == "verified" else 0
    # A card without a verified session is marked unbound, so nothing assumes
    # its answer will reach a session; the answer stays in the flow.
    session_unbound = 0 if session_verified else 1
    if conn is not None and cross:
        raise ValidationError(
            "a cross-profile card is written into the receiving profile's own store; "
            "no shared connection"
        )
    own = conn is None
    conn = conn or connect(store_path(target_profile))
    try:
        card_id = "c" + uuid.uuid4().hex[:12]
        ts = now()
        conn.execute("BEGIN IMMEDIATE")
        try:
            existing = conn.execute(
                "SELECT * FROM cards WHERE dedupe_key = ?", (data["dedupe_key"],)
            ).fetchone()
            if existing is not None:
                conn.execute("COMMIT")
                return row_to_card(existing), False
            conn.execute(
                """INSERT INTO cards(
                    id, created_at, updated_at, profile, agent, session_id, source, topic,
                    question, context, options_json, recommended, recommendation_reason,
                    single_reason, priority, status, delivery_state, dedupe_key,
                    image_path, image_alt, image_source,
                    session_verified, session_unbound, consent_cross_profile
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    card_id,
                    ts,
                    ts,
                    data["profile"],
                    data["agent"],
                    data["session_id"],
                    data["source"],
                    data["topic"],
                    data["question"],
                    data["context"],
                    json.dumps(data["options"], ensure_ascii=False),
                    data["recommended"],
                    data["recommendation_reason"],
                    data["single_reason"],
                    data["priority"],
                    "open",
                    "none",
                    data["dedupe_key"],
                    data["image_path"],
                    data["image_alt"],
                    data["image_source"],
                    session_verified,
                    session_unbound,
                    1 if consent_cross else 0,
                ),
            )
            detail = f"@{data['agent']} via {data['source']}"
            if cross:
                detail += f" for profile {target_profile}"
            if session_unbound:
                detail += " (unbound)"
            _event(conn, card_id, "created", detail)
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        row = conn.execute("SELECT * FROM cards WHERE id = ?", (card_id,)).fetchone()
        return row_to_card(row), True
    finally:
        if own:
            conn.close()


def edit_card(
    card_id: str, changes: dict[str, Any], conn: sqlite3.Connection | None = None
) -> dict[str, Any]:
    """Change an open card in place so its id and history survive.

    Editing exists because a card that is almost right must not be closed and
    reposted: the answer thread, the ping state and the dedupe key all belong to
    the id. The merged card is re-validated, so the information floor still
    applies after an edit.
    """
    own = conn is None
    conn = conn or connect()
    try:
        row = conn.execute("SELECT * FROM cards WHERE id = ?", (card_id,)).fetchone()
        if row is None:
            raise ValidationError(f"unknown card: {card_id}")
        card = row_to_card(row)
        if card.get("status") != "open":
            raise ValidationError(
                f"only an open card can be edited, this one is {card.get('status')}"
            )
        current_labels = [option.get("label", "") for option in card.get("options", [])]
        merged_options: list[Any] = [
            {"label": option.get("label", ""), "detail": option.get("detail", "")}
            for option in card.get("options", [])
        ]
        if "options" in changes and changes["options"] is not None:
            merged_options = list(changes["options"])
        for extra in changes.get("add_options") or []:
            merged_options.append(extra)
        payload = {
            "question": changes.get("question") or card.get("question", ""),
            "options": merged_options,
            "recommended": changes.get("recommended") or card.get("recommended", ""),
            "recommendation_reason": changes.get("recommendation_reason")
            if changes.get("recommendation_reason") is not None
            else card.get("recommendation_reason", ""),
            "single_reason": card.get("single_reason", ""),
            "topic": card.get("topic", ""),
            "context": changes.get("context")
            if changes.get("context") is not None
            else card.get("context", ""),
            "priority": card.get("priority", 0)
            if changes.get("priority") is None
            else changes["priority"],
            "profile": card.get("profile", ""),
            "agent": card.get("agent", ""),
            "session_id": card.get("session_id", ""),
            "source": card.get("source", ""),
            "dedupe_key": card.get("dedupe_key", ""),
        }
        data = validate_card(payload)
        new_labels = [
            str(item.get("label", "") if isinstance(item, dict) else item)
            for item in merged_options
        ]
        added = [label for label in new_labels if label not in current_labels]
        detail_bits = []
        if added:
            detail_bits.append("added: " + ", ".join(added))
        if changes.get("context") is not None and changes["context"] != card.get("context"):
            detail_bits.append("new background")
        if changes.get("question") and changes["question"] != card.get("question"):
            detail_bits.append("new question")
        if changes.get("recommended") and changes["recommended"] != card.get("recommended"):
            detail_bits.append("new recommendation")
        if changes.get("priority") is not None and int(changes["priority"]) != int(card.get("priority") or 0):
            detail_bits.append(f"priority {changes['priority']}")
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute(
                """UPDATE cards SET
                    updated_at = ?, question = ?, context = ?, options_json = ?,
                    recommended = ?, recommendation_reason = ?, priority = ?
                WHERE id = ?""",
                (
                    now(),
                    data["question"],
                    data["context"],
                    json.dumps(data["options"], ensure_ascii=False),
                    data["recommended"],
                    data["recommendation_reason"],
                    data["priority"],
                    card_id,
                ),
            )
            _event(conn, card_id, "edited", "; ".join(detail_bits) or "updated card")
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        updated = conn.execute("SELECT * FROM cards WHERE id = ?", (card_id,)).fetchone()
        return row_to_card(updated)
    finally:
        if own:
            conn.close()


def row_to_card(row: sqlite3.Row) -> dict[str, Any]:
    if row is None:
        return {}
    card = dict(row)
    try:
        card["options"] = json.loads(card.pop("options_json") or "[]")
    except json.JSONDecodeError:
        card["options"] = []
    if card.get("recommended"):
        chosen = str(card["recommended"]).casefold()
        for option in card["options"]:
            option["recommended"] = str(option.get("label", "")).casefold() == chosen
    card["age"] = age(card.get("created_at"))
    card["shown"] = iso(card.get("created_at"))
    card["answered_shown"] = iso(card.get("answered_at"))
    card["delivered_shown"] = iso(card.get("delivered_at"))
    card["session_short"] = (card.get("session_id") or "")[-6:]
    card["unbound"] = bool(card.get("session_unbound")) or not card.get("session_id")
    card["closed"] = bool(card.get("closed_at"))
    card["closed_shown"] = iso(card.get("closed_at"))
    card["image_src"] = _image_src(card.get("image_path") or "")
    card["image_link"] = _image_link(
        str(card.get("image_source") or ""), str(card.get("image_path") or "")
    )
    return card


_IMAGE_MAX_BYTES = MAX_IMAGE_BYTES


def _image_src(name: str) -> str:
    """The card image as a data URI, so every surface can show it without a route."""
    if not name or "/" in name or "\\" in name or name.startswith("."):
        return ""
    path = media_dir() / name
    try:
        data = path.read_bytes()
    except OSError:
        return ""
    if not data or len(data) > _IMAGE_MAX_BYTES:
        return ""
    mime = mimetypes.guess_type(str(path))[0] or "image/png"
    return "data:%s;base64,%s" % (mime, base64.b64encode(data).decode("ascii"))


def _image_link(source: str, name: str) -> str:
    """The one line a text-only surface can print for a card image.

    Nothing is uploaded, so there is no hosted picture to point at. When the
    picture came from a public URL, that URL is the link a text surface shows;
    otherwise the flow's own stored copy is, because it is the one file that
    still exists after the author's original is moved or deleted.
    """
    if not name:
        return ""
    source = source.strip()
    if source.lower().startswith(("http://", "https://")):
        return source
    return str(media_dir() / name)


def _image_name(source: Path) -> str:
    """A stored name the Terminal accepts: uuid prefix, safe stem, real suffix.

    The Terminal only serves a name that matches its own pattern, so the store
    writes exactly that shape instead of letting an editor's filename leak in.
    """
    stem = re.sub(r"[^a-z0-9]+", "-", source.stem.casefold()).strip("-")[:40] or "image"
    return f"{uuid.uuid4().hex[:8]}-{stem}{source.suffix.lower()}"


def validate_image(source: str | Path) -> tuple[Path, str]:
    """Return the readable source and its media type, or refuse it.

    The picture is the one thing on a card a surface renders instead of reads,
    so both the name and the bytes are checked here: an extension alone would
    let a text file be served as an image, and a symlink would let a card point
    at anything on the host.
    """
    path = Path(str(source)).expanduser()
    try:
        info = path.lstat()
    except OSError as error:
        raise ValidationError(f"image does not exist: {source}") from error
    if path.is_symlink():
        raise ValidationError("image must be a real file, not a symlink")
    if not path.is_file():
        raise ValidationError("image must be a regular file")
    if not 0 < info.st_size <= MAX_IMAGE_BYTES:
        raise ValidationError(
            f"image must be between 1 and {MAX_IMAGE_BYTES} bytes; the preview is "
            "inlined whole, so downscale it instead of attaching the original"
        )
    media_type = IMAGE_SUFFIXES.get(path.suffix.lower().lstrip("."))
    if media_type is None:
        raise ValidationError("image must be a .png, .jpg, .jpeg or .webp file")
    try:
        with path.open("rb") as handle:
            head = handle.read(16)
    except OSError as error:
        raise ValidationError(f"image could not be read: {source}") from error
    if not head.startswith(IMAGE_SIGNATURES[media_type]):
        raise ValidationError("image content is not the type its name claims")
    if media_type == "image/webp" and head[8:12] != b"WEBP":
        raise ValidationError("image content is not the type its name claims")
    return path, media_type


def store_image(
    source: str | Path, alt: str = "", reference: str = ""
) -> dict[str, str]:
    """Copy one validated picture into the flow's own media directory.

    Nothing is uploaded and no second owner appears: the file lands beside the
    store, the card keeps only its name, and every surface reads it from there.
    """
    path, _ = validate_image(source)
    media = media_dir()
    try:
        media.mkdir(parents=True, exist_ok=True)
        os.chmod(media, 0o700)
    except OSError as error:
        raise ValidationError(f"image directory is not writable: {error}") from error
    name = _image_name(path)
    target = media / name
    try:
        with path.open("rb") as src, target.open("xb") as dst:
            shutil.copyfileobj(src, dst)
        os.chmod(target, 0o600)
        if not 0 < target.stat().st_size <= MAX_IMAGE_BYTES:
            raise OSError("stored copy has an unexpected size")
    except OSError as error:
        target.unlink(missing_ok=True)
        raise ValidationError(f"image could not be stored: {error}") from error
    return {
        "image_path": name,
        "image_alt": _text(alt, MAX_IMAGE_ALT, "image_alt"),
        "image_source": _text(reference or str(path), MAX_IMAGE_SOURCE, "image_source"),
    }


def drop_image(name: str) -> None:
    """Remove one stored copy, and only a name the store itself could write."""
    if not name or os.path.basename(name) != name or name.startswith("."):
        return
    try:
        (media_dir() / name).unlink(missing_ok=True)
    except OSError:
        return


def attach_image(
    card_id: str,
    source: str | Path,
    alt: str = "",
    reference: str = "",
    conn: sqlite3.Connection | None = None,
) -> dict[str, Any]:
    """Put a picture on an open card, replacing and removing any earlier one."""
    own = conn is None
    conn = conn or connect()
    try:
        row = conn.execute("SELECT * FROM cards WHERE id = ?", (card_id,)).fetchone()
        if row is None:
            raise ValidationError(f"unknown card: {card_id}")
        card = row_to_card(row)
        if card.get("status") != "open":
            raise ValidationError(
                f"only an open card can carry a new image, this one is {card.get('status')}"
            )
        stored = store_image(source, alt, reference)
        previous = str(card.get("image_path") or "")
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute(
                """UPDATE cards SET updated_at = ?, image_path = ?, image_alt = ?,
                   image_source = ? WHERE id = ?""",
                (
                    now(),
                    stored["image_path"],
                    stored["image_alt"],
                    stored["image_source"],
                    card_id,
                ),
            )
            _event(conn, card_id, "image", stored["image_path"])
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            drop_image(stored["image_path"])
            raise
        if previous and previous != stored["image_path"]:
            drop_image(previous)
        updated = conn.execute("SELECT * FROM cards WHERE id = ?", (card_id,)).fetchone()
        return row_to_card(updated)
    finally:
        if own:
            conn.close()


def clear_image(card_id: str, conn: sqlite3.Connection | None = None) -> dict[str, Any]:
    """Take the picture off an open card and remove the stored copy."""
    own = conn is None
    conn = conn or connect()
    try:
        row = conn.execute("SELECT * FROM cards WHERE id = ?", (card_id,)).fetchone()
        if row is None:
            raise ValidationError(f"unknown card: {card_id}")
        card = row_to_card(row)
        if card.get("status") != "open":
            raise ValidationError(
                f"only an open card can be edited, this one is {card.get('status')}"
            )
        previous = str(card.get("image_path") or "")
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute(
                """UPDATE cards SET updated_at = ?, image_path = '', image_alt = '',
                   image_source = '' WHERE id = ?""",
                (now(), card_id),
            )
            _event(conn, card_id, "image", "borttagen")
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        if previous:
            drop_image(previous)
        updated = conn.execute("SELECT * FROM cards WHERE id = ?", (card_id,)).fetchone()
        return row_to_card(updated)
    finally:
        if own:
            conn.close()


def get_card(card_id: str, conn: sqlite3.Connection | None = None) -> dict[str, Any] | None:
    own = conn is None
    conn = conn or connect()
    try:
        row = conn.execute("SELECT * FROM cards WHERE id = ?", (card_id,)).fetchone()
        return row_to_card(row) if row else None
    finally:
        if own:
            conn.close()


def list_cards(
    status: str = "open",
    limit: int = 200,
    conn: sqlite3.Connection | None = None,
    profile: str | None = None,
) -> list[dict[str, Any]]:
    """List cards of the active profile (or an explicitly named profile).

    A named profile reads that profile's own store, so the call matches the
    queue a worker in that profile claims from.
    """
    want = (profile or "").strip() or active_profile()
    own = conn is None
    conn = conn or connect(store_path(want))
    try:
        limit = max(1, min(500, int(limit)))
        if status == "open":
            # The open queue is a timeline: oldest card first, newest last.
            # Priority stays a field the operator can read, but it must never
            # reorder the list — a high-priority card created late belongs at
            # the end of the chronology, not ahead of older unanswered work.
            rows = conn.execute(
                """SELECT * FROM cards WHERE status = 'open' AND profile = ?
                   ORDER BY created_at ASC, id ASC LIMIT ?""",
                (want, limit),
            ).fetchall()
        elif status == "parked":
            rows = conn.execute(
                "SELECT * FROM cards WHERE status = 'parked' AND profile = ? "
                "ORDER BY created_at DESC LIMIT ?",
                (want, limit),
            ).fetchall()
        elif status in ("answered", "dismissed", "expired"):
            rows = conn.execute(
                "SELECT * FROM cards WHERE status = ? AND profile = ? "
                "ORDER BY answered_at DESC, created_at DESC LIMIT ?",
                (status, want, limit),
            ).fetchall()
        elif status == "closed":
            rows = conn.execute(
                "SELECT * FROM cards WHERE closed_at IS NOT NULL AND profile = ? "
                "ORDER BY closed_at DESC LIMIT ?",
                (want, limit),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM cards WHERE profile = ? ORDER BY created_at DESC LIMIT ?",
                (want, limit),
            ).fetchall()
        return [row_to_card(row) for row in rows]
    finally:
        if own:
            conn.close()


def summary(conn: sqlite3.Connection | None = None) -> dict[str, Any]:
    want = active_profile()
    own = conn is None
    conn = conn or connect()
    try:
        counts = {row["status"]: row["n"] for row in conn.execute(
            "SELECT status, COUNT(*) AS n FROM cards WHERE profile = ? GROUP BY status",
            (want,),
        )}
        today = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
        answered_today = conn.execute(
            "SELECT COUNT(*) FROM cards WHERE status='answered' AND answered_at >= ? "
            "AND profile = ?",
            (today, want),
        ).fetchone()[0]
        pending_delivery = conn.execute(
            "SELECT COUNT(*) FROM cards WHERE delivery_state IN ('pending','delivering') "
            "AND closed_at IS NULL AND profile = ?",
            (want,),
        ).fetchone()[0]
        failed_delivery = conn.execute(
            "SELECT COUNT(*) FROM cards WHERE delivery_state='failed' AND closed_at IS NULL "
            "AND profile = ?",
            (want,),
        ).fetchone()[0]
        undeliverable = conn.execute(
            "SELECT COUNT(*) FROM cards WHERE delivery_state='undeliverable' AND closed_at IS NULL "
            "AND profile = ?",
            (want,),
        ).fetchone()[0]
        admitted = conn.execute(
            "SELECT COUNT(*) FROM cards WHERE delivery_state='admitted' AND closed_at IS NULL "
            "AND profile = ?",
            (want,),
        ).fetchone()[0]
        rejected = conn.execute(
            "SELECT COUNT(*) FROM cards WHERE delivery_state='rejected' AND closed_at IS NULL "
            "AND profile = ?",
            (want,),
        ).fetchone()[0]
        unconfirmed = conn.execute(
            "SELECT COUNT(*) FROM cards WHERE delivery_state='unconfirmed' AND closed_at IS NULL "
            "AND profile = ?",
            (want,),
        ).fetchone()[0]
        closed = conn.execute(
            "SELECT COUNT(*) FROM cards WHERE closed_at IS NOT NULL AND profile = ?",
            (want,),
        ).fetchone()[0]
        notices_unread = conn.execute(
            "SELECT COUNT(*) FROM notices WHERE archived_at IS NULL AND read_at IS NULL "
            "AND profile = ?",
            (want,),
        ).fetchone()[0]
        return {
            "open": counts.get("open", 0),
            "parked": counts.get("parked", 0),
            "answered": counts.get("answered", 0),
            "answered_today": answered_today,
            "dismissed": counts.get("dismissed", 0),
            "expired": counts.get("expired", 0),
            "pending_delivery": pending_delivery,
            "failed_delivery": failed_delivery,
            "undeliverable_delivery": undeliverable,
            "admitted_delivery": admitted,
            "rejected_delivery": rejected,
            "unconfirmed_delivery": unconfirmed,
            "closed": closed,
            "notices_unread": notices_unread,
        }
    finally:
        if own:
            conn.close()


def answer_card(
    card_id: str,
    choice: str = "",
    text: str = "",
    via: str = "",
    allow_recovery: bool = False,
    allow_cross_profile: bool = False,
    conn: sqlite3.Connection | None = None,
) -> dict[str, Any]:
    """Answer one card; delivery needs the same profile and explicit consent.

    The answer is delivered back to the card's own session in the card's own
    profile. A card created for another profile lives in that profile's store
    and is answered there like any other card; a card of another profile found
    in this store is refused unless the caller passes ``allow_cross_profile``.
    A recovery run — a new, billable Hermes turn when the session has ended —
    starts only when the answer carried ``allow_recovery``, which is the user's
    decision and is accepted only from a user surface (``desktop`` or
    ``mobile``).
    """
    own = conn is None
    conn = conn or connect()
    try:
        choice = _clean(choice, MAX_OPTION_LABEL)
        text = _clean(text, MAX_ANSWER)
        if not choice and not text:
            raise ValidationError("answer needs a choice or free text")
        via_clean = _clean(via, 40)
        if allow_recovery and via_clean not in RECOVERY_CONSENT_SURFACES:
            raise ValidationError(
                "recovery consent is the user's decision, separate from the answer: it can "
                f"only come from a user surface ({' or '.join(RECOVERY_CONSENT_SURFACES)}), "
                f"not from an answer via '{via_clean}'"
            )
        answerer = active_profile()
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute("SELECT * FROM cards WHERE id = ?", (card_id,)).fetchone()
            if row is None:
                raise ValidationError(f"unknown card: {card_id}")
            card = row_to_card(row)
            if card["status"] == "answered":
                conn.execute("COMMIT")
                return card
            if card["status"] not in ("open", "parked"):
                raise ValidationError(f"card is {card['status']} and cannot be answered")
            labels = [item["label"] for item in card.get("options", [])]
            if choice and labels and choice.casefold() not in {label.casefold() for label in labels}:
                raise ValidationError("choice must match one of the card's options")
            cross = bool(card.get("profile")) and card.get("profile") != answerer
            if cross and not allow_cross_profile:
                raise ValidationError(
                    f"card belongs to profile '{card.get('profile')}', this is '{answerer}': "
                    "delivering an answer to another profile needs explicit consent "
                    "(allow_cross_profile)"
                )
            answer = text or choice
            delivery = "pending" if card.get("profile") and card.get("session_id") else "none"
            ts = now()
            conn.execute(
                """UPDATE cards SET status='answered', answer=?, answer_choice=?, answered_at=?,
                   answered_via=?, answered_profile=?, consent_recovery=?, consent_recovery_via=?,
                   consent_cross_profile=?,
                   delivery_state=?, delivery_attempts=0, delivery_error='',
                   next_attempt_at=?, updated_at=?, dedupe_key=NULL WHERE id=?""",
                (
                    answer,
                    choice,
                    ts,
                    via_clean,
                    answerer,
                    1 if allow_recovery else 0,
                    via_clean if allow_recovery else "",
                    1 if (cross and allow_cross_profile) else 0,
                    delivery,
                    ts if delivery == "pending" else None,
                    ts,
                    card_id,
                ),
            )
            _event(
                conn,
                card_id,
                "answered",
                f"{choice or ''}{' — ' if choice and text else ''}{text}"[:800],
            )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        return get_card(card_id, conn=conn) or {}
    finally:
        if own:
            conn.close()


def park_card(
    card_id: str, reason: str = "", conn: sqlite3.Connection | None = None
) -> dict[str, Any]:
    own = conn is None
    conn = conn or connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute("SELECT * FROM cards WHERE id = ?", (card_id,)).fetchone()
            if row is None:
                raise ValidationError(f"unknown card: {card_id}")
            if row["status"] == "open":
                conn.execute(
                    "UPDATE cards SET status='parked', updated_at=?, dedupe_key=NULL, delivery_state='none' WHERE id=?",
                    (now(), card_id),
                )
                _event(conn, card_id, "parked", _clean(reason, 500))
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        return get_card(card_id, conn=conn) or {}
    finally:
        if own:
            conn.close()


def dismiss_card(
    card_id: str, reason: str = "", status: str = "dismissed", conn: sqlite3.Connection | None = None
) -> dict[str, Any]:
    if status not in ("dismissed", "expired"):
        raise ValidationError("status must be dismissed or expired")
    own = conn is None
    conn = conn or connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute("SELECT status FROM cards WHERE id=?", (card_id,)).fetchone()
            if row is None:
                raise ValidationError(f"unknown card: {card_id}")
            if row["status"] not in ("open", "parked"):
                raise ValidationError(
                    f"card {card_id} is {row['status']}; only open or parked cards can be dismissed"
                )
            closed = conn.execute(
                "UPDATE cards SET status=?, updated_at=?, dedupe_key=NULL, delivery_state='none' WHERE id=? AND status IN ('open','parked')",
                (status, now(), card_id),
            )
            if closed.rowcount != 1:
                raise ValidationError(f"card {card_id} was not closed")
            _event(conn, card_id, status, _clean(reason, 500))
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        return get_card(card_id, conn=conn) or {}
    finally:
        if own:
            conn.close()


def close_card(
    card_id: str, reason: str, conn: sqlite3.Connection | None = None
) -> dict[str, Any]:
    """Close an answered card that no longer needs a delivery.

    ``dismiss`` only closes open or parked cards, so an answered card whose
    answer could never reach its session sat in the audit list
    ``delivery_undeliverable`` forever. Closing is an explicit decision, not a
    delivery outcome: the answer, ``answered_at``, ``delivery_state``,
    ``delivery_error`` and the whole ``card_events`` history stay exactly as
    they were, and only ``closed_at``/``close_reason`` change. A closed card is
    out of every queue — no ping, no claim, no audit list.
    """
    reason = _clean(reason, 500)
    if len(reason) < MIN_CLOSE_REASON:
        raise ValidationError(
            f"close needs a reason of at least {MIN_CLOSE_REASON} characters: why is this "
            "card closed without a delivery?"
        )
    own = conn is None
    conn = conn or connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute("SELECT * FROM cards WHERE id=?", (card_id,)).fetchone()
            if row is None:
                raise ValidationError(f"unknown card: {card_id}")
            card = row_to_card(row)
            if card.get("closed_at"):
                conn.execute("COMMIT")
                return card
            if card.get("status") != "answered":
                raise ValidationError(
                    f"card {card_id} is {card.get('status')}; only an answered card can be "
                    "closed (dismiss closes an open or parked card)"
                )
            if card.get("delivery_state") == "delivered":
                raise ValidationError(
                    f"card {card_id} was delivered to its session; there is nothing to close"
                )
            ts = now()
            conn.execute(
                "UPDATE cards SET closed_at=?, close_reason=?, next_attempt_at=NULL, "
                "updated_at=? WHERE id=?",
                (ts, reason, ts, card_id),
            )
            _event(conn, card_id, "closed", reason)
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        return get_card(card_id, conn=conn) or {}
    finally:
        if own:
            conn.close()


def validate_notice(payload: dict[str, Any]) -> dict[str, Any]:
    """A notice is a statement to the user, never a question and never a card."""
    title = _text(payload.get("title"), MAX_NOTICE_TITLE, "title")
    if len(title) < 4:
        raise ValidationError("title must say what happened, in at least 4 characters")
    if title.rstrip().endswith("?"):
        raise ValidationError(
            "a notice states an outcome; a question belongs in a card with options"
        )
    body = _text(payload.get("body"), MAX_NOTICE_BODY, "body")
    action = _text(payload.get("action"), MAX_NOTICE_ACTION, "action")
    source = _clean(payload.get("source"), MAX_NOTICE_SOURCE) or "agent"
    topic = _clean(payload.get("topic"), MAX_TOPIC)
    severity = _clean(payload.get("severity"), 20).lower() or "info"
    if severity not in NOTICE_SEVERITIES:
        raise ValidationError(
            f"severity must be one of {', '.join(NOTICE_SEVERITIES)}"
        )
    raw_facts = payload.get("facts") or []
    if isinstance(raw_facts, str):
        raw_facts = [raw_facts]
    if not isinstance(raw_facts, Iterable) or isinstance(raw_facts, (dict, bytes)):
        raise ValidationError("facts must be a list of strings")
    facts: list[str] = []
    for item in raw_facts:
        fact = _text(item, MAX_NOTICE_FACT, "fact")
        if fact:
            facts.append(fact)
    if len(facts) > MAX_NOTICE_FACTS:
        raise ValidationError(f"at most {MAX_NOTICE_FACTS} facts are allowed")
    profile, agent, _session, default_source = _context_default()
    return {
        "profile": _clean(payload.get("profile"), 80) or profile,
        "agent": _clean(payload.get("agent"), 80) or agent,
        "source": source if payload.get("source") else default_source,
        "topic": topic,
        "severity": severity,
        "title": title,
        "body": body,
        "facts": facts,
        "action": action,
        "dedupe_key": _clean(payload.get("dedupe_key"), 200) or None,
    }


def create_notice(
    payload: dict[str, Any], conn: sqlite3.Connection | None = None
) -> tuple[dict[str, Any], bool]:
    """Write one notice. Returns ``(notice, created)``.

    A repeated notice with the same dedupe key refreshes the existing row and
    makes it unread again, so a job that still sees the same condition does not
    stack identical rows in the notice list.
    """
    data = validate_notice(payload)
    own = conn is None
    conn = conn or connect()
    try:
        ts = now()
        conn.execute("BEGIN IMMEDIATE")
        try:
            if data["dedupe_key"]:
                existing = conn.execute(
                    "SELECT * FROM notices WHERE dedupe_key = ? AND archived_at IS NULL",
                    (data["dedupe_key"],),
                ).fetchone()
                if existing is not None:
                    conn.execute(
                        """UPDATE notices SET created_at=?, profile=?, agent=?, source=?,
                           topic=?, severity=?, title=?, body=?, facts_json=?, action=?,
                           read_at=NULL WHERE id=?""",
                        (
                            ts,
                            data["profile"],
                            data["agent"],
                            data["source"],
                            data["topic"],
                            data["severity"],
                            data["title"],
                            data["body"],
                            json.dumps(data["facts"], ensure_ascii=False),
                            data["action"],
                            existing["id"],
                        ),
                    )
                    conn.execute("COMMIT")
                    return row_to_notice(
                        conn.execute("SELECT * FROM notices WHERE id=?", (existing["id"],)).fetchone()
                    ), False
            notice_id = "n" + uuid.uuid4().hex[:12]
            conn.execute(
                """INSERT INTO notices(
                    id, created_at, profile, agent, source, topic, severity,
                    title, body, facts_json, action, dedupe_key
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    notice_id,
                    ts,
                    data["profile"],
                    data["agent"],
                    data["source"],
                    data["topic"],
                    data["severity"],
                    data["title"],
                    data["body"],
                    json.dumps(data["facts"], ensure_ascii=False),
                    data["action"],
                    data["dedupe_key"],
                ),
            )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        return row_to_notice(
            conn.execute("SELECT * FROM notices WHERE id=?", (notice_id,)).fetchone()
        ), True
    finally:
        if own:
            conn.close()


def row_to_notice(row: sqlite3.Row) -> dict[str, Any]:
    if row is None:
        return {}
    notice = dict(row)
    try:
        notice["facts"] = json.loads(notice.pop("facts_json") or "[]")
    except json.JSONDecodeError:
        notice["facts"] = []
    notice["age"] = age(notice.get("created_at"))
    notice["shown"] = iso(notice.get("created_at"))
    notice["unread"] = notice.get("read_at") is None and notice.get("archived_at") is None
    return notice


def get_notice(notice_id: str, conn: sqlite3.Connection | None = None) -> dict[str, Any] | None:
    own = conn is None
    conn = conn or connect()
    try:
        row = conn.execute("SELECT * FROM notices WHERE id = ?", (notice_id,)).fetchone()
        return row_to_notice(row) if row else None
    finally:
        if own:
            conn.close()


def list_notices(
    status: str = "unread",
    limit: int = 100,
    conn: sqlite3.Connection | None = None,
) -> list[dict[str, Any]]:
    own = conn is None
    conn = conn or connect()
    try:
        limit = max(1, min(500, int(limit)))
        want = active_profile()
        if status == "unread":
            rows = conn.execute(
                """SELECT * FROM notices WHERE archived_at IS NULL AND read_at IS NULL
                   AND profile = ? ORDER BY created_at DESC LIMIT ?""",
                (want, limit),
            ).fetchall()
        elif status == "archived":
            rows = conn.execute(
                "SELECT * FROM notices WHERE archived_at IS NOT NULL AND profile = ? "
                "ORDER BY created_at DESC LIMIT ?",
                (want, limit),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM notices WHERE archived_at IS NULL AND profile = ? "
                "ORDER BY created_at DESC LIMIT ?",
                (want, limit),
            ).fetchall()
        return [row_to_notice(row) for row in rows]
    finally:
        if own:
            conn.close()


def mark_notice_read(
    notice_id: str = "",
    all_notices: bool = False,
    conn: sqlite3.Connection | None = None,
) -> int:
    own = conn is None
    conn = conn or connect()
    try:
        ts = now()
        if all_notices:
            cur = conn.execute(
                "UPDATE notices SET read_at=? WHERE read_at IS NULL AND archived_at IS NULL "
                "AND profile=?",
                (ts, active_profile()),
            )
        else:
            if not notice_id:
                raise ValidationError("give a notice id or --all")
            cur = conn.execute(
                "UPDATE notices SET read_at=? WHERE id=? AND read_at IS NULL", (ts, notice_id)
            )
            if cur.rowcount == 0 and not get_notice(notice_id, conn=conn):
                raise ValidationError(f"unknown notice: {notice_id}")
        return int(cur.rowcount or 0)
    finally:
        if own:
            conn.close()


def archive_notice(notice_id: str, conn: sqlite3.Connection | None = None) -> dict[str, Any]:
    own = conn is None
    conn = conn or connect()
    try:
        ts = now()
        conn.execute(
            "UPDATE notices SET archived_at=?, read_at=COALESCE(read_at, ?), dedupe_key=NULL WHERE id=?",
            (ts, ts, notice_id),
        )
        notice = get_notice(notice_id, conn=conn)
        if not notice:
            raise ValidationError(f"unknown notice: {notice_id}")
        return notice
    finally:
        if own:
            conn.close()


def claim_deliveries(
    limit: int = 20,
    profile: str | None = None,
    conn: sqlite3.Connection | None = None,
) -> list[dict[str, Any]]:
    """Atomically claim one session's pending answers.

    The claim is scoped to the active profile: a worker never reaches a card
    that belongs to another profile unless the caller names that profile
    explicitly, and a named profile reads that profile's own store.
    """
    want = (profile or "").strip() or active_profile()
    own = conn is None
    conn = conn or connect(store_path(want))
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            ts = now()
            first = conn.execute(
                """SELECT profile, session_id FROM cards
                   WHERE delivery_state='pending' AND session_id != '' AND profile = ?
                     AND closed_at IS NULL
                     AND COALESCE(next_attempt_at, 0) <= ?
                   ORDER BY answered_at ASC LIMIT 1""",
                (want, ts),
            ).fetchone()
            if first is None:
                conn.execute("COMMIT")
                return []
            rows = conn.execute(
                """SELECT * FROM cards
                   WHERE delivery_state='pending' AND profile=? AND session_id=?
                     AND closed_at IS NULL
                     AND COALESCE(next_attempt_at, 0) <= ?
                   ORDER BY answered_at ASC LIMIT ?""",
                (first["profile"], first["session_id"], ts, max(1, min(50, limit))),
            ).fetchall()
            ids = [row["id"] for row in rows]
            placeholders = ",".join("?" for _ in ids)
            conn.execute(
                f"UPDATE cards SET delivery_state='delivering', last_delivery_at=? WHERE id IN ({placeholders})",
                (ts, *ids),
            )
            conn.execute("COMMIT")
            return [row_to_card(row) for row in rows]
        except Exception:
            conn.execute("ROLLBACK")
            raise
    finally:
        if own:
            conn.close()


def retry_delivery(card_id: str, conn: sqlite3.Connection | None = None) -> dict[str, Any]:
    """Put one answered card back into the delivery queue after a failure."""
    own = conn is None
    conn = conn or connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute("SELECT * FROM cards WHERE id=?", (card_id,)).fetchone()
            if row is None:
                raise ValidationError(f"unknown card: {card_id}")
            if row["status"] != "answered":
                raise ValidationError("only an answered card can be retried")
            if row["closed_at"]:
                raise ValidationError(
                    f"card {card_id} is closed; a closed card is not put back in the ping queue"
                )
            if not row["profile"] or not row["session_id"]:
                raise ValidationError("card has no profile or session to ping")
            if row["profile"] != active_profile():
                raise ValidationError(
                    f"card belongs to profile '{row['profile']}'; retry it from that profile"
                )
            conn.execute(
                """UPDATE cards SET delivery_state='pending', delivery_attempts=0,
                   delivery_error='', next_attempt_at=?, updated_at=? WHERE id=?""",
                (now(), now(), card_id),
            )
            _event(conn, card_id, "delivery_retry", "manual retry")
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        return get_card(card_id, conn=conn) or {}
    finally:
        if own:
            conn.close()


def defer_delivery(
    card_ids: list[str],
    seconds: int = 120,
    reason: str = "",
    conn: sqlite3.Connection | None = None,
) -> None:
    """Wait for a busy session without spending a delivery attempt."""
    own = conn is None
    conn = conn or connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            ts = now()
            until = ts + max(15, int(seconds))
            for card_id in card_ids:
                conn.execute(
                    """UPDATE cards SET delivery_state='pending', next_attempt_at=?, delivery_error=?, updated_at=?
                       WHERE id=? AND delivery_state IN ('pending','delivering')""",
                    (until, _clean(reason, 800), ts, card_id),
                )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    finally:
        if own:
            conn.close()


def mark_delivery(
    card_ids: list[str],
    ok: bool,
    detail: str = "",
    conn: sqlite3.Connection | None = None,
) -> None:
    own = conn is None
    conn = conn or connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            ts = now()
            for card_id in card_ids:
                row = conn.execute(
                    "SELECT delivery_attempts FROM cards WHERE id=?", (card_id,)
                ).fetchone()
                if row is None:
                    continue
                attempts = int(row["delivery_attempts"] or 0) + (0 if ok else 1)
                if ok:
                    conn.execute(
                        """UPDATE cards SET delivery_state='delivered', delivered_at=?, last_delivery_at=?,
                           delivery_attempts=?, delivery_error='', next_attempt_at=NULL, updated_at=? WHERE id=?""",
                        (ts, ts, attempts, ts, card_id),
                    )
                    _event(conn, card_id, "delivered", detail[:800])
                else:
                    final = attempts >= 5
                    backoff = min(3600, 60 * (2 ** max(0, attempts - 1)))
                    conn.execute(
                        """UPDATE cards SET delivery_state=?, delivery_attempts=?, delivery_error=?,
                           next_attempt_at=?, last_delivery_at=?, updated_at=? WHERE id=?""",
                        (
                            "failed" if final else "pending",
                            attempts,
                            _clean(detail, 800),
                            None if final else ts + backoff,
                            ts,
                            ts,
                            card_id,
                        ),
                    )
                    _event(conn, card_id, "delivery_failed", f"attempt {attempts}: {detail}"[:800])
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    finally:
        if own:
            conn.close()


def mark_undeliverable(
    card_ids: list[str],
    reason: str,
    conn: sqlite3.Connection | None = None,
) -> None:
    """Close delivery as terminal: the creating session is ended/read-only.

    An honest dead state instead of ``failed`` + spent attempts — the answer
    exists but the session cannot receive it, so no further attempts are made.
    A manual ``retry_delivery`` can still re-open it.
    """
    own = conn is None
    conn = conn or connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            ts = now()
            for card_id in card_ids:
                row = conn.execute(
                    "SELECT delivery_state FROM cards WHERE id=?", (card_id,)
                ).fetchone()
                if row is None or row["delivery_state"] == "delivered":
                    continue
                conn.execute(
                    """UPDATE cards SET delivery_state='undeliverable',
                       delivery_error=?, next_attempt_at=NULL, last_delivery_at=?, updated_at=?
                       WHERE id=?""",
                    (_clean(reason, 800), ts, ts, card_id),
                )
                _event(conn, card_id, "delivery_undeliverable", reason[:800])
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    finally:
        if own:
            conn.close()


#: How long a row may sit in ``delivering`` before it is considered abandoned.
#: The delivery child has 120 s, the recovery route 240 s, so 900 s means
#: the process is dead — not that it is slow.
STALE_DELIVERING_SECONDS = 900

#: Clock skew between the delivery process and state.db when an admission is
#: compared with the session's messages.
ADMISSION_CLOCK_SLACK = 5

#: How long a card may sit in ``admitted`` without the session showing a
#: usable assistant reply before the admission counts as lost. Without a limit
#: ``admitted`` was a silent black box: ack set ``next_attempt_at=NULL`` and
#: neither retry nor audit had a bucket for the state.
ADMISSION_CONFIRM_TIMEOUT = max(60, int(os.environ.get("MONO_FLOW_ADMISSION_TIMEOUT", "1800")))
#: Number of times a silent admission may be put back in the queue before the
#: card lands in ``unconfirmed`` (which audit counts) instead of retrying forever.
ADMISSION_MAX_RETRIES = max(0, int(os.environ.get("MONO_FLOW_ADMISSION_RETRIES", "2")))
#: The meta key that separates cards already in ``admitted`` when watching
#: began from new admissions. Older cards are never moved automatically —
#: they should only show in audit — because the owner may already have closed them.
ADMISSION_WATCH_KEY = "admission_watch_since"

#: An assistant reply that is only a rejection is not a delivery. A cron-owned
#: chat replies with an error message instead of running the prompt, and that
#: text must never count as a receipt.
REJECTION_MARKERS = (
    "belongs to a scheduled job",
    "only runs that job, so your message was not run",
    "this chat belongs to a scheduled job",
    "was not run. start a new chat",
)


def is_rejection_reply(text: str) -> bool:
    """Is the text a known rejection from a session that does not run the prompt?"""
    lowered = str(text or "").strip().casefold()
    return bool(lowered) and any(marker in lowered for marker in REJECTION_MARKERS)


def _state_db(profile: str) -> Path:
    return session_db_path(profile)


def mark_admission(
    card_ids: list[str],
    detail: str = "",
    conn: sqlite3.Connection | None = None,
) -> None:
    """Submit got an ack — but the turn is not yet provably run.

    ``prompt.submit`` with ``queued=True`` puts the answer behind a running turn.
    An ack therefore proves the session received the prompt, not that the agent
    read it. The card therefore stays in ``admitted`` until ``confirm_admissions``
    sees an assistant reply in the session; only then is it ``delivered``. A queued
    prompt cleared on a restart never leaves a false receipt.
    """
    own = conn is None
    conn = conn or connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            ts = now()
            for card_id in card_ids:
                row = conn.execute(
                    "SELECT delivery_state FROM cards WHERE id=?", (card_id,)
                ).fetchone()
                if row is None or row["delivery_state"] == "delivered":
                    continue
                conn.execute(
                    """UPDATE cards SET delivery_state='admitted', last_delivery_at=?,
                       delivery_error=?, next_attempt_at=NULL, updated_at=? WHERE id=?""",
                    (ts, _clean(detail, 800), ts, card_id),
                )
                _event(conn, card_id, "admitted", detail[:800] or "prompt.submit ack")
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    finally:
        if own:
            conn.close()


def mark_delivery_unknown(
    card_ids: list[str],
    reason: str,
    conn: sqlite3.Connection | None = None,
) -> None:
    """The outcome is unknown: the prompt may have reached the session before the connection died.

    A retry could therefore give a double answer. The card stays in ``unknown``
    without automatic attempts and shows in audit; ``retry_delivery`` exists for a
    deliberate manual attempt.
    """
    own = conn is None
    conn = conn or connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            ts = now()
            for card_id in card_ids:
                row = conn.execute(
                    "SELECT delivery_state FROM cards WHERE id=?", (card_id,)
                ).fetchone()
                if row is None or row["delivery_state"] in ("delivered", "admitted"):
                    continue
                conn.execute(
                    """UPDATE cards SET delivery_state='unknown', delivery_error=?,
                       next_attempt_at=NULL, last_delivery_at=?, updated_at=? WHERE id=?""",
                    (_clean(reason, 800), ts, ts, card_id),
                )
                _event(conn, card_id, "delivery_unknown", reason[:800])
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    finally:
        if own:
            conn.close()


def mark_rejected(
    card_ids: list[str],
    reason: str,
    conn: sqlite3.Connection | None = None,
) -> None:
    """The session refused to receive the answer; it is not delivered.

    A cron-owned chat replies with "this chat belongs to a scheduled job"
    instead of running the prompt. Previously that reply counted as a receipt
    because the row had ``role='assistant'``. Now the card becomes ``rejected`` with
    the reason kept, visible in audit, and can only be rerun by a human.
    """
    own = conn is None
    conn = conn or connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            ts = now()
            for card_id in card_ids:
                row = conn.execute(
                    "SELECT delivery_state, closed_at FROM cards WHERE id=?", (card_id,)
                ).fetchone()
                if row is None or row["closed_at"] or row["delivery_state"] == "delivered":
                    continue
                conn.execute(
                    """UPDATE cards SET delivery_state='rejected', delivery_error=?,
                       next_attempt_at=NULL, last_delivery_at=?, updated_at=? WHERE id=?""",
                    (_clean(reason, 800), ts, ts, card_id),
                )
                _event(conn, card_id, "delivery_rejected", reason[:800])
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    finally:
        if own:
            conn.close()


def mark_unconfirmed(
    card_ids: list[str],
    reason: str,
    conn: sqlite3.Connection | None = None,
) -> None:
    """The admission was never confirmed; a visible attention state.

    No automatic resend: the original prompt may have been queued and
    run later. The card stays here until a human chooses ``retry``.
    """
    own = conn is None
    conn = conn or connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            ts = now()
            for card_id in card_ids:
                row = conn.execute(
                    "SELECT delivery_state, closed_at FROM cards WHERE id=?", (card_id,)
                ).fetchone()
                if row is None or row["closed_at"]:
                    continue
                if row["delivery_state"] not in ("admitted", "pending", "delivering"):
                    continue
                conn.execute(
                    """UPDATE cards SET delivery_state='unconfirmed', delivery_error=?,
                       next_attempt_at=NULL, last_delivery_at=?, updated_at=? WHERE id=?""",
                    (_clean(reason, 800), ts, ts, card_id),
                )
                _event(conn, card_id, "delivery_unconfirmed", reason[:800])
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    finally:
        if own:
            conn.close()


def admission_watch_since(conn: sqlite3.Connection | None = None) -> float:
    """The moment watching silent admissions began, once and for all.

    Cards already in ``admitted`` before then belong to the owner's earlier decisions
    (many are closed with a reason) and must not be moved automatically by a new
    version. New admissions are watched from the same point, even across restarts.
    """
    own = conn is None
    conn = conn or connect()
    try:
        ts = now()
        conn.execute(
            "INSERT OR IGNORE INTO meta(key, value) VALUES(?, ?)",
            (ADMISSION_WATCH_KEY, str(ts)),
        )
        row = conn.execute(
            "SELECT value FROM meta WHERE key=?", (ADMISSION_WATCH_KEY,)
        ).fetchone()
        try:
            return float(row["value"]) if row is not None else ts
        except (TypeError, ValueError):
            return ts
    finally:
        if own:
            conn.close()


def confirm_admissions(
    conn: sqlite3.Connection | None = None,
    watch_since: float | None = None,
) -> list[str]:
    """``admitted`` → ``delivered`` only when the session shows a real answer.

    The proof is an assistant message **with text** written after the admission.
    An empty assistant message is a tool step, not an answer, and a
    known rejection ("this chat belongs to a scheduled job") is not a
    delivery: it moves the card to ``rejected`` with the reason kept.

    A card that stays in ``admitted`` without anything at all happening in
    the session is a silent loss channel. After ``ADMISSION_CONFIRM_TIMEOUT``
    seconds it returns to the queue with backoff, and after
    ``ADMISSION_MAX_RETRIES`` attempts it lands in ``unconfirmed`` which audit
    counts. ``watch_since`` protects cards already in ``admitted`` when
    watching began: they are never moved automatically, only shown in audit.
    """
    own = conn is None
    conn = conn or connect()
    watch = 0.0 if watch_since is None else float(watch_since)
    now_ts = now()
    delivered: list[str] = []
    rejected: list[tuple[str, str]] = []
    retried: list[tuple[str, int]] = []
    unconfirmed: list[tuple[str, str]] = []
    try:
        rows = conn.execute(
            """SELECT id, profile, session_id, last_delivery_at, delivery_attempts,
                      COALESCE(NULLIF(delivery_target, ''), session_id) AS effective_session
               FROM cards WHERE delivery_state='admitted' AND closed_at IS NULL"""
        ).fetchall()
        by_profile: dict[str, list[sqlite3.Row]] = {}
        for row in rows:
            if row["profile"] and row["effective_session"]:
                by_profile.setdefault(row["profile"], []).append(row)
        for profile, group in by_profile.items():
            db = _state_db(profile)
            if not db.is_file():
                continue
            try:
                sessions = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=2.0)
            except sqlite3.Error:
                continue
            try:
                columns = {row[1] for row in sessions.execute("PRAGMA table_info(messages)")}
                text_expr = "COALESCE(content, '')" if "content" in columns else "''"
                active_clause = " AND COALESCE(active, 1)=1" if "active" in columns else ""
                for row in group:
                    since = float(row["last_delivery_at"] or 0) - ADMISSION_CLOCK_SLACK
                    history = sessions.execute(
                        f"""SELECT {text_expr}, timestamp FROM messages
                            WHERE session_id=? AND role='assistant' AND timestamp>=?
                            {active_clause} ORDER BY timestamp DESC LIMIT 20""",
                        (row["effective_session"], since),
                    ).fetchall()
                    reply = None
                    refusal = None
                    for content, _ts in history:
                        text = str(content or "").strip()
                        if not text:
                            continue
                        if is_rejection_reply(text):
                            refusal = refusal or text
                        else:
                            reply = text
                            break
                    if reply is not None:
                        delivered.append(row["id"])
                        continue
                    if refusal is not None:
                        rejected.append((row["id"], refusal))
                        continue
                    admitted_at = float(row["last_delivery_at"] or 0)
                    if admitted_at < watch:
                        continue
                    if now_ts - admitted_at < ADMISSION_CONFIRM_TIMEOUT:
                        continue
                    activity = sessions.execute(
                        f"""SELECT MAX(timestamp) FROM messages
                            WHERE session_id=? AND timestamp>=?{active_clause}""",
                        (row["effective_session"], since),
                    ).fetchone()
                    last_activity = (
                        float(activity[0]) if activity and activity[0] is not None else None
                    )
                    attempts = int(row["delivery_attempts"] or 0) + 1
                    if last_activity is None:
                        if attempts > ADMISSION_MAX_RETRIES:
                            unconfirmed.append(
                                (row["id"], "the admission was never confirmed by the session")
                            )
                        else:
                            retried.append((row["id"], attempts))
                    elif now_ts - last_activity > ADMISSION_CONFIRM_TIMEOUT * 2:
                        unconfirmed.append(
                            (row["id"], "the session showed activity but never an answer")
                        )
            except sqlite3.Error:
                continue
            finally:
                sessions.close()
        if delivered or rejected or retried or unconfirmed:
            ts = now()
            conn.execute("BEGIN IMMEDIATE")
            try:
                for card_id in delivered:
                    conn.execute(
                        """UPDATE cards SET delivery_state='delivered', delivered_at=?,
                           delivery_error='', next_attempt_at=NULL, updated_at=?
                           WHERE id=? AND delivery_state='admitted'""",
                        (ts, ts, card_id),
                    )
                    _event(conn, card_id, "delivered", "assistant reply seen in session")
                for card_id, refusal in rejected:
                    conn.execute(
                        """UPDATE cards SET delivery_state='rejected', delivery_error=?,
                           next_attempt_at=NULL, last_delivery_at=?, updated_at=?
                           WHERE id=? AND delivery_state='admitted'""",
                        (
                            _clean(f"the session rejected the answer: {refusal}", 800),
                            ts,
                            ts,
                            card_id,
                        ),
                    )
                    _event(
                        conn,
                        card_id,
                        "delivery_rejected",
                        f"the session rejected the answer: {refusal}"[:800],
                    )
                for card_id, attempts in retried:
                    backoff = min(3600, 60 * (2 ** max(0, attempts - 1)))
                    conn.execute(
                        """UPDATE cards SET delivery_state='pending', delivery_attempts=?,
                           delivery_error=?, next_attempt_at=?, last_delivery_at=?, updated_at=?
                           WHERE id=? AND delivery_state='admitted'""",
                        (
                            attempts,
                            f"no confirmation after {ADMISSION_CONFIRM_TIMEOUT}s; "
                            "put back in the queue",
                            ts + backoff,
                            ts,
                            ts,
                            card_id,
                        ),
                    )
                    _event(
                        conn,
                        card_id,
                        "admission_timeout",
                        f"attempt {attempts}: no confirmation after {ADMISSION_CONFIRM_TIMEOUT}s",
                    )
                for card_id, reason in unconfirmed:
                    conn.execute(
                        """UPDATE cards SET delivery_state='unconfirmed', delivery_attempts=?,
                           delivery_error=?, next_attempt_at=NULL, last_delivery_at=?, updated_at=?
                           WHERE id=? AND delivery_state='admitted'""",
                        (
                            int(
                                conn.execute(
                                    "SELECT delivery_attempts FROM cards WHERE id=?", (card_id,)
                                ).fetchone()[0]
                                or 0
                            )
                            + 1,
                            _clean(reason, 800),
                            ts,
                            ts,
                            card_id,
                        ),
                    )
                    _event(conn, card_id, "delivery_unconfirmed", reason[:800])
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
        return delivered
    finally:
        if own:
            conn.close()



def reap_stale_deliveries(
    max_age: int = STALE_DELIVERING_SECONDS,
    conn: sqlite3.Connection | None = None,
) -> list[str]:
    """Put back cards stuck in ``delivering`` after a crashed delivery.

    Nothing restored that row before: a child that died mid-delivery left the
    card undetermined forever.
    """
    own = conn is None
    conn = conn or connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            ts = now()
            cutoff = ts - max(60, int(max_age))
            rows = conn.execute(
                """SELECT id FROM cards WHERE delivery_state='delivering'
                   AND COALESCE(last_delivery_at, 0) < ?""",
                (cutoff,),
            ).fetchall()
            ids = [row["id"] for row in rows]
            for card_id in ids:
                operator_row = conn.execute(
                    "SELECT consent_recovery_via FROM cards WHERE id = ?", (card_id,)
                ).fetchone()
                if operator_row is not None and (operator_row["consent_recovery_via"] or "") == "operator":
                    # Operator consent covers that one run only. A crashed or
                    # interrupted manual recovery is put back as undeliverable
                    # with the consent reverted, so nothing auto-spends a new
                    # turn without a fresh user decision.
                    conn.execute(
                        """UPDATE cards SET delivery_state='undeliverable',
                           consent_recovery=0, consent_recovery_via='', next_attempt_at=NULL,
                           delivery_error='the interrupted operator recovery lost its claim; consent reverted and a new run needs fresh consent',
                           updated_at=? WHERE id=?""",
                        (ts, card_id),
                    )
                    _event(
                        conn,
                        card_id,
                        "delivery_reaped",
                        f"operator recovery stale after {max_age}s; consent reverted",
                    )
                    continue
                conn.execute(
                    """UPDATE cards SET delivery_state='pending', next_attempt_at=?,
                       delivery_error='the delivery was interrupted before it was acknowledged',
                       updated_at=? WHERE id=?""",
                    (ts, ts, card_id),
                )
                _event(conn, card_id, "delivery_reaped", f"stale after {max_age}s")
            conn.execute("COMMIT")
            return ids
        except Exception:
            conn.execute("ROLLBACK")
            raise
    finally:
        if own:
            conn.close()


def flow(
    answered_limit: int = 20, conn: sqlite3.Connection | None = None
) -> dict[str, Any]:
    own = conn is None
    conn = conn or connect()
    try:
        return {
            "generated": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "open": list_cards("open", 200, conn=conn),
            "parked": list_cards("parked", 50, conn=conn),
            "answered": list_cards("answered", answered_limit, conn=conn),
            "notices": list_notices("unread", 100, conn=conn),
            "notices_read": list_notices("all", 25, conn=conn),
            "counts": summary(conn=conn),
        }
    finally:
        if own:
            conn.close()


def audit(conn: sqlite3.Connection | None = None) -> dict[str, Any]:
    """Read-only health report used by the daily wf-mono-flow job and the CLI."""
    own = conn is None
    conn = conn or connect()
    try:
        # The audit must not hide an item behind a page limit: its lists are the
        # operator's view, and a count that disagrees with the list below it
        # sends the reader looking for a card that is not shown.
        cards = [
            row_to_card(row)
            for row in conn.execute(
                "SELECT * FROM cards WHERE profile = ? AND "
                "(status IN ('open','parked','answered') OR delivery_state != 'none') "
                "ORDER BY created_at DESC",
                (active_profile(),),
            ).fetchall()
        ]
        open_cards = [c for c in cards if c["status"] == "open"]
        by_question: dict[str, list[dict[str, Any]]] = {}
        for card in open_cards:
            key = _normalize_question(card["question"])
            by_question.setdefault(key, []).append(card)
        duplicates = [
            {
                "question": group[0]["question"],
                "cards": [
                    {"id": c["id"], "agent": c["agent"], "age": c["age"], "topic": c["topic"]}
                    for c in group
                ],
            }
            for group in by_question.values()
            if len(group) > 1
        ]
        stale = [
            {"id": c["id"], "question": c["question"], "agent": c["agent"], "age": c["age"]}
            for c in open_cards
            if (now() - float(c["created_at"])) > 7 * 86400
        ]
        missing_session = [
            {"id": c["id"], "question": c["question"], "agent": c["agent"]}
            for c in open_cards
            if not c.get("session_id") or not c.get("profile")
        ]
        failed = [
            {
                "id": c["id"],
                "question": c["question"],
                "agent": c["agent"],
                "attempts": c["delivery_attempts"],
                "error": c["delivery_error"],
            }
            for c in cards
            if c["delivery_state"] == "failed" and not c.get("closed")
        ]
        undeliverable = [
            {
                "id": c["id"],
                "question": c["question"],
                "agent": c["agent"],
                "attempts": c["delivery_attempts"],
                "error": c["delivery_error"],
            }
            for c in cards
            if c["delivery_state"] == "undeliverable" and not c.get("closed")
        ]
        pending = [
            {"id": c["id"], "agent": c["agent"], "state": c["delivery_state"]}
            for c in cards
            if c["delivery_state"] in ("pending", "delivering") and not c.get("closed")
        ]
        unknown = [
            {
                "id": c["id"],
                "question": c["question"],
                "agent": c["agent"],
                "error": c["delivery_error"],
            }
            for c in cards
            if c["delivery_state"] == "unknown" and not c.get("closed")
        ]
        # ``admitted`` used to be a state without a bucket in audit: a card could
        # sit there forever without any list showing it. Now every
        # unconfirmed admission is visible, with age and latest attempt.
        admitted = [
            {
                "id": c["id"],
                "question": c["question"],
                "agent": c["agent"],
                "attempts": c["delivery_attempts"],
                "since": iso(c.get("last_delivery_at")),
                "error": c["delivery_error"],
            }
            for c in cards
            if c["delivery_state"] == "admitted" and not c.get("closed")
        ]
        # A rejection is its own visible outcome: the session never ran
        # the answer, so the card must never look delivered.
        rejected = [
            {
                "id": c["id"],
                "question": c["question"],
                "agent": c["agent"],
                "error": c["delivery_error"],
            }
            for c in cards
            if c["delivery_state"] == "rejected" and not c.get("closed")
        ]
        unconfirmed = [
            {
                "id": c["id"],
                "question": c["question"],
                "agent": c["agent"],
                "attempts": c["delivery_attempts"],
                "error": c["delivery_error"],
            }
            for c in cards
            if c["delivery_state"] == "unconfirmed" and not c.get("closed")
        ]
        # Cards the owner already closed without delivery. They are not a live
        # queue, but they must not disappear from the operator's view either: this is
        # where the 57 cards in admitted/pending sat when this version was written.
        closed_without_delivery = [
            {
                "id": c["id"],
                "question": c["question"],
                "agent": c["agent"],
                "state": c["delivery_state"],
                "reason": c.get("close_reason", ""),
                "closed": c.get("closed_shown", ""),
            }
            for c in cards
            if c.get("closed") and c["delivery_state"] != "delivered"
        ]
        # Answered cards that were never queued do not show in any other list. Without
        # a session they can never be pinged, and then it should say here, not vanish.
        never_queued = [
            {
                "id": c["id"],
                "question": c["question"],
                "agent": c["agent"],
                "reason": "no session" if not c.get("session_id") else "never queued",
            }
            for c in cards
            if c["status"] == "answered"
            and c["delivery_state"] == "none"
            and not c.get("closed")
        ]
        overdue = [
            {"id": c["id"], "agent": c["agent"], "state": c["delivery_state"]}
            for c in cards
            if c["delivery_state"] in ("pending", "delivering")
            and not c.get("closed")
            and float(c.get("next_attempt_at") or 0) < now() - STALE_DELIVERING_SECONDS
        ]
        # ``ok`` means "nothing needs a human", not "there are no cards".
        # An undelivered or unknown delivery is always attention: it is
        # an answer the user or an agent gave that nobody has read.
        attention = {
            "duplicates": len(duplicates),
            "stale_open": len(stale),
            "missing_session": len(missing_session),
            "delivery_failed": len(failed),
            "delivery_undeliverable": len(undeliverable),
            "delivery_unknown": len(unknown),
            "delivery_admitted": len(admitted),
            "delivery_rejected": len(rejected),
            "delivery_unconfirmed": len(unconfirmed),
            "delivery_never_queued": len(never_queued),
            "delivery_overdue": len(overdue),
        }
        return {
            "generated": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "counts": summary(conn=conn),
            "duplicates": duplicates,
            "stale_open": stale,
            "missing_session": missing_session,
            "delivery_failed": failed,
            "delivery_undeliverable": undeliverable,
            "delivery_pending": pending,
            "delivery_unknown": unknown,
            "delivery_admitted": admitted,
            "delivery_rejected": rejected,
            "delivery_unconfirmed": unconfirmed,
            "delivery_never_queued": never_queued,
            "delivery_overdue": overdue,
            "closed_without_delivery": closed_without_delivery,
            "attention": attention,
            "ok": not any(attention.values()),
        }
    finally:
        if own:
            conn.close()


def heartbeat(conn: sqlite3.Connection | None = None) -> None:
    own = conn is None
    conn = conn or connect()
    try:
        conn.execute(
            "INSERT INTO meta(key, value) VALUES('last_heartbeat', ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (str(now()),),
        )
    finally:
        if own:
            conn.close()
