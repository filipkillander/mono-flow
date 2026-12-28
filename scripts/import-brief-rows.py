#!/usr/bin/env python3
"""One-way import of the retired Brief page's decision rows.

Reads ``brief_rows.jsonl`` read-only and writes through the mono-flow core.
Idempotent: the original row id becomes ``brief:<id>`` as the dedupe key.

    python3 scripts/import-brief-rows.py --dry-run
    python3 scripts/import-brief-rows.py
"""

from __future__ import annotations

import argparse
import json
import sys
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))

import mono_flow_core as core  # noqa: E402

_PROVIDED_ROOT = Path(os.environ.get("MONO_FLOW_ROOT") or (Path.home() / ".hermes")).expanduser()
DEFAULT_SOURCE = _PROVIDED_ROOT / "brief" / "brief_rows.jsonl"
PROFILES_ROOT = Path(
    os.environ.get("MONO_FLOW_PROFILES_ROOT") or (_PROVIDED_ROOT / "profiles")
).expanduser()
DEFAULT_PROFILE = "default"


def known_profiles() -> set[str]:
    """The default profile plus every profile directory that exists on this host."""
    names = {DEFAULT_PROFILE}
    try:
        for entry in PROFILES_ROOT.iterdir():
            if entry.is_dir() and not entry.name.startswith("."):
                names.add(entry.name)
    except OSError:
        pass
    return names


def load_rows(path: Path) -> list[dict]:
    rows = []
    with path.open(encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return rows


def existing_keys(conn) -> set[str]:
    return {
        str(row["dedupe_key"])
        for row in conn.execute(
            "SELECT dedupe_key FROM cards WHERE dedupe_key LIKE 'brief:%'"
        ).fetchall()
    }


def payload_for(row: dict, known: set[str] | None = None) -> dict:
    options = [str(item).strip() for item in (row.get("options") or []) if str(item).strip()]
    known = known_profiles() if known is None else known
    source = str(row.get("source") or DEFAULT_PROFILE)
    profile = source if source in known else DEFAULT_PROFILE
    recommended = options[0] if len(options) >= 2 else ""
    reason = (
        "Imported from the Brief page. The original had no recommendation; "
        "the first option is preselected so the card is complete."
        if recommended
        else ""
    )
    single_reason = (
        ""
        if recommended
        else f"Imported from the Brief page: the question had {len(options)} options."
    )
    priority = row.get("priority")
    try:
        priority = max(0, min(3, int(priority)))
    except (TypeError, ValueError):
        priority = 1
    return {
        "question": str(row.get("text") or "").strip(),
        "options": options,
        "recommended": recommended,
        "recommendation_reason": reason,
        "single_reason": single_reason,
        "topic": str(row.get("topic") or "Brief-import").strip(),
        "context": f"Imported from the Brief page {row.get('shown') or ''} · source {source}.",
        "agent": source,
        "profile": profile,
        "session_id": "",
        "source": "brief-import",
        "priority": priority,
        "dedupe_key": f"brief:{row.get('id')}",
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--source", type=Path, default=DEFAULT_SOURCE)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    rows = load_rows(args.source)
    decisions = [
        row
        for row in rows
        if row.get("kind") == "decision" and not row.get("cleared_at")
    ]
    conn = core.connect()
    seen = existing_keys(conn)
    counts = {"open": 0, "answered": 0, "parked": 0, "skipped": 0, "failed": 0}
    try:
        for row in decisions:
            key = f"brief:{row.get('id')}"
            if key in seen:
                counts["skipped"] += 1
                continue
            payload = payload_for(row)
            if not payload["question"]:
                counts["failed"] += 1
                continue
            if args.dry_run:
                state = "parked" if row.get("parked") else ("answered" if row.get("answer") else "open")
                counts[state] += 1
                continue
            try:
                card, _ = core.create_card(payload, conn=conn)
            except core.ValidationError as exc:
                print(f"skip {row.get('id')}: {exc}", file=sys.stderr)
                counts["failed"] += 1
                continue
            ts = float(row.get("ts") or 0) or core.now()
            # The original row has no session. create_card inherits the caller's
            # session, so clear it before an answer can become a delivery.
            conn.execute(
                "UPDATE cards SET session_id='', session_unbound=1, delivery_state='none' "
                "WHERE id=?",
                (card["id"],),
            )
            if row.get("parked"):
                core.park_card(card["id"], "Imported parked from the Brief page.", conn=conn)
                counts["parked"] += 1
            elif row.get("answer"):
                answer = row["answer"] if isinstance(row["answer"], dict) else {}
                choice = str(answer.get("choice") or "").strip()
                text = str(answer.get("text") or "").strip()
                try:
                    core.answer_card(
                        card["id"], choice=choice, text=text or (choice if not choice else ""),
                        via="brief-import", conn=conn,
                    )
                except core.ValidationError:
                    core.answer_card(
                        card["id"], choice="", text=text or choice or "Answered in the Brief page.",
                        via="brief-import", conn=conn,
                    )
                answered_at = float(answer.get("answered_at") or ts)
                conn.execute(
                    "UPDATE cards SET answered_at=? WHERE id=?", (answered_at, card["id"])
                )
                counts["answered"] += 1
            else:
                counts["open"] += 1
            conn.execute(
                "UPDATE cards SET created_at=?, updated_at=? WHERE id=?", (ts, ts, card["id"])
            )
        conn.commit()
    finally:
        conn.close()
    print(json.dumps({"source": str(args.source), "decisions": len(decisions), **counts}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
