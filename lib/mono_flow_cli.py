#!/usr/bin/env python3
"""mono-flow CLI — the way an agent posts to the user's flow.

Examples
--------
Post a decision from the current Hermes session:

    mono-flow post \
      --question "Should I publish the re-cut now?" \
      --option "Publish now" --option "Wait until Friday" \
      --recommend "Publish now" \
      --why "The file is already reviewed and Friday clashes with the release." \
      --topic "release-plan" --priority 2

Ask for a permission with one obvious path:

    mono-flow post --question "May I delete the test branch?" \
      --option "Delete" --single-reason "There is no other way; the branch is merged."

Always allowed: the free-text answer. Never include secrets in a card.

The card is posted for the session that asks, so `--session` must name a real
session in the profile's `state.db`. A truncated or unknown id is refused here
instead of becoming a card whose answer can never be delivered.

A card that was answered but can never reach its session is closed explicitly:

    mono-flow close c1a2b3c4d5e6f --reason "The session ended before the answer; verified in state.db."

A card must carry information: the question ends with '?', and a card with zero
or one option also needs the background in ``--context``. A status line or a
notification is refused here and belongs in the thread instead.

Notifications are separate: ``mono-flow notify`` writes a notice to the user's
list. A notice is a statement, needs no session, and is never answered. Its
headline says what happened; the body explains it in at most a couple of
sentences; each fact is one line; ``--action`` is only what the user must do:

    mono-flow notify --title "Backup: the nightly copy has not run for two days" \\
      --body "The archive job is active but wrote no files on 3-4 Dec." \\
      --fact "Queue: nightly archive · 2 runs" \\
      --action "Nothing right now; I follow up 9 Dec." \\
      --source "Backup check" --severity warning
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import mono_flow_core as core  # noqa: E402


def _print_card(card: dict, as_json: bool) -> None:
    if as_json:
        print(json.dumps(card, ensure_ascii=False, indent=2))
        return
    print(f"{card.get('id')}  [{card.get('status')}]  @{card.get('agent')} · {card.get('topic') or 'general'}")
    print(f"  {card.get('question')}")
    for option in card.get("options", []):
        mark = "*" if option.get("label") == card.get("recommended") else " "
        print(f"  {mark} {option.get('label')}")
    if card.get("answer"):
        print(f"  answer: {card.get('answer')}")
    if card.get("closed_at"):
        print(f"  closed: {card.get('close_reason') or ''}")
    # A text-only surface gets a link instead of a picture, and a card without
    # an image prints exactly what it printed before.
    if card.get("image_link"):
        print(f"  image: {card['image_link']}")
        if card.get("image_alt"):
            print(f"    alt: {card['image_alt']}")
    print(f"  delivery: {card.get('delivery_state')}  session: {card.get('session_id') or '—'}")


def cmd_whoami(args: argparse.Namespace) -> int:
    profile = os.environ.get("HERMES_SESSION_PROFILE") or os.environ.get("HERMES_PROFILE") or ""
    payload = {
        "profile": profile,
        "session_id": os.environ.get("HERMES_SESSION_ID", ""),
        "source": os.environ.get("HERMES_SESSION_SOURCE", ""),
        "db": str(core.db_path()),
    }
    print(json.dumps(payload, ensure_ascii=False, indent=2) if args.json else
          f"profile={payload['profile']} session={payload['session_id']} source={payload['source']}\ndb={payload['db']}")
    return 0


def cmd_post(args: argparse.Namespace) -> int:
    options = list(args.option or [])
    if args.option_detail:
        if len(args.option_detail) != len(options):
            raise core.ValidationError("--option-detail must be repeated once per --option")
        options = [
            {"label": label, "detail": detail}
            for label, detail in zip(options, args.option_detail)
        ]
    payload = {
        "question": args.question,
        "options": options,
        "recommended": args.recommend or "",
        "recommendation_reason": args.why or "",
        "single_reason": args.single_reason or "",
        "topic": args.topic or "",
        "context": args.context or "",
        "priority": args.priority,
        "agent": args.agent or "",
        "profile": args.profile or "",
        "session_id": args.session or "",
        "source": args.source or "",
        "dedupe_key": args.dedupe_key or "",
        "consent_cross_profile": bool(getattr(args, "consent_cross_profile", False)),
    }
    target_profile = (args.profile or "").strip() or core.active_profile()
    if args.image and target_profile != core.active_profile():
        print(
            "refusing: a card for another profile cannot carry a picture; the picture "
            "belongs to this profile's media directory. Post the card in the receiving "
            "profile with --image, or post it without a picture.",
            file=sys.stderr,
        )
        return 2
    # The picture is validated and copied before the card exists, so a refused
    # image never leaves a card behind; a card that turns out to be a duplicate
    # keeps its own image and the new copy is removed again.
    stored = None
    if args.image:
        stored = core.store_image(args.image, args.image_alt or "", args.image_source or "")
        payload["image_path"] = stored["image_path"]
        payload["image_alt"] = stored["image_alt"]
        payload["image_source"] = stored["image_source"]
    try:
        card, created = core.create_card(payload)
    except Exception:
        if stored is not None:
            core.drop_image(stored["image_path"])
        raise
    if stored is not None and not created:
        core.drop_image(stored["image_path"])
    if args.json:
        print(json.dumps({"card": card, "created": created}, ensure_ascii=False, indent=2))
    else:
        print(("Card created" if created else "The card already existed") + f": {card['id']}")
        print(f"  {card['question']}")
        if card.get("image_link"):
            print(f"  image: {card['image_link']}")
        print(f"  waiting in the flow · session {card['session_id'] or 'missing'}")
    return 0


def cmd_edit(args: argparse.Namespace) -> int:
    add_options: list[dict[str, str]] = []
    labels = list(args.add_option or [])
    details = list(args.option_detail or [])
    if details and len(details) != len(labels):
        raise core.ValidationError("--option-detail must be repeated once per --add-option")
    for index, label in enumerate(labels):
        add_options.append(
            {"label": label, "detail": details[index] if details else ""}
        )
    changes = {
        "add_options": add_options or None,
        "context": args.context,
        "question": args.question,
        "recommended": args.recommend,
        "recommendation_reason": args.why,
        "priority": args.priority,
    }
    card = core.edit_card(args.card_id, changes)
    if getattr(args, "clear_image", False):
        card = core.clear_image(args.card_id)
    elif getattr(args, "image", ""):
        card = core.attach_image(
            args.card_id, args.image, args.image_alt or "", args.image_source or ""
        )
    _print_card(card, args.json)
    return 0


def cmd_list(args: argparse.Namespace) -> int:
    cards = core.list_cards(args.status, args.limit)
    if args.json:
        print(json.dumps(cards, ensure_ascii=False, indent=2))
    else:
        if not cards:
            print("No cards.")
        for card in cards:
            print(f"{card['id']}  {card['status']:<9} @{card['agent']:<12} {card['age']:>6}  {card['question'][:90]}")
    return 0


def cmd_get(args: argparse.Namespace) -> int:
    card = core.get_card(args.card_id)
    if not card:
        print(f"Unknown card: {args.card_id}", file=sys.stderr)
        return 1
    _print_card(card, args.json)
    return 0


def _print_notice(notice: dict, as_json: bool) -> None:
    if as_json:
        print(json.dumps(notice, ensure_ascii=False, indent=2))
        return
    mark = {"info": "·", "warning": "🟡", "critical": "🔴"}.get(str(notice.get("severity")), "·")
    print(f"{notice.get('id')}  {mark} {notice.get('shown')}  {notice.get('source')}")
    print(f"  {notice.get('title')}")
    if notice.get("body"):
        print(f"  {notice.get('body')}")
    for fact in notice.get("facts", []):
        print(f"  - {fact}")
    if notice.get("action"):
        print(f"  → {notice.get('action')}")


def cmd_notify(args: argparse.Namespace) -> int:
    payload = {
        "title": args.title,
        "body": args.body or "",
        "facts": list(args.fact or []),
        "action": args.action or "",
        "severity": args.severity,
        "source": args.source or "",
        "topic": args.topic or "",
        "profile": args.profile or "",
        "agent": args.agent or "",
        "dedupe_key": args.dedupe_key or "",
    }
    notice, created = core.create_notice(payload)
    if args.json:
        print(json.dumps({"notice": notice, "created": created}, ensure_ascii=False, indent=2))
    else:
        _print_notice(notice, False)
    return 0


def cmd_notices(args: argparse.Namespace) -> int:
    notices = core.list_notices(args.status, args.limit)
    if args.json:
        print(json.dumps(notices, ensure_ascii=False, indent=2))
        return 0
    if not notices:
        print("No notices.")
        return 0
    for notice in notices:
        _print_notice(notice, False)
        print()
    return 0


def cmd_read(args: argparse.Namespace) -> int:
    changed = core.mark_notice_read(args.notice_id or "", all_notices=bool(args.all))
    if args.json:
        print(json.dumps({"marked_read": changed}, ensure_ascii=False))
    else:
        print(f"{changed} notice(s) marked as read.")
    return 0


def cmd_migrate(args: argparse.Namespace) -> int:
    copied = core.migrate_store(args.source, args.profile or None)
    if args.json:
        print(json.dumps({"store": str(core.db_path()), "copied": copied}, ensure_ascii=False))
    else:
        print(
            f"imported {copied['cards']} card(s), {copied['events']} event(s) and "
            f"{copied['notices']} notice(s) into {core.db_path()}"
        )
    return 0


def cmd_answer(args: argparse.Namespace) -> int:
    # A CLI answer is always an agent answer: the surface the answer came
    # through is decided here, never by a flag, so the CLI can never claim to
    # be the user's Desktop panel or phone.
    card = core.answer_card(
        args.card_id,
        choice=args.choice or "",
        text=args.text or "",
        via="cli",
        allow_cross_profile=bool(getattr(args, "allow_cross_profile", False)),
    )
    _print_card(card, args.json)
    return 0


def cmd_park(args: argparse.Namespace) -> int:
    card = core.park_card(args.card_id, args.reason or "")
    _print_card(card, args.json)
    return 0


def cmd_dismiss(args: argparse.Namespace) -> int:
    card = core.dismiss_card(args.card_id, args.reason or "", status=args.status)
    _print_card(card, args.json)
    return 0


def cmd_retry(args: argparse.Namespace) -> int:
    card = core.retry_delivery(args.card_id)
    _print_card(card, args.json)
    return 0


def cmd_close(args: argparse.Namespace) -> int:
    card = core.close_card(args.card_id, args.reason or "")
    _print_card(card, args.json)
    return 0


def cmd_audit(args: argparse.Namespace) -> int:
    report = core.audit()
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0
    print(
        f"{report['counts']['open']} open · {len(report['duplicates'])} duplicate groups · "
        f"{len(report['stale_open'])} older than 7 d · {len(report['delivery_failed'])} ping failures"
    )
    # ``ok`` is true only when nothing needs attention; a green line must not
    # hide an answer nobody has read. The line below is printed only when something requires
    # a human.
    attention = {key: count for key, count in (report.get("attention") or {}).items() if count}
    if attention:
        parts = ", ".join(f"{key}={count}" for key, count in attention.items())
        print(f"Attention: {parts}")
    closed_without = len(report.get("closed_without_delivery") or [])
    if closed_without:
        print(
            f"{closed_without} closed without delivery (owner decision, not a queue; see audit --json)"
        )
    return 0


def cmd_wait(args: argparse.Namespace) -> int:
    deadline = time.time() + max(1, args.timeout)
    while time.time() < deadline:
        card = core.get_card(args.card_id)
        if not card:
            print(f"Unknown card: {args.card_id}", file=sys.stderr)
            return 1
        if card["status"] != "open":
            _print_card(card, args.json)
            return 0
        time.sleep(max(1, args.poll))
    print(f"Timeout: the card is still open after {args.timeout}s", file=sys.stderr)
    return 2


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="mono-flow", description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)

    who = sub.add_parser("whoami", help="show the session identity used for a card")
    who.add_argument("--json", action="store_true")
    who.set_defaults(func=cmd_whoami)

    post = sub.add_parser("post", help="post a question to the flow")
    post.add_argument("--question", "-q", required=True)
    post.add_argument("--option", "-o", action="append", default=[], help="repeat for each option")
    post.add_argument("--option-detail", action="append", default=[], help="one detail per option")
    post.add_argument("--recommend", "-r", default="", help="label of the recommended option")
    post.add_argument("--why", "-w", default="", help="why that option is recommended")
    post.add_argument("--single-reason", default="", help="required with zero or one option")
    post.add_argument("--topic", "-t", default="")
    post.add_argument(
        "--context", "-c", default="",
        help="background the answer needs; required on every card (40+ chars)",
    )
    post.add_argument("--priority", "-p", type=int, default=0, choices=(0, 1, 2, 3))
    post.add_argument("--agent", default="")
    post.add_argument("--profile", default="")
    post.add_argument("--session", default="", help="defaults to $HERMES_SESSION_ID")
    post.add_argument("--source", default="")
    post.add_argument("--dedupe-key", default="")
    post.add_argument(
        "--consent-cross-profile",
        action="store_true",
        help="explicit consent to post a card for another profile; the card needs its "
        "own --session verified there and lands in that profile's own queue",
    )
    post.add_argument(
        "--image",
        default="",
        help="a picture to show on the card: a local .png/.jpg/.webp file",
    )
    post.add_argument("--image-alt", default="", help="the picture's text and alternative")
    post.add_argument(
        "--image-source",
        default="",
        help="the URL or path the picture came from; what a text-only surface prints",
    )
    post.add_argument("--json", action="store_true")
    post.set_defaults(func=cmd_post)

    edit = sub.add_parser(
        "edit", help="change an open card in place; the id and answer history survive"
    )
    edit.add_argument("card_id")
    edit.add_argument(
        "--add-option", "-o", action="append", default=[],
        help="add one option; repeat for several",
    )
    edit.add_argument(
        "--option-detail", action="append", default=[],
        help="one detail per --add-option",
    )
    edit.add_argument("--context", "-c", default=None, help="replace the background")
    edit.add_argument("--question", "-q", default=None, help="replace the question")
    edit.add_argument("--recommend", "-r", default=None, help="new recommended option")
    edit.add_argument("--why", "-w", default=None, help="why that option is recommended")
    edit.add_argument("--priority", "-p", type=int, default=None, choices=(0, 1, 2, 3))
    edit.add_argument("--image", default="", help="replace the card's picture")
    edit.add_argument("--image-alt", default="", help="the replacement picture's text")
    edit.add_argument("--image-source", default="", help="where the replacement came from")
    edit.add_argument("--clear-image", action="store_true", help="remove the picture")
    edit.add_argument("--json", action="store_true")
    edit.set_defaults(func=cmd_edit)

    listing = sub.add_parser("list", help="list cards")
    listing.add_argument("--status", default="open", choices=("open", "answered", "parked", "all", "dismissed", "expired", "closed"))
    listing.add_argument("--limit", type=int, default=50)
    listing.add_argument("--json", action="store_true")
    listing.set_defaults(func=cmd_list)

    get = sub.add_parser("get", help="show one card")
    get.add_argument("card_id")
    get.add_argument("--json", action="store_true")
    get.set_defaults(func=cmd_get)

    notify = sub.add_parser(
        "notify", help="write one notice to the notice list — no session, no answer"
    )
    notify.add_argument("--title", "-T", required=True, help="what happened, as a statement")
    notify.add_argument("--body", "-b", default="", help="one or two sentences of context")
    notify.add_argument("--fact", "-f", action="append", default=[], help="one fact per flag")
    notify.add_argument("--action", "-a", default="", help="only what the user must do, if anything")
    notify.add_argument("--severity", "-s", default="info", choices=core.NOTICE_SEVERITIES)
    notify.add_argument("--source", default="", help="human name of the job or agent")
    notify.add_argument("--topic", "-t", default="")
    notify.add_argument("--profile", default="")
    notify.add_argument("--agent", default="")
    notify.add_argument("--dedupe-key", default="")
    notify.add_argument("--json", action="store_true")
    notify.set_defaults(func=cmd_notify)

    notices = sub.add_parser("notices", help="list notices")
    notices.add_argument("--status", default="unread", choices=("unread", "all", "archived"))
    notices.add_argument("--limit", type=int, default=50)
    notices.add_argument("--json", action="store_true")
    notices.set_defaults(func=cmd_notices)

    read = sub.add_parser("read", help="mark one notice, or all, as read")
    read.add_argument("notice_id", nargs="?", default="")
    read.add_argument("--all", action="store_true")
    read.add_argument("--json", action="store_true")
    read.set_defaults(func=cmd_read)

    answer = sub.add_parser("answer", help="answer a card (normally done in the Desktop flow)")
    answer.add_argument("card_id")
    answer.add_argument("--choice", default="")
    answer.add_argument("--text", default="")
    answer.add_argument(
        "--allow-cross-profile",
        action="store_true",
        help="explicit consent to deliver an answer to a card of another profile",
    )
    answer.add_argument("--json", action="store_true")
    answer.set_defaults(func=cmd_answer)

    park = sub.add_parser("park", help="park a card without answering it")
    park.add_argument("card_id")
    park.add_argument("--reason", default="")
    park.add_argument("--json", action="store_true")
    park.set_defaults(func=cmd_park)

    dismiss = sub.add_parser("dismiss", help="close a card as dismissed or expired")
    dismiss.add_argument("card_id")
    dismiss.add_argument("--reason", default="")
    dismiss.add_argument("--status", default="dismissed", choices=("dismissed", "expired"))
    dismiss.add_argument("--json", action="store_true")
    dismiss.set_defaults(func=cmd_dismiss)

    retry = sub.add_parser("retry", help="put a failed answered card back in the ping queue")
    retry.add_argument("card_id")
    retry.add_argument("--json", action="store_true")
    retry.set_defaults(func=cmd_retry)

    close = sub.add_parser(
        "close", help="close an answered card that no longer needs a delivery"
    )
    close.add_argument("card_id")
    close.add_argument(
        "--reason", "-r", required=True,
        help="why the card is closed without a delivery; kept in the card history",
    )
    close.add_argument("--json", action="store_true")
    close.set_defaults(func=cmd_close)

    audit = sub.add_parser("audit", help="read-only health report")
    audit.add_argument("--json", action="store_true")
    audit.set_defaults(func=cmd_audit)

    wait = sub.add_parser("wait", help="block until a card is answered (scripts only)")
    wait.add_argument("card_id")
    wait.add_argument("--timeout", type=int, default=1800)
    wait.add_argument("--poll", type=int, default=10)
    wait.add_argument("--json", action="store_true")
    wait.set_defaults(func=cmd_wait)

    migrate = sub.add_parser(
        "migrate-store",
        help="import this profile's rows from a legacy shared flow.db into the profile's own store",
    )
    migrate.add_argument("--from", dest="source", required=True, help="path to the legacy flow.db")
    migrate.add_argument("--profile", default="", help="defaults to the active profile")
    migrate.add_argument("--json", action="store_true")
    migrate.set_defaults(func=cmd_migrate)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except core.ValidationError as exc:
        print(f"mono-flow: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
