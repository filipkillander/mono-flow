# Changelog

All notable changes follow Semantic Versioning.

## Unreleased

## 0.9.0 - 2027-01-02

- An answer is never written into another person's chat. A card's session is
  where the question came from, and that is not always the person running the
  flow; delivering the answer there replied into someone else's conversation
  with technical text they had not asked for. Chat sessions (photon, iMessage,
  sms, Discord, WhatsApp, Signal, Telegram, Slack, Teams, Matrix) whose peer is
  not listed in the optional `principals.json` beside the store are now
  redirected: the answer is worked in the most recent attended (non-chat)
  session, `cards.delivery_target` records where it went, and the confirmation
  proof is read from that session. Without an attended session the card ends
  `undeliverable` and nothing is sent anywhere.
- `delivery_target_for_session` and `session_identity` make the decision
  readable on its own: `block` for a scheduled job chat, `redirect` for another
  person's conversation, `deliver` for the human's own surface.

## 0.8.1 - 2026-12-28

- Second hardening pass: profile names are validated in `profile_home()` so
  every named-profile entry point refuses a path; recovery consent must be the
  JSON boolean `true` on both the Desktop API and the phone page (a string like
  `"false"` no longer records consent); a cross-profile card with a picture is
  refused in the core, not only in the CLI; `recover-card.py` only takes an
  answered, unclosed, bound card whose delivery failed, claims with a fresh
  `last_delivery_at` and `next_attempt_at=NULL`, restores state and consent on
  any failure or unrecorded run, checks the final update's rowcount, logs
  `--no-update` as `recovery_no_update`, and reads read-only for dry runs and
  refusals; a reaped operator claim reverts the operator consent.
- Hardening from the second review pass: a payload profile name is validated as
  a plain name and never a path; a cross-profile card needs its own payload
  session_id (the posting session is never reused) and cannot carry a picture;
  the Desktop API and the CLI record their own surface (`desktop`, `cli`) and
  the CLI has no consent flag, so an agent cannot claim a user surface;
  `list_cards(profile=...)` and `claim_deliveries(profile=...)` read that
  profile's own store; `_state_db()` uses the same profile resolver, so the
  default profile's ledger is the root `state.db`; migrated and session-cleared
  rows read `unbound`; `recover-card.py` opens the store through `core.connect()`
  (migrating old stores), claims the card out of the queue, and reverts consent
  if the run fails or is not recorded.
- Default profile home: `deliver_ws.py` now uses `core.profile_home()`, so the
  default profile resolves to the Hermes root instead of `profiles/default`.
  `active_profile()` treats an explicit `HERMES_HOME` naming the root as the
  default profile, even when another profile is the recorded active one.
- Card binding: a card created without a verified session is marked `unbound`
  (`session_unbound`), exposed as `unbound` in the card payload; a session that
  is present must still verify against the profile's ledger.
- Recovery consent: consent is accepted only from a user surface (`desktop` or
  `mobile`) and recorded with `consent_recovery_via`; a CLI or agent answer
  cannot give it. `scripts/recover-card.py` requires `--consent-recovery` and
  records `consent_recovery_via = operator`; text in the card's answer is never
  treated as consent.
- Cross-profile cards: a card posted for another profile with
  `consent_cross_profile` is written into the receiving profile's own store, so
  it lands in that profile's queue and is claimed and delivered by that
  profile's worker.
- Schema version 6; tests for the default-profile home and ledger, cross-profile
  delivery, unbound cards and `recover-card.py` consent.

## 0.8.0 - 2026-12-28

The store, the queue and the delivery worker belong to the active profile. A
card is bound to the session that posted it, and anything that would reach
another profile or start a new Hermes run requires explicit consent. Delivery
children run with a minimal, profile-scoped environment.

- Per-profile store: `~/.hermes/profiles/<profile>/mono-flow/flow.db` for a
  named profile; the default profile keeps `~/.hermes/mono-flow/flow.db`.
  `list`, `audit`, `flow`, notices and the Desktop page default to the active
  profile, and `mono-flow migrate-store --from <legacy flow.db>` imports one
  profile's existing rows once (idempotent, the old file is left untouched).
- Queue and worker are scoped: `claim_deliveries()` claims only the active
  profile's cards, and a worker never picks up another profile's answer.
- Card binding: `create_card` binds a card to the session that posts it
  (`$HERMES_SESSION_ID`); a different `session_id` is refused, and a verified
  card records `session_verified`.
- Consent gates: posting a card for another profile needs
  `consent_cross_profile: true` (`--consent-cross-profile`); answering another
  profile's card needs `allow_cross_profile` (`--allow-cross-profile`); a
  recovery run for an ended session needs `allow_recovery` (`--allow-recovery`),
  offered as a checkbox in the Desktop panel and the mobile page and off by
  default. Without it the card ends as `undeliverable` with the reason
  `recovery_not_consented`.
- Profile-scoped child environment: the delivery helper and the recovery
  command build the child environment from a strict allowlist (`core.child_env`)
  plus the plugin's own `MONO_FLOW_*` settings, point `HERMES_HOME` at the
  target profile and never inherit provider keys, service tokens or the
  launcher's session. Verified with two profiles.
- Desktop surfaces described as they are: a route and a sidebar entry from the
  plugin SDK (`ROUTES_AREA`, `SIDEBAR_NAV_AREA`), keyboard handling in the page
  and English strings; the session ledger reads `sessions.id`,
  `sessions.source` and `messages` (no turn-lease table); the gateway fallback,
  the billable recovery run, the optional `hermes send` notice and the Web Push
  destination (the push endpoint the browser issued at subscription time) are
  listed in the disclosure.
- Installers: `install-mobile.sh` resolves the active profile and writes
  `HERMES_HOME` and `HERMES_SESSION_PROFILE` into the LaunchAgent, keeping the
  mobile mirror's token, VAPID keys and log beside the profile's store.
- Schema version 5; existing stores migrate in place.
- Tests: per-profile store and claim scoping, card binding, consent gates, the
  allowlisted child environment with two profiles, store migration and the CLI
  smoke.

## 0.7.1 - 2026-12-25

- Documentation: the README has a Requirements section and
  `docs/catalog-entry.yaml` is pinned to the release commit. No code changed
  from 0.7.0.

## 0.7.0 - 2026-12-21

First public release: the repository carries no personal identifiers, channel
ids or machine-specific paths, and everything a deployment needs to configure
is an environment variable. No API routes, payload field names or card types
changed.

- `scripts/deliver_ws.py`: the recovery notice target is read from
  `MONO_FLOW_NOTIFY_CHANNEL` (any `hermes send --to` target, for example
  `discord:<channel-id>`). Unset means no notice is sent, and the recovery
  prompt names no channel id or person.
- `mobile/push.py`: the VAPID subject defaults to the public repository URL and
  stays overridable through `MONO_FLOW_VAPID_SUBJECT`.
- Installed paths are discovered instead of hardcoded: `scripts/install-mobile.sh`
  and `mobile/server.py` resolve `mono_flow_core.py` from `MONO_FLOW_LIB`, the
  checkout itself, then an installed copy. `scripts/verify.sh` runs its CLI
  smoke against the default profile.
- `lib/mono_flow_core.py` falls back to the `default` profile, and
  `scripts/import-brief-rows.py` discovers the profiles that exist on the host,
  honoring `MONO_FLOW_ROOT` and `MONO_FLOW_PROFILES_ROOT`, instead of a fixed list.
- `mobile/server.py` treats a request as HTTPS on `X-Forwarded-Proto: https`
  (also a comma-separated list) or a host suffix listed in
  `MONO_FLOW_HTTPS_HOST_SUFFIXES`; the Host header is compared without its port
  and the suffix list is read per request.
- User-facing copy, docstrings, comments, `plugin.yaml`, `dashboard/manifest.json`
  and the README talk about the user and the operator rather than a named
  person; the README documents the configuration variables and how the plugin
  uses the machine in a "Boundaries and disclosures" section, and no longer
  contains host-specific install examples.
- Tests updated for the neutral names and the new configuration; new tests cover
  the optional notice channel and its env override, the HTTPS detection and
  Secure cookie, and the default-profile fallback.
- Version 0.7.0 in `VERSION`, `plugin.yaml`, `dashboard/manifest.json` and this
  changelog.

## 0.6.2 - 2026-12-17

A card can be thrown away in one click: an X button on the same row as Send
dismisses it without an answer.

- The open card's action row now carries an icon button (`aria-label="Dismiss
  card"`, Codicon `close`) next to Send answer. It POSTs
  `/cards/{id}/dismiss` with reason "Dismissed from the card", shows the
  notice "Card dismissed.", refreshes the flow and moves focus to the next
  card — the same pattern as answering.
- `OpenCard` takes an `onDismiss` prop; the button is disabled while the card
  is busy and stops event propagation so it never steals card focus.
- Regression test in `tests/test_desktop_plugin.mjs`: the X button is on the
  actions row with Send and clicking it calls `onDismiss(card.id)`.

## 0.6.1 - 2026-12-17

Bullet lists render in every card text field, on the Desktop card and on the
phone, and the first list is never hidden behind the background toggle.

- A shared block renderer (`blockNode`) now draws the question, the background,
  an option's detail, the notice body and the recommendation reasons. `- ` or
  `• ` becomes a real `<ul>` with one `<li>` per row, `1. ` an `<ol>`, a short
  line ending in a colon a bold lead-in and a blank line a new paragraph —
  including inside the question and the option detail, which previously
  collapsed into one paragraph.
- Hard line breaks never collapse: every structured field uses `pre-line`.
- The background preview always includes the first list even when the opening
  paragraph has already spent the preview budget, and the remainder stays behind
  "Show full background". Before this, a long opening paragraph hid every
  bullet behind the toggle.
- The mobile page renders the question, option detail and notice body through
  the same block renderer, keeps option details that were previously dropped,
  and uses the same first-list preview rule.
- Regression tests cover the first-list preview, bullet questions, option
  details and notice bodies.

## 0.6.0 - 2026-12-16

Catalog preparation: English-only UI and documentation, the desktop half moved to
`desktop/plugin.js`, and the package manifest completed for the Hermes plugin
catalog. No API routes, payload field names, environment variables or card types
changed.

- The desktop half now lives at `desktop/plugin.js` (previously
  `desktop-plugins/mono-flow/plugin.js`), matching the Hermes package layout.
  Install and verify scripts, tests and docs point at the new path.
- All user-facing copy is English: Desktop, mobile PWA, push notifications, CLI
  output, API messages, README and changelog.
- `plugin.yaml` carries `label`, `license: MIT`, `homepage`,
  `requires_hermes: ">=1.0.3"` and tags; MIT `LICENSE` added.
- Version 0.6.0 in `VERSION`, `plugin.yaml`, `dashboard/manifest.json` and the
  changelog.

## 0.5.9 - 2026-12-15

The delivery engine stops using an interpreter path that no longer exists.
Between 2026-12-14 12:12:54 and 2026-12-15 02:01:04 every delivery fell on
`FileNotFoundError` for a venv that a reinstall had removed, 95 lines in
`delivery.log`, while 20 answers stayed `pending` and 23 `failed`.

- `_delivery_python()` now checks that the cached path is still a file before
  reusing it, and otherwise clears the cache so a live interpreter is resolved
  again. The cache was filled once at startup and lived longer than the venv it
  pointed at, so a reinstall silently made the engine unusable without anything
  in the engine having changed.
- A one-time cost of about 40 ms per newly resolved interpreter switch; the
  normal path hits the cache as before.
- Regression test: a cached path that does not exist must not be returned, and
  the newly resolved path must be an existing file.

## 0.5.8 - 2026-12-11

The open queue is now read as a timeline: oldest created cards first, newest
last. Priority remains a field but no longer changes the order.

- `list_cards("open")` sorts on `created_at ASC, id ASC` instead of
  `priority DESC, created_at ASC`. Ages therefore read monotonically increasing
  in the CLI (`mono-flow list`), the Desktop plugin and the mobile API, all of
  which fetch the list through the same function. A high-priority card created
  late lands last in the chronology instead of before older unanswered work.
- Closed, parked and answered cards stay in their own views and are never mixed
  in among the open ones.
- Regression test: cards are created in mixed order with different priority and
  must come back oldest first, with priority kept as a field.
- The card's background is rendered as structure instead of a wall of text:
  `- ` becomes a real bullet list, `1. ` a numbered list, a short line ending in
  a colon becomes a bold lead-in and a blank line separates paragraphs. Both the
  Desktop plugin and the mobile view use the same parser.
- The limit remains, but readable: collapsed shows the start of the background,
  at most five items per list, and the rest sits behind "Show full background".
  A lead-in must never stand alone without the items it introduces.
- The mobile view stopped rendering the background as `white-space: pre-wrap`,
  which made five items flow into a lump; it now has real list spacing. Tests
  for both surfaces exercise the parser, the cap and that the lead-in keeps its
  list.

## 0.5.7 - 2026-12-10

An answer is never counted as delivered when the session rejected it, and a card
stuck in `admitted` can no longer disappear silently.

- `confirm_admissions` now requires an assistant message **with text** written
  after the admission. An empty assistant message is a tool step, not an answer.
  A known rejection ("This chat belongs to a scheduled job … your message was not
  run") moves the card to its own state `rejected` with the reason kept in
  `delivery_error`, instead of being counted as `delivered`. That was the bug
  that made 65 of 597 receipts in the local store false.
- `_deliver_once` refuses before submit to send a flow answer to a session with
  `source=cron`: a scheduled job chat only runs its own job. The card becomes
  `rejected` with the reason, without a prompt ever being sent.
- `admitted` now has a timeout. `ADMISSION_CONFIRM_TIMEOUT` (default 1800 s) and
  `ADMISSION_MAX_RETRIES` (default 2) steer a silent admission back to the queue
  with backoff, and then to `unconfirmed` which audit counts. A session that
  shows activity but never an answer also lands in `unconfirmed` after a longer
  silence, never in an automatic resend that could give a double answer.
- `audit()` has gained `delivery_admitted`, `delivery_rejected` and
  `delivery_unconfirmed`, all counted in `attention`, plus the list
  `closed_without_delivery` for cards the owner closed without delivery. The 57
  cards in `admitted`/`pending` when this version was written are therefore
  visible; they are not moved automatically. `summary()` counts
  `admitted_delivery`, `rejected_delivery` and `unconfirmed_delivery`.
- `admission_watch_since` in `meta` separates new admissions from cards already
  in `admitted` at upgrade. Older cards stay untouched and only visible; new
  ones get the full retry chain.
- Desktop shows `Rejected` and `Unconfirmed` as red badges and counts them in
  the header line.

## 0.5.6 - 2026-12-10

The heartbeat lives on when the dashboard dies.

- The delivery engine now lives in `lib/mono_flow_delivery.py` instead of
  `dashboard/plugin_api.py`. The panel imports it, and the same code can run as
  its own supervised process (`bin/mono-flow-delivery`, or a supervisor
  LaunchAgent if the host runs one). Previously the heartbeat was a daemon thread
  in whichever process happened to import the plugin module: when the plugin
  host restarted it disappeared without a trace, and `ensure_worker` ran only
  when someone opened the panel — so no answer was delivered until the page was
  touched again.
- `delivery.lock` still decides who owns the heartbeat. The standalone process
  takes the lock when it is free and otherwise waits for the panel thread to
  disappear, so exactly one heartbeat runs against the store.
- `install-cli.sh` installs the engine, `bin/mono-flow-delivery` and
  `scripts/deliver_ws.py`. Without the transport in the installed root every
  delivery fell on `python3: can't open file …/scripts/deliver_ws.py` (exit 2).
- `mono-flow-delivery --help` and unknown flags are refused instead of silently
  starting a second heartbeat process; `--once` runs one tick for diagnostics.

## 0.5.5 - 2026-12-08

A card can carry an image, and the agent can attach it.

- `mono-flow post --image <file> [--image-alt …] [--image-source …]` and
  `mono-flow edit <id> --image … | --clear-image` are the path that was missing.
  The store and The Terminal could already show an image (`image_path`,
  `image_src`, the card's image endpoint), but no surface could set the field:
  the CLI never wrote it, so the capability was unreachable. Now the image is
  validated and copied by the store itself — a real file, not a symlink,
  `.png`/`.jpg`/`.jpeg`/`.webp` matching its signature, at most 600 kB — and
  lands in `media/` beside the store under a name The Terminal accepts. Nothing
  is uploaded and the original is untouched.
- `image_source` (new column, migrated in place) is where the image came from.
  If it is an http(s) address it becomes the card's link in text surfaces;
  otherwise the link is the flow's own copy, which remains even when the
  original file has moved.
- A card without an image is unchanged: the same fields empty, no media
  directory created, no new line in the text rendering.
- `--image` on an answered card is refused; a new card is the right path there.
  A replaced image takes its old copy with it, so the media library does not
  grow by mistake.

## 0.5.4 - 2026-12-07

The delivery receipt is now separated from its ack, and an answer that may have
reached the session is never delivered twice.

- `admitted` is its own state between `delivering` and `delivered`. A successful
  `prompt.submit` is an ack — with `queued=True` the prompt sits behind a running
  turn — not proof that the agent has read it. `confirm_admissions` moves the
  card to `delivered` only when the session shows a message with
  `role='assistant'` written after the admission. A queued prompt cleared on a
  restart therefore never leaves a false receipt. Desktop shows "Received".
- `unknown`: a connection error that happens *after* the prompt was sent
  (timeout, dead socket) cannot be distinguished from a successful delivery. The
  card stays in `unknown` without automatic attempts instead of being resent via
  the gateway or a recovery session, which could give the user the same answer
  twice. `deliver_ws.py` then returns exit 3, and `retry` exists for a
  deliberate manual attempt. Desktop shows "Outcome unknown".
- The pre-check that deferred every answer while the session held a turn lock is
  removed. It only replaced queuing with a fixed wait: in the session measured on
  2026-12-07 a single continuous turn ran 02:07–04:00, so a queued prompt would
  have run only when the turn ended anyway.
- `reap_stale_deliveries` (900 s) puts back cards stuck in `delivering` after a
  crashed delivery. No code restored that row before; a child that died
  mid-delivery left the card undetermined forever. Runs in heartbeat before each
  delivery tick.
- `audit` separates `ok` from attention: `attention` counts duplicates, stale
  open cards, missing sessions, `failed`, `undeliverable`, `unknown`,
  `never_queued` and `overdue`, and `ok` is true only when none of them exist.
  Previously `ok` was green with three undelivered answers. Answered cards that
  were never queued — in practice those without `session_id` — are now listed as
  `delivery_never_queued` instead of being invisible (70 such existed in the live
  store).
- `not_found` and `session not found` count as terminal markers, so a deleted
  session goes to recovery instead of burning five attempts. The marker was
  previously only `session_not_found`, which upstream never sends.
- The delivery child's timeout is raised to 300 s while the recovery path is
  lowered to 240 s. Before, the child's limit was 120 s and recovery 1500 s, so
  recovery was always killed before it finished.

## 0.5.3 - 2026-12-07

- A card can no longer be created for a session that does not exist. `create_card`
  (that is, both the CLI's `--session`/`$HERMES_SESSION_ID` and the dashboard's
  `POST /cards`) looks up the id in the profile's `state.db` and refuses it with
  a comprehensible error when it is truncated, unknown, or when the profile's
  ledger is missing. A truncated id keeps the prefix of the real one
  (`local-4f2a1` for `local-4f2a1c9d…`), so a length check was not enough:
  the lookup decides, and the error names the full id. The background is a card
  that was created with a truncated id for a
  session that had already ended; the user answered but the answer could never be
  delivered. An empty `session_id` is still allowed — a card from a script or job
  has no session to ping, and `audit` flags it as `missing_session` just as
  before.
- An answered but undeliverable card has an explicit close:
  `mono-flow close <id> --reason …` and `POST /cards/{id}/close`. `dismiss`
  closes only open or parked cards, so an answered card with
  `delivery_state=undeliverable` stayed in the audit list
  `delivery_undeliverable` forever. The close is a decision, not a delivery
  outcome: `answer`, `answered_at`, `delivery_state`, `delivery_error` and the
  whole `card_events` history stay untouched, and only
  `closed_at`/`close_reason` are written, with a `closed` row in the history. A
  closed card is outside every queue — no ping, no claim, no audit list — and
  does not count in `pending_delivery`, `failed_delivery` or
  `undeliverable_delivery`. `summary` gets the counter `closed`, `list --status
  closed` lists them, `retry` refuses a closed card, and Desktop shows
  "Closed" instead of a red delivery error.
- Database migration: `cards.closed_at` and `cards.close_reason` are added to an
  existing store (`schema_version` 4); older cards get empty values and behave
  as before.
- `audit` read only the 500 newest cards, so an old undeliverable row could be
  missing from `delivery_undeliverable` while the counter still included it
  (live: the counter said 2, the list showed 1). The list is now built from all
  cards audit actually examines, so counter and list agree.

## 0.5.2 - 2026-12-07

- An answer from the flow is now delivered as a queued prompt: `prompt.submit`
  is sent with `queued=True`, so Hermes places the answer behind a running turn
  instead of redirecting or interrupting it. The flag is read before
  `display.busy_input_mode`, so it applies even when the profile is in `interrupt`
  or `steer`. It is the same queue `/queue` uses, so an answer never interrupts
  work in progress.
- The fallback chain keeps the flag: current form, then the form with `input_id`,
  and last a gateway that does not know `queued` at all. A refused call has not
  started any turn, so the next attempt is safe.

## 0.5.1 - 2026-12-07

- An answer is now delivered to the runtime that owns the chat. A Desktop session
  (`source` = `desktop`/`tui`) goes to the profile's dashboard over its loopback
  `/api/ws`, with `?token=` read from the dashboard's own page; everything else
  (cron, kanban, workers) goes to the gateway as before. Previously the gateway
  took the turn lock in a chat the Desktop view showed, and the chat answered
  `SESSION_NOT_OWNED` on every new message while the turn ran: it looked paused.
  The same error class appears on 27 Nov and 5 Dec in `gui.log`.
- If the dashboard refuses because another runtime already owns the turn, the
  answer is delivered there instead, where it queues behind the turn. A dashboard
  that does not answer on loopback falls back to the gateway.
- `prompt.submit` is sent in the current form without `input_id` and tries once
  more with `input_id` when an older backend rejects the call as
  `invalid_params`. The dashboard runtime is addressed with the live id that
  `session.resume` answers with, because the stored id opens the chat but does
  not receive the submit.

## 0.5.0 - 2026-12-05

- Notices are a first-class lane beside the cards: `mono-flow notify` writes a
  statement to the notice list with a headline, an optional short body, up to eight
  one-line facts, a severity and an action line. A notice has no question, no
  options, no session and no answer, so a cron job or script can write one
  without pretending to be a decision. The store, the CLI, the Desktop page, the
  phone page and web push all carry them; `read`/`read-all` mark them seen and
  the unread count is part of the flow summary.
- A notice whose title ends in `?` is refused: a question belongs in a card with
  options and a recommendation, not in the notice lane.
- The same dedupe key refreshes an existing unread notice instead of stacking a
  second row, so a job that still sees the same condition cannot flood the list.
- `dashboard/manifest.json` had drifted to 0.4.6 while `VERSION` said 0.4.8; the
  verifier's manifest check now passes again at one version.
- The card image preview that existed only as an uncommitted edit in an installed
  copy is now in the canonical source: a card's `image_path` is served as a
  bounded data URI (`image_src`, max 600 kB) and rendered on the Desktop card, so
  installing this version does not drop the cards that already carry one.

## 0.4.8 - 2026-12-05

- `validate_card` now refuses a zero- or one-option card whose question names the
  answer paths itself with "eller"/"or": those paths are the alternatives and
  must be posted as `--option` entries with a recommendation. Regression from
  cards that left out the paths the questions named and the user then had
  to answer in free text.
- The companion agent skill no longer teaches the reverse: its free-text
  example was a question with three natural options, and its `single_reason`
  explanation confused 0 and 1 options.

## 0.4.7 - 2026-12-03

- Every card must carry `context` of at least 40 characters, not just a card
  with zero or one option. The floor existed only for the single-option path,
  so a two-option card could enter the flow with an empty background: the phone
  page then showed a bare question and the reader had to guess what it was
  about. `edit` is held to the same rule, so an edit cannot strip the
  background either.

- The mobile page renders the card's background. `context` was posted and
  stored, and the desktop plugin drew it, but the phone page rendered only
  question, why and options. A card carrying a full reviewed summary therefore
  looked like a bare question on the phone and the reader had to guess what it
  referred to. Open and answered cards both show it now, with line breaks kept
  and a regression test on the render hooks.

## 0.4.6 - 2026-12-02

- `edit` changes an open card in place. Adding an option used to mean closing
  the card and posting a new one, which produced a new id, a new dedupe key and
  a lost answer thread; the id now survives the edit. The merged card is
  re-validated, so a question that loses its `?` or a duplicate option is
  refused instead of entering the flow. Answered and dismissed cards stay
  read-only.

## 0.4.5 - 2026-11-28

- `dismiss` no longer reports a closed card when nothing was closed. The
  command exited 0 on an answered card because the update matched zero rows and
  the card was printed as before, so a receipt could claim a closure that never
  happened. `dismiss_card` now reads the card inside the transaction and raises
  a `ValidationError` when the card is unknown or is not `open`/`parked`, and it
  verifies that exactly one row was closed. The CLI maps that to exit 2, the
  plugin API to HTTP 400.

## 0.4.4 - 2026-11-26

- A card must now carry information. `post` refuses a `question` without a `?`,
  so a status line or a notification can no longer enter the flow as a card;
  the refused card keeps its real home in the thread or the notice channel.
- A card with zero or one option must carry at least 40 characters of
  `context`, and `single_reason` must be at least 20 characters and must not
  repeat the question.
- Card text is no longer silently truncated. A field over its cap is refused
  with the real length and the cap, because a question cut mid-sentence loses
  the information the card exists to carry.

## 0.4.3 - 2026-11-25

- Every card shows its created date and exact time as `YYYY-MM-DD HH:MM`; the
  age remains available on hover. Answered cards in the PWA also show the
  answered time.
- The PWA preserves free-text drafts and the caret through its 30-second
  refresh, tab switches and other re-renders. A saved draft is cleared only
  after the answer is accepted.

## 0.4.2 - 2026-11-25

- Cmd/Ctrl-click a card opens it as a focused card tab. Right-click offers
  "Open in new tab" and "Open in its own window".
- `/card/<id>` serves a focused single-card view with a way back to the flow and
  works for both open and answered cards.
- Agent avatars are 28px in Desktop and the PWA, and the PWA header icons are
  15% larger.

## 0.4.1 - 2026-11-25

- Keyboard-first flow: arrows move between open cards, 1-9 select options and
  Enter sends. Escape returns from a free-text field to card navigation.
- Options are labelled with numbers in both Desktop and the PWA.
- Replace the notification row with a bell beside refresh. Desktop browsers can
  enable push without a Home Screen; iOS still needs the Home Screen app.
- Fix Web Push signing: pywebpush must receive a Vapid key object, not the PEM
  string, which it parsed as a raw key. Both the MacBook and iPhone
  subscriptions failed on this before.

## 0.4.0 - 2026-11-24

- Add Web Push to the iOS PWA: `mobile/sw.js` receives notifications and opens
  the waiting card, while `mobile/push.py` owns VAPID keys, device
  subscriptions and a notifier that watches `flow.db` for new open cards.
- The mobile page shows an "Enable notifications" row only where iOS can honour it:
  standalone Home Screen mode, with a direct link to Settings when permission
  is denied.
- Install the mobile server in a dedicated `pywebpush` venv, keep VAPID and
  subscriptions at 0600 and redact the mobile token from request logs.

## 0.3.2 - 2026-11-23

- Add `scripts/recover-card.py`, an operator tool that re-runs one answered but
  undeliverable card in a fresh session and marks it delivered on
  `RECOVERY_OK`. The dashboard still recovers new deliveries automatically.

## 0.3.1 - 2026-11-23

- Treat `invalid_params`, `session_not_found` and `request_failed` as terminal
  too, so the recovery session also runs when the original session exists but
  cannot be continued, not only when it is explicitly read-only.

## 0.3.0 - 2026-11-23

- If the creating session is read-only, delivery now starts a fresh one-shot
  recovery session with the card and the answer instead of giving up. The
  recovery agent performs the work within the original mandate and the wrapper
  reports success or failure to the configured notice channel. The card is only marked undeliverable
  if recovery also fails.

## 0.2.2 - 2026-11-23

- Count only `pending`/`delivering` as the active ping queue. `failed` gets its
  own counter so a spent delivery no longer reads as five cards still waiting.
- Add 180/192/512 PNG icons, an `apple-touch-icon`, and a 32 px favicon so the
  mobile page gets a real home-screen icon instead of a screenshot.

## 0.2.1 - 2026-11-23

- Close delivery to an ended/read-only session as a terminal
  `undeliverable` state with its reason, instead of `failed` + burned
  attempts that read as an ongoing error and never stop.
- Show it honestly in Desktop as 'Answer not delivered' (card badge, header
  counter and audit section) so an answered decision is not silently lost.
- `retry_delivery` still re-opens a terminal card manually.

## 0.2.0 - 2026-11-22

- Add the loopback mobile mirror: one responsive page, same store, token
  cookie, and an answer path through the existing delivery heartbeat.
- Install it as a LaunchAgent on `127.0.0.1:9121`; Tailscale Serve is the only
  ingress and stays tailnet-only.

## 0.1.5 - 2026-11-22

- Deliver answered cards through the attended ws route (`session.resume` +
  `prompt.submit`) instead of `hermes --resume -z`, which upstream refuses for
  Desktop/TUI sessions.

## 0.1.4 - 2026-11-22

- One delivery heartbeat per host and store.
- Defer delivery while the creating session holds an active turn lease instead
  of spending a failed attempt.

## 0.1.3 - 2026-11-22

- Mark the recommended option on every card read, including cards created
  before the flag existed.

## 0.1.2 - 2026-11-22

- Add a manual delivery retry for an answered card whose session ping failed.

## 0.1.1 - 2026-11-21

- Add the package entry point the agent loader expects; the dashboard still
  owns every route.

## 0.1.0 - 2026-11-21

- Add the initial Mono-flow full-page route and sidebar contribution.
- Add the hidden profile-scoped Dashboard backend and health API.
- Add the shared card store with the option, recommendation and free-text
  contract.
- Add the deterministic delivery heartbeat that resumes the creating session.
- Add the `mono-flow` CLI and its installer.

