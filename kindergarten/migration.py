"""Carry a 0.1.x `oc-kindergarten` pairing over to the `kirara` location.

0.1.x kept its files under ``<profile>/kindergarten/`` and
``<installation>/kindergarten/``. The server recognises an Agent by its token,
runtime instance ID and nativeAgentId, so copying those exactly keeps the same
Agent without a new pairing code. Nothing here prints or logs a credential.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .config import (
    RUNTIME_ID_RE,
    TOKEN_RE,
    ProfileStore,
    _read_json,
    get_installation_home,
    normalize_endpoint,
    profile_name,
    registry_lock,
    rewrite_legacy_host,
    write_private_json,
)

LEGACY_PLUGIN_NAME = "oc-kindergarten"
LEGACY_DIR_NAME = "kindergarten"
MARKER_NAME = "migration.json"
_LEGACY_NAME_RE = re.compile(r"^name:\s*['\"]?oc-kindergarten['\"]?\s*$", re.MULTILINE)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def legacy_profile_dir(profile_home: Path) -> Path:
    return profile_home / LEGACY_DIR_NAME


def legacy_installation_dir(profile_home: Path) -> Path:
    return get_installation_home(profile_home) / LEGACY_DIR_NAME


def marker_path(store: ProfileStore) -> Path:
    return store.profile_dir / MARKER_NAME


def read_legacy_pairing(profile_home: Path) -> dict[str, Any] | None:
    """Return the 0.1.x pairing of one profile if it is complete and consistent."""
    instance = _read_json(legacy_installation_dir(profile_home) / "instance.json") or {}
    identity = _read_json(legacy_profile_dir(profile_home) / "identity.json") or {}
    connection = _read_json(legacy_profile_dir(profile_home) / "connection.json") or {}
    runtime_id = instance.get("runtimeInstanceId")
    native_id = identity.get("nativeAgentId")
    label = identity.get("profileLabel")
    endpoint = connection.get("endpoint")
    token = connection.get("token")
    paired_at = connection.get("pairedAt")
    if not (
        isinstance(runtime_id, str)
        and RUNTIME_ID_RE.fullmatch(runtime_id)
        and isinstance(native_id, str)
        and RUNTIME_ID_RE.fullmatch(native_id)
        and isinstance(endpoint, str)
        and isinstance(token, str)
        and TOKEN_RE.fullmatch(token)
        and isinstance(paired_at, str)
        and connection.get("runtimeInstanceId") == runtime_id
        and connection.get("nativeAgentId") == native_id
    ):
        return None
    endpoint, old_host, new_host = rewrite_legacy_host(endpoint)
    try:
        normalize_endpoint(endpoint)
    except ValueError:
        return None
    if not isinstance(label, str) or not label.strip():
        label = profile_name(profile_home)
    return {
        "endpointRewrite": f"{old_host} -> {new_host}" if old_host else None,
        "runtimeInstanceId": runtime_id,
        "nativeAgentId": native_id,
        "profileLabel": label.strip()[:48],
        "connection": {
            "schemaVersion": 1,
            "endpoint": endpoint,
            "token": token,
            "pairedAt": paired_at,
            "shareReplies": bool(connection.get("shareReplies", False)),
            "runtimeInstanceId": runtime_id,
            "nativeAgentId": native_id,
        },
    }


def scrub_legacy_outbox(profile_home: Path, dry_run: bool = False) -> int:
    """Remove plaintext reply previews that 0.1.x may have left in its queue.

    The queue itself stays where it is and is never copied: the events are
    stale, and the old plugin may still be installed for a rollback.
    """
    outbox = legacy_profile_dir(profile_home) / "outbox"
    try:
        paths = sorted(outbox.glob("*.json"))
    except OSError:
        return 0
    scrubbed = 0
    for path in paths:
        item = _read_json(path)
        payload = item.get("payload") if item else None
        data = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(data, dict) or "messageContent" not in data:
            continue
        scrubbed += 1
        if dry_run:
            continue
        del data["messageContent"]
        try:
            write_private_json(path, item)
        except OSError:
            scrubbed -= 1
    return scrubbed


def legacy_plugin_state(profile_home: Path) -> str:
    """absent | enabled | disabled | unknown for the 0.1.x plugin in this profile."""
    plugins_dir = profile_home / "plugins"
    installed = False
    try:
        candidates = [plugins_dir / LEGACY_PLUGIN_NAME, *sorted(plugins_dir.iterdir())]
    except OSError:
        candidates = []
    for candidate in candidates:
        try:
            text = (candidate / "plugin.yaml").read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        if _LEGACY_NAME_RE.search(text):
            installed = True
            break
    if not installed:
        return "absent"
    try:
        import yaml  # Hermes depends on PyYAML for config.yaml

        config = yaml.safe_load((profile_home / "config.yaml").read_text(encoding="utf-8"))
    except Exception:
        return "unknown"
    plugins = config.get("plugins") if isinstance(config, dict) else None
    if not isinstance(plugins, dict):
        return "unknown"
    disabled = plugins.get("disabled")
    enabled = plugins.get("enabled")
    if isinstance(disabled, list) and LEGACY_PLUGIN_NAME in disabled:
        return "disabled"
    if isinstance(enabled, list):
        return "enabled" if LEGACY_PLUGIN_NAME in enabled else "disabled"
    return "unknown"


def _register_identity(store: ProfileStore, native_id: str) -> None:
    location = str(store.identity_path.resolve())
    with registry_lock(store.profile_registry_path):
        registry = _read_json(store.profile_registry_path) or {}
        profiles = registry.get("profiles")
        if not isinstance(profiles, dict):
            profiles = {}
        profiles = {
            key: value
            for key, value in profiles.items()
            if isinstance(key, str) and isinstance(value, str) and value != location
        }
        profiles[native_id] = location
        write_private_json(
            store.profile_registry_path, {"schemaVersion": 1, "profiles": profiles}
        )


def write_marker(store: ProfileStore, status: str, native_id: str | None = None) -> None:
    """Record that the 0.1.x pairing must not be imported again without --force.

    status: migrated | skipped (this profile had its own pairing) | unpaired.
    """
    if _read_json(marker_path(store)) is not None:
        return
    value: dict[str, Any] = {
        "schemaVersion": 1,
        "source": LEGACY_PLUGIN_NAME,
        "status": status,
        "recordedAt": _utc_now(),
    }
    if native_id:
        value["nativeAgentId"] = native_id
    write_private_json(marker_path(store), value)


def _owned_by_this_profile(profile_home: Path, native_id: str) -> bool:
    """False if 0.1.x registered this identity to another profile (a copied dir)."""
    registry = _read_json(legacy_installation_dir(profile_home) / "profiles.json") or {}
    entries = registry.get("profiles")
    location = entries.get(native_id) if isinstance(entries, dict) else None
    if not isinstance(location, str):
        return True
    own = (legacy_profile_dir(profile_home) / "identity.json").resolve()
    try:
        return Path(location).resolve() == own
    except OSError:
        return False


def migrate_profile(
    store: ProfileStore, dry_run: bool = False, force: bool = False
) -> dict[str, Any]:
    """Copy one profile's 0.1.x pairing if this profile has none of its own.

    After a migration a marker stops it from running again, so a later local
    unpair is not undone on the next start; `force` ignores only that marker.

    status: migrated | ready (dry run) | migrated_earlier | skipped_earlier |
    already_paired | no_legacy_pairing | conflict | failed. Never contains secrets.
    """
    result: dict[str, Any] = {
        "profileName": profile_name(store.profile_home),
        "nativeAgentId": None,
        "status": "no_legacy_pairing",
        "legacyPreviewsScrubbed": 0,
        "legacyPlugin": legacy_plugin_state(store.profile_home),
    }
    if legacy_profile_dir(store.profile_home).exists():
        result["legacyPreviewsScrubbed"] = scrub_legacy_outbox(store.profile_home, dry_run)
    marker = _read_json(marker_path(store))
    current = store.load_connection()
    if current is not None:
        identity = store.load_identity()
        result["nativeAgentId"] = identity.native_agent_id if identity else None
        if marker is not None and marker.get("status", "migrated") == "migrated":
            result["status"] = "migrated_earlier"
            return result
        result["status"] = "already_paired"
        if not dry_run:
            # The old pairing stays unused for good, so a later local unpair
            # is not undone by importing it on the next start.
            write_marker(store, "skipped", result["nativeAgentId"])
        return result
    if marker is not None and not force:
        result["status"] = (
            "migrated_earlier"
            if marker.get("status", "migrated") == "migrated"
            else "skipped_earlier"
        )
        if isinstance(marker.get("nativeAgentId"), str):
            result["nativeAgentId"] = marker["nativeAgentId"]
        return result
    legacy = read_legacy_pairing(store.profile_home)
    if legacy is None:
        return result
    native_id = legacy["nativeAgentId"]
    result["nativeAgentId"] = native_id
    if legacy["endpointRewrite"]:
        result["endpointRewrite"] = legacy["endpointRewrite"]
    owner = store.registered_profile_homes().get(native_id)
    if (
        owner is not None and owner.resolve() != store.profile_home.resolve()
    ) or not _owned_by_this_profile(store.profile_home, native_id):
        # Another profile uses this identity (new registry), or 0.1.x registered
        # it to another profile, so these files are a copy: never take them over.
        result["status"] = "conflict"
        return result
    if dry_run:
        result["status"] = "ready"
        return result

    instance = _read_json(store.instance_path) or {}
    installation_runtime_id = instance.get("runtimeInstanceId")
    if not isinstance(installation_runtime_id, str) or not installation_runtime_id:
        write_private_json(
            store.instance_path,
            {"schemaVersion": 1, "runtimeInstanceId": legacy["runtimeInstanceId"]},
        )
        installation_runtime_id = legacy["runtimeInstanceId"]
    identity_value: dict[str, Any] = {
        "schemaVersion": 1,
        "nativeAgentId": native_id,
        "profileLabel": legacy["profileLabel"],
    }
    if installation_runtime_id != legacy["runtimeInstanceId"]:
        # Another profile was already set up under the new plugin with a fresh
        # installation ID; keep this profile on the ID its credential is bound to.
        identity_value["runtimeInstanceId"] = legacy["runtimeInstanceId"]
    write_private_json(store.identity_path, identity_value)
    _register_identity(store, native_id)
    write_private_json(store.connection_path, legacy["connection"])
    if store.load_connection() is None:
        store.clear_connection()
        result["status"] = "failed"
        return result
    store.clear_delivery_state()
    try:
        marker_path(store).unlink()  # replace a skipped/unpaired marker on --force
    except FileNotFoundError:
        pass
    write_marker(store, "migrated", native_id)
    result["status"] = "migrated"
    return result


def legacy_profile_homes(store: ProfileStore) -> list[Path]:
    """Profiles that 0.1.x registered on this installation, plus the current one."""
    registry = _read_json(legacy_installation_dir(store.profile_home) / "profiles.json") or {}
    entries = registry.get("profiles")
    homes: dict[str, Path] = {str(store.profile_home.resolve()): store.profile_home}
    if isinstance(entries, dict):
        for location in entries.values():
            if not isinstance(location, str):
                continue
            identity_path = Path(location)
            if (
                identity_path.name != "identity.json"
                or identity_path.parent.name != LEGACY_DIR_NAME
            ):
                continue
            home = identity_path.parent.parent
            if home.exists():
                homes.setdefault(str(home.resolve()), home)
    return [homes[key] for key in sorted(homes)]
