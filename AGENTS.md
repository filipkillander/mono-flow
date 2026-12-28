# Mono-flow repository guide

This repository is the source for the `mono-flow` Hermes plugin: the CLI, the
Desktop panel, the backend plugin and the optional mobile mirror. Installed
copies under a Hermes home are runtime outputs, never source.

## Before editing or installing

1. Work from a clean checkout of `main`, and check that `plugin.yaml`, `VERSION`,
   `dashboard/manifest.json` and `CHANGELOG.md` agree on the version.
2. Run `scripts/verify.sh` before every commit and before installing; it must
   end with `HDA plugin verification passed: mono-flow`.
3. Run `hermes plugins validate .` when you touch `plugin.yaml`, `dashboard/` or
   the delivery scripts.
4. Install the Desktop half only through `scripts/install-desktop.sh`, the CLI
   only through `scripts/install-cli.sh`, and the backend only through
   `hermes plugins`; never copy plugin files into a profile by hand or edit
   enabled-plugin configuration directly.
5. Install the optional mobile mirror only through `scripts/install-mobile.sh`.

## Runtime data

Each profile has its own store, `<profile home>/mono-flow/flow.db` for the
active profile (override with `MONO_FLOW_DB`). It is runtime data, not source:
never commit it, never copy a real card into a test fixture, and never assume a
copy on another machine is synchronized.

## Keep disclosures in sync

`README.md` § "Boundaries and disclosures" lists what the plugin reads, spawns
and sends (profile session ledgers, dashboard loopback token, gateway fallback,
consent-gated recovery subprocess, `ps` scan, Web Push destination, optional
notice channel, profile-scoped child environment). Update that section, and the
catalog entry in `docs/catalog-entry.yaml`, when that behaviour changes.

## Review checklist before a release or an upstream catalog PR

`docs/review-checklist.md` holds the full list. In short: describe only what the
pinned source does, read the disclosure line by line against the code, prove
isolation with a two-profile test, and never pin a commit that is not the exact
one you tested.

## Do not

Do not restart Desktop or a Hermes service, change credentials or gateways, or
trigger an external or physical action from repository work without the
operator's approval. Never put secrets, tokens or real session contents in a
card, a test or a commit.
