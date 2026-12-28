# Review checklist for a release or an upstream catalog PR

A catalog PR is reviewed in two passes: first a bot verifies the pin against the
gates, then a maintainer reads the source for trust. The gates cannot tell
whether the description is true, and they do not test isolation. This list is
what a human reviewer looks for, in the order they look.

## Claims must match the pinned commit

- [ ] Read every surface claim in the PR body, the catalog entry, the README
      and the CHANGELOG against the pinned source, line by line:
      which plugin SDK areas are imported and registered, whether palette
      commands or keybinds exist, which locale strings exist.
- [ ] Read every "data read" claim against the queries: which tables, which
      columns. Never name a table or state (for example "turn-lease") that no
      query touches.
- [ ] List every way an answer can leave the plugin: dashboard websocket,
      local gateway fallback, recovery subprocess, optional chat notice.
      A fallback path is a delivery path and must be disclosed even when the
      primary path is the usual one.
- [ ] Name the destination of every outbound message, including push: the
      browser's push endpoint, chosen at subscription time.
- [ ] When the version bumps, re-read the whole disclosure again; it is easy to
      keep a sentence from the previous release.

## Isolation and consent

- [ ] A child process started for another profile gets a profile-scoped
      environment from an allowlist (`core.child_env`). Setting `HERMES_HOME`
      does not remove inherited provider keys, service tokens or the launcher's
      session variables.
- [ ] Both hops that spawn a child (delivery helper and recovery command) use
      the same allowlist. A test starts them with secrets in the launcher env
      and asserts the child env does not have them.
- [ ] A test runs two profiles end to end and asserts two different profile
      homes and two different stores.
- [ ] The queue and the worker default to the active profile. A cross-profile
      claim returns nothing.
- [ ] A card is bound to the session that posts it (`$HERMES_SESSION_ID`) and
      verified against that profile's ledger.
- [ ] Anything that spends money (a recovery run is a new billable turn) or
      reaches another profile requires explicit, per-answer consent, off by
      default, and the decline path leaves an honest terminal state.

## Pin and evidence

- [ ] The PR pins the exact commit that was tested. After any change, bump the
      pin and rerun the full verifier.
- [ ] `scripts/verify.sh` and `hermes plugins validate .` pass at that commit,
      and the output is copied into the PR comment.
- [ ] Do not treat a bot VERIFIED verdict as approval: it checks gates, not
      disclosure wording or threat model.
- [ ] Reply in the PR thread after the fix is pushed, pointing at the pin and
      the new tests. Do not reply before the pin is updated.
