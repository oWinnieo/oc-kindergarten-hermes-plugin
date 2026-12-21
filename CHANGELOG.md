# Changelog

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
