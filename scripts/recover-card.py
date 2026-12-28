#!/usr/bin/env python3
"""Recover one answered mono-flow card in a fresh session.

The dashboard recovers read-only deliveries automatically. This operator tool
does the same for a card that is already marked undeliverable, for example the
cards that were stranded before 0.3.0.

    python3 scripts/recover-card.py --card c4f93a60b2a45 --dry-run
    python3 scripts/recover-card.py --card c4f93a60b2a45
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import sqlite3
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
_LIB = HERE.parent / "lib"
if str(_LIB) not in sys.path:
    sys.path.insert(0, str(_LIB))

import mono_flow_core as core  # noqa: E402
DEFAULT_DB = None


def _load_deliver_ws():
    spec = importlib.util.spec_from_file_location("deliver_ws", HERE / "deliver_ws.py")
    if not spec or not spec.loader:
        raise RuntimeError("cannot load deliver_ws.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _prompt(row: sqlite3.Row) -> str:
    options = json.loads(row["options_json"] or "[]")
    lines = [
        "[mono-flow] The user has answered in the flow. This is a real answer, not a reminder.",
        "Continue the work the question covered and carry out the next step. Do not just reply that you received the answer.",
        "",
        f"Card {row['id']} · {row['topic'] or 'general'}",
        f"Question: {row['question']}",
    ]
    if row["context"]:
        lines.append(f"Background: {row['context'][:2500]}")
    if options:
        lines.append("Options:")
        for option in options:
            label = str(option.get("label") or "").strip()
            if not label:
                continue
            mark = " [recommended]" if label == row["recommended"] else ""
            lines.append(f"- {label}{mark}")
    if row["recommended"]:
        lines.append(f"Recommended: {row['recommended']}")
    if row["answer_choice"]:
        lines.append(f"Selected option: {row['answer_choice']}")
    if row["answer"] and row["answer"] != row["answer_choice"]:
        if not row["answer_choice"]:
            lines.append("The user's free text is the binding answer and takes precedence over the recommendation above.")
        lines.append(f"Free-text answer: {row['answer']}")
    lines.append(
        "Status: the card is answered and closed in mono-flow. Do not create a new card for the same question."
    )
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--card", required=True, help="card id")
    parser.add_argument("--db", default=os.environ.get("MONO_FLOW_DB", ""),
                        help="store path; default is the active profile's store")
    parser.add_argument("--dry-run", action="store_true", help="print the prompt only")
    parser.add_argument("--no-update", action="store_true", help="do not mark the card delivered")
    parser.add_argument("--notify", action="store_true", help="send the result to MONO_FLOW_NOTIFY_CHANNEL")
    args = parser.parse_args()

    db = Path(args.db) if args.db else core.db_path()
    if not db.is_file():
        print(f"no store: {db}", file=sys.stderr)
        return 2
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5.0)
    conn.row_factory = sqlite3.Row
    row = conn.execute("SELECT * FROM cards WHERE id=?", (args.card,)).fetchone()
    conn.close()
    if not row:
        print(f"no card: {args.card}", file=sys.stderr)
        return 2
    if row["status"] != "answered":
        print(f"card is {row['status']}, not answered", file=sys.stderr)
        return 2

    prompt = _prompt(row)
    if args.dry_run:
        print(prompt)
        return 0

    deliver = _load_deliver_ws()
    print(f"recovering {row['id']} profile={row['profile']} session={row['session_id']}", flush=True)
    rc, output = deliver._recover(row["profile"], row["session_id"], prompt)
    print(f"rc={rc}", flush=True)
    print(output, flush=True)

    if rc == 0 and not args.no_update:
        now = time.time()
        detail = f"Recovered in a new session: {output[-700:]}".strip()
        write = sqlite3.connect(db, timeout=10.0)
        write.execute(
            "UPDATE cards SET delivery_state='delivered', delivery_error=?, delivered_at=?, "
            "last_delivery_at=?, next_attempt_at=NULL, updated_at=? WHERE id=?",
            (detail, now, now, now, row["id"]),
        )
        write.execute(
            "INSERT INTO card_events(card_id, ts, kind, detail) VALUES(?,?,?,?)",
            (row["id"], now, "delivery_recovered", detail),
        )
        write.commit()
        write.close()
        print(f"marked {row['id']} delivered", flush=True)

    if args.notify:
        text = (
            f"mono-flow: card {row['id']} recovered"
            if rc == 0
            else f"mono-flow: recovery failed for {row['id']}"
        )
        deliver._notify(text)

    return rc


if __name__ == "__main__":
    sys.exit(main())
