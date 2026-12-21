# Changelog

## 0.2.0-beta.3 (2026-12-21)

- Carry an existing 0.1.x `oc-kindergarten` pairing over to the `kirara` location on start, or with `hermes kirara migrate [--dry-run] [--all] [--force] [--json]`. Existing new pairings are never overwritten, and no new pairing code is needed.
- Remove plaintext reply previews from the old 0.1.x queue; the old queue is not copied.
- Replace the retired hosts `kindergarten-dev.rococo.dev` and `kindergarten.rococo.dev` with `dev.kirara.ing` and `kirara.ing` when migrating or loading a connection. Redirects are still refused. `status` shows the rewrite as host names only.
- Never import the old pairing after this profile had its own pairing or was unpaired locally, unless `--force` is given. Refuse to migrate files that 0.1.x registered to another profile.
- Set aside a queued event after 5 failed rounds in `outbox/quarantine/`, without reply text, so later events keep flowing. Lock the profile registry during updates.
- Warn in `status` and `doctor` while the old `oc-kindergarten` plugin is still enabled.
- Keep the delivery thread running after any failed round. Retry with backoff from 2 s up to 5 min. Show the last delivery error in `status`.
- Treat malformed HTTP responses as retryable errors, and fail closed on reply-preview consent checks.
- Add `--no-share-replies` and `hermes kirara share-replies on|off`. The local switch is on by default, matching OpenClaw, and is shown in `status`.
- Credit `oWinnieo` in the licence, and drop the private-beta wording.

## 0.2.0-beta.2 (2026-12-21)

- Require fresh owner consent before sending private reply previews. Queue status only on disk.

## 0.2.0-beta.1 (2026-12-21)

- Rename the distribution to kirara-hermes and register the kirara plugin and hermes kirara command.
- Keep previous profile files intact. A fresh pairing and owner confirmation are required for the new profile directory.

## 0.1.0-beta.2 (2026-12-07)

- `status` also prints the profile name and its non-sensitive kindergarten `nativeAgentId`.
- `status --all [--json]` lists every profile on this installation with its `nativeAgentId` and paired state, without credentials.
- `unpair --agent <nativeAgentId>` removes only the matching profile's local credential, outbox and delivery state; unknown IDs change nothing. Plain `unpair` still clears the current profile.
- A Gateway that started before the profile was paired now starts delivery on the next event, so pairing and unpairing no longer need a Gateway restart (installing or updating the plugin still does).

## 0.1.0-beta.1

- Hermes general plugin hooks for CLI and Gateway lifecycle events.
- Stable installation/profile identity and profile-scoped credential storage.
- `pair`, `status`, `unpair`, and `doctor` CLI commands.
- Serial bounded outbox, retry, 401/409 blocking, strict privacy filtering, and optional reply bubbles.
