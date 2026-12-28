#!/usr/bin/env python3
"""Recover one answered mono-flow card in a fresh session.

The dashboard recovers read-only deliveries automatically. This operator tool
does the same for a card that is already marked undeliverable, for example the
cards that were stranded before 0.3.0.

    python3 scripts/recover-card.py --card c4f93a60b2a45 --dry-run
    python3 scripts/recover-card.py --card c4f93a60b2a45 --consent-recovery

--consent-recovery is required for a real run: a recovery is a new, billable
Hermes turn. It is given by the operator after the user explicitly consented
to a recovery run; the card's answer text is never treated as consent.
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
    parser.add_argument(
        "--consent-recovery",
        action="store_true",
        help="required: the user has explicitly consented to this new, billable recovery run. "
        "Text in the card's answer is never consent.",
    )
    args = parser.parse_args()

    db = Path(args.db) if args.db else core.db_path()
    if not db.is_file():
        print(f"no store: {db}", file=sys.stderr)
        return 2

    eligible = ("failed", "undeliverable", "unknown", "unconfirmed", "rejected")
    # A read-only look first: a dry run or a refusal must not touch the store.
    ro = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5.0)
    ro.row_factory = sqlite3.Row
    try:
        row = ro.execute("SELECT * FROM cards WHERE id=?", (args.card,)).fetchone()
    finally:
        ro.close()
    if not row:
        print(f"no card: {args.card}", file=sys.stderr)
        return 2
    keys = set(row.keys())
    if row["status"] != "answered":
        print(f"card is {row['status']}, not answered", file=sys.stderr)
        return 2
    if "closed_at" in keys and row["closed_at"]:
        print(
            "card is closed: a closed card is out of every queue and is not recovered",
            file=sys.stderr,
        )
        return 2
    if not (row["session_id"] or ""):
        print("card is unbound (no session): there is no session to recover", file=sys.stderr)
        return 2
    if row["delivery_state"] not in eligible:
        print(
            f"card delivery_state is {row['delivery_state']}: only a card whose delivery "
            f"has failed ({', '.join(eligible)}) can be recovered; the queue owns pending "
            "cards and a delivered card is done",
            file=sys.stderr,
        )
        return 2

    prompt = _prompt(row)
    if args.dry_run:
        print(prompt)
        return 0

    if not args.consent_recovery:
        print(
            "refusing: a recovery run is a new, billable Hermes turn and needs the "
            "user's explicit consent. The card's answer text is not consent. Pass "
            "--consent-recovery only when the user has said yes to a recovery run.",
            file=sys.stderr,
        )
        return 2

    # core.connect runs the store migrations, so a store written by an older
    # version gets the consent columns before this tool writes them.
    conn = core.connect(db)
    previous_state = row["delivery_state"]
    previous_consent = int(row["consent_recovery"] or 0) if "consent_recovery" in keys else 0
    previous_via = (row["consent_recovery_via"] or "") if "consent_recovery_via" in keys else ""
    restored = False

    def _restore(detail: str, kind: str) -> None:
        nonlocal restored
        now_ts = time.time()
        cur = conn.execute(
            "UPDATE cards SET delivery_state=?, delivery_error=?, consent_recovery=?, "
            "consent_recovery_via=?, next_attempt_at=NULL, updated_at=? "
            "WHERE id=? AND delivery_state='delivering'",
            (previous_state, detail, previous_consent, previous_via, now_ts, row["id"]),
        )
        if cur.rowcount:
            conn.execute(
                "INSERT INTO card_events(card_id, ts, kind, detail) VALUES(?,?,?,?)",
                (row["id"], now_ts, kind, detail),
            )
        conn.commit()
        restored = True

    try:
        now = time.time()
        conn.execute("BEGIN IMMEDIATE")
        try:
            claimed = conn.execute(
                "UPDATE cards SET delivery_state='delivering', "
                "delivery_attempts=delivery_attempts+1, last_delivery_at=?, "
                "next_attempt_at=NULL, consent_recovery=1, consent_recovery_via='operator', "
                "updated_at=? WHERE id=? AND status='answered' AND closed_at IS NULL "
                "AND session_id != '' AND delivery_state IN "
                "('failed','undeliverable','unknown','unconfirmed','rejected')",
                (now, now, row["id"]),
            )
            if claimed.rowcount != 1:
                conn.execute("ROLLBACK")
                print(
                    "refusing: the card changed state and is not eligible for a manual "
                    "recovery now",
                    file=sys.stderr,
                )
                return 2
            conn.execute(
                "INSERT INTO card_events(card_id, ts, kind, detail) VALUES(?,?,?,?)",
                (row["id"], now, "recovery_consent", "operator attested the user's explicit consent"),
            )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise

        deliver = _load_deliver_ws()
        print(
            f"recovering {row['id']} profile={row['profile']} session={row['session_id']}",
            flush=True,
        )
        try:
            rc, output = deliver._recover(row["profile"], row["session_id"], prompt)
        except Exception as exc:  # noqa: BLE001
            rc, output = 1, f"recovery raised: {exc}"
        print(f"rc={rc}", flush=True)
        print(output, flush=True)

        if rc == 0 and not args.no_update:
            now = time.time()
            detail = f"Recovered in a new session: {output[-700:]}".strip()
            cur = conn.execute(
                "UPDATE cards SET delivery_state='delivered', delivery_error=?, "
                "delivered_at=?, last_delivery_at=?, next_attempt_at=NULL, updated_at=? "
                "WHERE id=? AND delivery_state='delivering'",
                (detail, now, now, now, row["id"]),
            )
            if cur.rowcount == 1:
                conn.execute(
                    "INSERT INTO card_events(card_id, ts, kind, detail) VALUES(?,?,?,?)",
                    (row["id"], now, "delivery_recovered", detail),
                )
                conn.commit()
                print(f"marked {row['id']} delivered", flush=True)
            else:
                restored = True
                conn.commit()
                print(
                    f"warning: {row['id']} was no longer in the operator claim when the run "
                    "finished; the card was not marked delivered",
                    file=sys.stderr,
                )
        elif rc == 0:
            _restore(
                "Recovery produced a result but --no-update kept the card open: "
                + output[-500:],
                "recovery_no_update",
            )
        else:
            _restore(f"Recovery failed (rc={rc}): {output[-500:]}", "recovery_failed")

        if args.notify:
            text = (
                f"mono-flow: card {row['id']} recovered"
                if rc == 0
                else f"mono-flow: recovery failed for {row['id']}"
            )
            deliver._notify(text, row["profile"] or "")

        return rc
    except Exception:
        if not restored:
            try:
                _restore(
                    "operator recovery errored before it finished; consent reverted",
                    "recovery_failed",
                )
            except Exception:
                pass
        raise
    finally:
        conn.close()

if __name__ == "__main__":
    sys.exit(main())
