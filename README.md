# Mono-flow

![Mono-flow cover](assets/cover.png)


One flow for everything waiting on you: questions, decisions, permissions and
blockers from agents, workers, chats and channels. A card is answered in one
place and the agent is pinged back in exactly the session that created the card.

## Screenshots

The mobile mirror of the same flow (the desktop panel uses the same cards):

![Waiting list](assets/screenshots/01-waiting.png)

![Notices](assets/screenshots/02-notices.png)

## Architecture

- **Desktop:** `desktop/plugin.js`, full page `/mono-flow` and a sidebar entry.
  Reads and answers through the backend's REST API.
- **Backend:** `dashboard/plugin_api.py`, mounted under
  `/api/plugins/mono-flow`. Also owns the delivery heartbeat.
- **Store:** one SQLite file per profile, in the profile's own Hermes home:
  `~/.hermes/profiles/<profile>/mono-flow/flow.db` (the default profile keeps
  `~/.hermes/mono-flow/flow.db`; the Hermes root is the default profile's home,
  even when another profile is the recorded active one). The queue, the worker
  and the Desktop page default to the active profile. A card for another
  profile needs explicit consent and is written into that profile's own store,
  so it lands in the receiving profile's queue.
- **CLI:** `lib/mono_flow_cli.py`, installed as
  `~/.hermes/mono-flow/bin/mono-flow`. This is how agents submit cards.
- **Mobile:** `mobile/server.py`, a loopback server on `127.0.0.1:8943` serving
  the active profile's store with its own token. It binds to loopback only; a
  TLS-terminating reverse proxy in front of it (for example Tailscale Serve,
  which you configure yourself) keeps the mobile view on your own private
  network without opening a public port, and without a public tunnel.
- **Push:** `mobile/push.py` and `mobile/sw.js`. iOS 16.4+ receives Web Push
  when the PWA is on the Home Screen. VAPID keys and the device list live in
  `~/.hermes/mono-flow/` (0600), never in the repo. The notifier follows `flow.db`
  and pings only new open cards.
- **Ping:** every 60 seconds the backend takes answered cards of the active
  profile, groups them per session and delivers via the attended ws route
  (`session.resume` + `prompt.submit`). The answer lands in the same session and
  the agent continues the work. A terminal error (`session_read_only`,
  `invalid_params`, `session_not_found`, `request_failed`) can start a new
  recovery session with the card and the answer — a new, billable Hermes turn —
  only when the answer carried explicit consent; otherwise the card ends as
  "not delivered" with the reason `recovery_not_consented`. The delivery child
  process runs with a minimal, profile-scoped environment: the target profile's
  `HERMES_HOME` and nothing inherited from the launcher.

## Card contract

A card always carries:

- the question and optional background;
- zero to eight options;
- a recommendation when there are two or more options, with one line about
  why;
- a `single_reason` when there are zero or one option, explaining why only
  that path is presented;
- free text, always, even when options exist;
- `profile`, `agent` and `session_id` from the creating session.

A card belongs to the profile that creates it. A card for another profile is
refused unless the caller passes `consent_cross_profile: true`
(`--consent-cross-profile`); it then lands in the receiving profile's own store
and queue, is answered there like any other card, and needs its own session
verified in that profile. `allow_cross_profile` (`--allow-cross-profile`) only
covers a card of another profile found in this store (a legacy or foreign
store). A card for another profile cannot carry a picture: the media directory
belongs to the profile, so post the picture from that profile. A profile name
is validated as a plain name (letters, digits, `.`, `_`, `-`), never a path.

A card without a verified session is marked `unbound` (`session_unbound`) and
its answer stays in the flow; nothing assumes it can be delivered.

The CLI and the backend validate the same contract. An empty card or a card
without free text cannot be created.

### The session must exist and is bound

`session_id` is the card's way back. Therefore `create_card` looks up a given
id in the profile's `state.db` and refuses it when it is truncated, unknown or
when the profile's ledger does not exist. A truncated id keeps the prefix of the
real one (`local-4f2a1` for `local-4f2a1c9d…`), so a length check would not have
been enough; the lookup decides and the error names the full id. Accepting such
an id leaves a card whose answer can never be delivered, which is the error
class the gate closes.

The card also binds to the session that posts it: a `session_id` different from
`$HERMES_SESSION_ID` is refused, and a verified card records
`session_verified: 1`.

An empty `session_id` is still allowed: a card from a script or a job has no
session to ping, and the answer stays in the flow. `audit` flags it as
`missing_session`, just as before.

### Consent for recovery

A recovery run for an ended session is a new, billable Hermes turn. It starts
only when the answer carried `allow_recovery: true` (the checkbox in the
Desktop panel or the mobile page, off by default; the CLI has no such flag).
Consent is the user's and is accepted only from a user surface (`desktop` or
`mobile`; recorded as `consent_recovery_via`), and each surface records itself:
the Desktop API always records `desktop`, the phone page `mobile`, and a CLI
answer is always recorded as `cli`, which cannot consent. Without consent the
card ends as `undeliverable` with `recovery_not_consented`, and nothing is
billed.

`scripts/recover-card.py`, the manual operator tool for a stranded card that
already failed delivery, refuses to run without `--consent-recovery`, and only
takes an answered card whose delivery failed and that still has its session and
is not closed. It claims the card out of the queue first (so nothing else runs
it), records that consent as `consent_recovery_via = operator`, reverts the
consent and restores the card if the run fails or is not recorded, and treats
the card's answer text as an answer, never as consent. A claim left behind by a
crashed operator run is reaped back as undeliverable with the consent reverted,
so a later attempt needs a fresh decision. Surface consent must be the JSON
boolean `true`, not a string such as `"false"`.

### Closing an answered card without delivery

`dismiss` closes only open or parked cards. An answered card that can never be
delivered is closed explicitly:

```bash
mono-flow close c1a2b3c4d5e6f \
  --reason "The session ended before the answer; verified in state.db."
```

The close preserves `answer`, `answered_at`, `delivery_state`,
`delivery_error` and the whole `card_events` history, writes `closed_at` and
`close_reason` and adds a `closed` row to the history. The card then leaves the
audit list `delivery_undeliverable` and no longer counts in
`pending_delivery`, `failed_delivery` or `undeliverable_delivery`; `summary`
counts it under `closed` instead. A closed card is never pinged and `retry`
refuses it.

### The information floor

A card that cannot be answered is noise in the flow, not a card. A card is
therefore refused when:

- `question` contains no `?`, that is, it is a status line or a notice instead
  of a question;
- `context` is shorter than 40 characters, regardless of the number of options
  — then the material the reader needs to answer is missing, and the card
  becomes a question they have to guess at;
- `single_reason` is shorter than 20 characters or only repeats the question;
- any text field is longer than its cap. The field is refused instead of being
  truncated silently, because a question cut mid-sentence loses exactly the
  information the card exists to carry.

A bulk notice, status report or reminder belongs in the session's thread or in
the notice channel, never in the flow.

## Verify

```bash
scripts/verify.sh
```

The verifier is isolated: it touches no live database, no network and no
Hermes runtime.

## Requirements

Hermes Agent 1.0.3 or newer with Hermes Desktop (`requires_hermes: ">=1.0.3"`
in `plugin.yaml`). The backend runs in the plugin host and the desktop half uses
the Desktop plugin SDK.

## Install

Desktop, from a clean `main` at the expected revision:

```bash
scripts/install-desktop.sh \
  --expect-host "$(hostname)" \
  --expect-user "$(id -un)" \
  --profile <profile> \
  --expect-revision "$(git rev-parse HEAD)" \
  --expect-remote "filipkillander/mono-flow"
```

Backend, via the Hermes plugin install:

```bash
hermes -p <profile> plugins install https://github.com/filipkillander/mono-flow --ref <sha> --enable
```

The CLI on the same host:

```bash
scripts/install-cli.sh
```

The mobile view on the same host:

```bash
scripts/install-mobile.sh
```

It installs a LaunchAgent on `127.0.0.1:8943`, creates a venv and installs
`pywebpush` into it from PyPI (`pip install`), generates VAPID keys (0600) and
writes its own token to `~/.hermes/mono-flow/mobile_token` (0600). The script
resolves the flow library from `MONO_FLOW_LIB`, this checkout's `lib/`, or an
installed copy, in that order.

Expose the port through your own TLS-terminating reverse proxy (for example
Tailscale Serve) and keep the resulting URL private: it is the only way in. The
mobile view uses the same `flow.db` as Desktop. An answer from there goes
through the same delivery heartbeat and can ping back to the session.

Upgrading an existing 0.6.x install to 0.7.0: the recovery notice target is no
longer compiled in. Set `MONO_FLOW_NOTIFY_CHANNEL` (for example
`discord:<channel-id>`) in the environment of the process that runs the
delivery heartbeat if you want recovery notices; unset means none are sent.

## Configuration

Every setting is an environment variable; nothing personal is compiled in.

| Variable | Default | Meaning |
|---|---|---|
| `MONO_FLOW_ROOT` | `~/.hermes` | Hermes root the store and profile ledgers are found under |
| `MONO_FLOW_DB` | the active profile's store | Path to the store; default is `<profile home>/mono-flow/flow.db` for the active profile (`~/.hermes/profiles/<profile>/mono-flow/flow.db`, or `~/.hermes/mono-flow/flow.db` for the default profile) |
| `MONO_FLOW_PROFILE` | active profile | Profile `install-mobile.sh` serves; resolved from this, or `HERMES_SESSION_PROFILE`, or Hermes' `active_profile` record |
| `MONO_FLOW_PROFILES_ROOT` | `<root>/profiles` | Where per-profile `state.db` ledgers live |
| `MONO_FLOW_NOTIFY_CHANNEL` | unset | Optional `hermes send --to` target for recovery notices (for example `discord:<channel-id>`). Unset means no notice is sent. |
| `MONO_FLOW_VAPID_SUBJECT` | this repository's URL | VAPID `sub` claim for Web Push |
| `MONO_FLOW_LIB` | discovered | Directory holding `mono_flow_core.py` for the mobile server and installer |
| `MONO_FLOW_HTTPS_HOST_SUFFIXES` | unset | Comma-separated host suffixes treated as HTTPS, in addition to `X-Forwarded-Proto: https` |
| `MONO_FLOW_TICK` | `60` | Delivery heartbeat interval in seconds (minimum 15) |
| `MONO_FLOW_RUN_TIMEOUT` | `1800` | Maximum seconds a delivery attempt may take |
| `MONO_FLOW_RECOVERY_TIMEOUT` | `240` | Maximum seconds for a recovery session run (minimum 60) |
| `MONO_FLOW_ADMISSION_TIMEOUT` | `1800` | Seconds to wait for the session to show the delivered prompt before retrying admission (minimum 60) |
| `MONO_FLOW_ADMISSION_RETRIES` | `2` | Retries before a card becomes undeliverable |
| `MONO_FLOW_DISABLE_DELIVERY` | unset | `1` turns the delivery heartbeat into a no-op |
| `MONO_FLOW_DELIVERY_PYTHON` | discovered | Interpreter for the delivery child: first `~/.hermes/installs/*/environments/*/venv/bin/python` that can `import ruamel` (probed with a subprocess), else `python3` on `PATH` |
| `MONO_FLOW_PYTHON` | discovered | Interpreter the mobile installer uses to create its venv |
| `MONO_FLOW_MOBILE_PORT` | `8943` | Loopback port for the mobile mirror (also `--port`) |
| `MONO_FLOW_PUSH_POLL` | `20` | Seconds between Web Push scans of the store (minimum 5) |
| `MONO_FLOW_PUSH_DISABLED` | unset | `1` disables the Web Push notifier |
| `MONO_FLOW_REEXEC` | set by the server | Internal guard against re-exec loops |

The plugin also reads the usual Hermes variables the way a Hermes plugin does:
`HERMES_ROOT`, `HERMES_AGENT_HOME`, `HERMES_HOME`, `HERMES_PROFILE`,
`HERMES_SESSION_PROFILE`, `HERMES_SESSION_ID` and `HERMES_SESSION_SOURCE`.

## PWA notifications

Requirements: iOS 16.4 or later, the same HTTPS link and the page added to the
Home Screen. The Safari tab cannot even ask for notification permission.

1. Open the link in Safari and choose **Share -> Add to Home Screen**.
2. Open Mono-flow from the icon.
3. Tap the **bell** to the left of the refresh button and allow.
4. Post a test card with the CLI (`mono-flow notify ...` or `mono-flow post ...`).
   The notification should arrive even when the app is closed.

On an ordinary desktop browser, for example Chrome on a laptop, the same bell
works without a Home Screen. There it is enough to click and allow
notifications.

The server reads the profile's `flow.db` every 20 seconds and sends only for new
open cards. The notification shows the topic, not the question, so customer text
does not end up on the lock screen. It dedupes per card id, tries five times and
removes a subscription that answers 404/410. The VAPID private key and the
device list live 0600 in the profile's store directory
(`~/.hermes/profiles/<profile>/mono-flow/`, or `~/.hermes/mono-flow/` for the
default profile). If you remove the icon from the Home Screen the subscription
dies; add it again and enable again.

## Time and drafts

Every card shows when it was created with date and time, `YYYY-MM-DD HH:MM`.
Hovering shows the age. An answered card also shows when the answer arrived.

The free text in an answer is preserved when the list refreshes, when you switch
tabs and when the app re-renders. The field also keeps the caret. The draft is
cleared only after the server has accepted the answer.

## Card in its own tab

Cmd- or Ctrl-click on a card opens the card in a new tab. A right-click shows
**Open in new tab** and **Open in its own window**. The focused view lives at
`/card/<id>`, shows only that card and has a way back to the whole flow. The
same link works in the PWA because it uses the same cookie.

## Keyboard

In both the Desktop view and the web app you can navigate the flow without a
mouse:

- **↑ / ↓** moves focus between open cards.
- **1-9** selects the corresponding option on the focused card.
- **Enter** sends the answer.
- **Esc** leaves the free-text field and returns to card navigation.

The free-text field keeps normal text input. There **⌘Enter** sends the answer.

Install the backend in every profile whose Desktop should be able to open the
flow. Each profile has its own store, its own queue and its own worker, so the
flow you see is the flow of the profile you are connected to; use
`mono-flow migrate-store --from <legacy flow.db>` once to bring an earlier
shared store's rows for this profile across.

## Boundaries and disclosures

What a user should know before installing:

- **Local data it reads and writes.** One SQLite store per profile at
  `<profile home>/mono-flow/flow.db`, plus an optional `principals.json` beside
  it naming the chat identities that are the human's own. It also reads profile
  session ledgers (`~/.hermes/profiles/<profile>/state.db`, and
  `~/.hermes/state.db` for the default profile; read-only): `sessions.id`,
  `sessions.source` and `sessions.session_key` to validate and label a card, and
  `messages` to confirm an answer was admitted. It never rewrites a session
  transcript.
- **An answer never lands in someone else's chat.** A card's session is where
  the question came from, which is not always the person running the flow. When
  that session is a chat source (photon, iMessage, sms, Discord, WhatsApp,
  Signal, Telegram, Slack, Teams, Matrix) whose peer is not listed in
  `principals.json`, the answer is redirected into the most recent attended
  (non-chat) session instead, the card records `delivery_target`, and the
  confirmation proof is read from that session. Without an attended session the
  card ends `undeliverable`; nothing is written into the other person's thread.
- **How an answer is delivered.** The heartbeat (inside the backend, every
  `MONO_FLOW_TICK` seconds) calls Hermes' attended dashboard websocket
  (`session.resume` + `prompt.submit`) with the dashboard's own loopback session
  token, read from the Hermes dashboard page (`GET http://127.0.0.1:<port>/`),
  so the answer lands in the session that created the card. When the desktop
  does not answer (no token, unreachable or another runtime owns the turn) the
  delivery falls back to the Hermes local gateway client
  (`hermes_cli.gateway_client.connect_gateway`, loopback websocket). If the
  target session has ended, the recovery path starts a new Hermes run as a
  subprocess: `hermes -p <profile> -z <prompt>` (cwd: the profile's workspace).
  That is a new, billable Hermes turn and it starts **only when the answer gave
  explicit consent** (`allow_recovery`); otherwise the card ends as
  `undeliverable`/`recovery_not_consented`. A recovery notice may go to the
  optional `MONO_FLOW_NOTIFY_CHANNEL` target via `hermes send`.
- **Profile-scoped child environment.** The delivery helper and the recovery
  command build the child environment from a strict allowlist (`core.child_env`):
  `PATH`, `HOME`, `TMPDIR`/`TEMP`/`TMP`, locale, `TERM`, `SSL_CERT_FILE`,
  `USER`, `LOGNAME`, `SHELL`, `LANG`, plus `HERMES_HOME`, `HERMES_PROFILE`,
  `HERMES_QUIET` and the plugin's own `MONO_FLOW_*` settings. `HERMES_HOME`
  points at the target profile and is the Hermes root for the default profile;
  provider keys, service tokens and the launcher's session variables are not
  inherited. Verified with two profiles.
- **Consent and profile scope.** A card belongs to the active profile; a card
  for another profile needs `consent_cross_profile`, its own session verified in
  that profile, and lands in that profile's own store, where its answer is
  delivered; it cannot carry a picture. A card without a verified session is
  marked `unbound`. Recovery consent is accepted only from a user surface
  (`desktop` or `mobile`) and is recorded with `consent_recovery_via`; the
  surface records itself (Desktop API `desktop`, phone page `mobile`, CLI
  `cli`), so a CLI answer cannot consent. The operator tool `recover-card.py`
  requires `--consent-recovery` and only runs on a card that already failed
  delivery.
- **Private core imports.** `scripts/deliver_ws.py` imports
  `hermes_cli.gateway_client` (`GatewayClient`, `GatewayClientError`,
  `GatewayRPCError`, `connect_gateway`). `hermes plugins validate` reports the
  catalog rule 9 warning for these; they can change between Hermes releases.
- **Process inspection.** To find the loopback dashboard port it runs
  `ps -Ao pid=,command=` and reads the command line of running processes.
- **Interpreter discovery.** Delivery runs its child with the first
  `~/.hermes/installs/*/environments/*/venv/bin/python` that can `import ruamel`
  (probed with a short subprocess; overridable with
  `MONO_FLOW_DELIVERY_PYTHON`), else `python3` on `PATH`, because it needs
  Hermes' own packages including `websockets`.
- **Background work.** The delivery heartbeat runs inside the plugin backend.
  `bin/mono-flow-delivery` (installed by `scripts/install-cli.sh`, which
  registers no service) is an alternative supervised worker holding
  `delivery.lock` that an operator can run under their own process supervisor.
  The optional mobile mirror (`scripts/install-mobile.sh`) installs a LaunchAgent
  on `127.0.0.1:8943` for the resolved profile's store and re-execs into its own
  venv on start; the installer runs `pip install pywebpush` from PyPI. The
  installer scripts read the Hermes home (`active_profile`, `config.yaml`) and
  `install-desktop.sh` runs `git ls-remote origin`.
- **Network calls.** No third-party calls except optional Web Push messages to
  the endpoint the browser issued when the user subscribed (an Apple, Mozilla
  or Chrome push service — the destination is chosen by the browser at
  subscription time, not by this plugin), only when the phone mirror is set up
  and notifications are enabled. Optional chat notice via `hermes send --to` to
  the configured target is an external delivery when set; unset sends nothing.
  Delivery to the desktop uses the loopback dashboard or the loopback gateway.
- **Desktop surfaces.** The Desktop page registers a route and a sidebar entry
  through the plugin SDK (`ROUTES_AREA`, `SIDEBAR_NAV_AREA`). There is no
  palette command and no SDK keybind; keyboard handling lives in the page, and
  the strings are English only.
- **Credentials.** The mobile access token, VAPID key pair and push
  subscriptions are generated locally under the profile's store directory
  (0600) and are never in this repository or in a card.
- **A card holds questions and answers, not whole sessions.** The transcript
  stays in Hermes `state.db`. No secrets, tokens or private file paths belong
  in a card.
- **An answer is an instruction to the session, not a new permission.**
  Physical or external effects follow the session's normal approval contract.
- **Another machine has its own store** until an explicit remote route exists.
  No silent sync between hosts.
- **The mobile view is private-network-only and token-protected.** The link is
  a secret: it must not be published, and a public tunnel is never the right
  way for it. Push is outbound only to the browser push service; it opens no
  new ingress.
