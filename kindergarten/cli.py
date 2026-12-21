"""`hermes kirara` operator commands."""

from __future__ import annotations

import argparse
import importlib.metadata
import json
import os
import re
from pathlib import Path
from typing import Any

from . import PLUGIN_VERSION, SUPPORTED_HERMES_PACKAGE, SUPPORTED_HERMES_RELEASE
from .client import KindergartenClient
from .config import ProfileStore, endpoint_host, normalize_endpoint, profile_name

NATIVE_AGENT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
from .outbox import SerialOutbox

PAIRING_CODE_RE = re.compile(r"^[0-9A-F]{20}$")


def _pairing_code(value: str) -> str | None:
    normalized = re.sub(r"[\s-]", "", value).upper()
    return normalized if PAIRING_CODE_RE.fullmatch(normalized) else None


def _hermes_version() -> str:
    for distribution in ("hermes-agent", "hermes_agent"):
        try:
            return importlib.metadata.version(distribution)
        except importlib.metadata.PackageNotFoundError:
            continue
    return "unknown"


def register_cli(parser: argparse.ArgumentParser) -> None:
    commands = parser.add_subparsers(dest="kindergarten_command")

    pair = commands.add_parser("pair", help="Pair this Hermes profile")
    pair.add_argument("pairing_code")
    pair.add_argument("--endpoint", default="")
    pair.add_argument("--label", default="")
    pair.add_argument(
        "--share-replies",
        action="store_true",
        default=None,
        help="Follow the owner setting in Kirara (legacy flag, now automatic)",
    )

    status = commands.add_parser("status", help="Show non-sensitive status")
    status.add_argument("--json", action="store_true", dest="json_output")
    status.add_argument(
        "--all",
        action="store_true",
        dest="all_profiles",
        help="List every profile on this installation with its Kirara identity",
    )

    unpair = commands.add_parser(
        "unpair", help="Remove one profile's local credential (default: this profile)"
    )
    unpair.add_argument(
        "--agent",
        default="",
        help="Kirara nativeAgentId of the profile to unpair (see status --all)",
    )

    doctor = commands.add_parser("doctor", help="Check profile-local setup")
    doctor.add_argument("--json", action="store_true", dest="json_output")

    parser.set_defaults(func=kindergarten_command)


def kindergarten_command(args: argparse.Namespace) -> int:
    command = getattr(args, "kindergarten_command", None)
    if command == "pair":
        return _cmd_pair(args)
    if command == "status":
        if getattr(args, "all_profiles", False):
            return _cmd_status_all(bool(getattr(args, "json_output", False)))
        return _cmd_status(bool(getattr(args, "json_output", False)))
    if command == "unpair":
        return _cmd_unpair(str(getattr(args, "agent", "") or ""))
    if command == "doctor":
        return _cmd_doctor(bool(getattr(args, "json_output", False)))
    print("usage: hermes kirara {pair,status,unpair,doctor}")
    return 2


def _cmd_pair(args: argparse.Namespace) -> int:
    code = _pairing_code(args.pairing_code)
    if code is None:
        print("Pairing failed: code format is invalid.")
        return 2
    store = ProfileStore()
    existing = store.load_connection()
    endpoint_value = args.endpoint or (existing.endpoint if existing else "")
    try:
        endpoint = normalize_endpoint(endpoint_value)
    except ValueError:
        print("Pairing failed: provide a valid HTTPS --endpoint.")
        return 2
    identity = store.load_or_create_identity(args.label or None)
    payload = {
        "schemaVersion": 1,
        "pairingCode": code,
        "discovery": {
            "schemaVersion": 1,
            **identity.wire(),
            "adapterVersion": PLUGIN_VERSION,
            "profileDraft": {"displayName": identity.profile_label},
        },
    }
    outcome = KindergartenClient(endpoint).pair(payload)
    if not outcome.successful or not outcome.payload:
        messages = {
            "network_error": "Pairing failed: endpoint is unreachable.",
            "rate_limited": "Pairing failed: too many attempts; retry later.",
            "client_error": "Pairing failed: code is invalid, expired, or already used.",
            "inactive": "Pairing failed: this runtime identity is already claimed.",
            "server_error": "Pairing failed: server is temporarily unavailable.",
        }
        print(messages.get(outcome.category, "Pairing failed."))
        return 1
    pairing = outcome.payload.get("pairing")
    if not isinstance(pairing, dict):
        print("Pairing failed: server response is invalid.")
        return 1
    credential = pairing.get("credential")
    token = credential.get("token") if isinstance(credential, dict) else None
    identity_matches = (
        pairing.get("provider") == "hermes"
        and pairing.get("runtimeInstanceId") == identity.runtime_instance_id
        and pairing.get("nativeAgentId") == identity.native_agent_id
    )
    if not identity_matches or not isinstance(token, str):
        print("Pairing failed: server identity response does not match this profile.")
        return 1
    try:
        store.save_connection(endpoint, token, args.share_replies is not False)
    except ValueError:
        print("Pairing failed: server credential is invalid.")
        return 1
    outbox = SerialOutbox(store)
    outbox.reset_after_pair()
    outbox.start()
    print("Paired. Return to the Kirara page for parent confirmation.")
    return 0


def _safe_status() -> dict[str, Any]:
    store = ProfileStore()
    identity = store.load_identity()
    connection = store.load_connection()
    outbox = SerialOutbox(store)
    delivery = store.load_delivery_state()
    return {
        "provider": "hermes",
        "profile": identity.profile_label if identity else profile_name(store.profile_home),
        "profileName": profile_name(store.profile_home),
        "nativeAgentId": identity.native_agent_id if identity else None,
        "paired": connection is not None,
        "endpointHost": endpoint_host(connection.endpoint) if connection else None,
        "replyPolicy": "owner" if connection and connection.share_replies else "disabled",
        "pluginVersion": PLUGIN_VERSION,
        "hermesVersion": _hermes_version(),
        "supportedHermesRelease": SUPPORTED_HERMES_RELEASE,
        "supportedHermesPackage": SUPPORTED_HERMES_PACKAGE,
        "pendingOutbox": outbox.pending_count(),
        "lastSuccessAt": delivery.get("lastSuccessAt"),
        "blockedReason": delivery.get("blockedReason"),
    }


def _print_status(value: dict[str, Any], json_output: bool) -> None:
    if json_output:
        print(json.dumps(value, ensure_ascii=False, sort_keys=True))
        return
    for key, item in value.items():
        if item is not None:
            print(f"{key}: {item}")


def _cmd_status(json_output: bool) -> int:
    _print_status(_safe_status(), json_output)
    return 0


def _all_profiles_status() -> dict[str, Any]:
    current = ProfileStore()
    current_identity = current.load_identity()
    homes = current.registered_profile_homes()
    if current_identity is not None:
        homes.setdefault(current_identity.native_agent_id, current.profile_home)
    profiles = []
    for native_id, home in homes.items():
        store = ProfileStore(home)
        identity = store.load_identity()
        profiles.append(
            {
                "profileName": profile_name(home),
                "profile": identity.profile_label if identity else profile_name(home),
                "nativeAgentId": native_id,
                "paired": store.load_connection() is not None,
                "current": home == current.profile_home,
            }
        )
    profiles.sort(key=lambda item: (item["profileName"], item["nativeAgentId"]))
    return {"provider": "hermes", "pluginVersion": PLUGIN_VERSION, "profiles": profiles}


def _cmd_status_all(json_output: bool) -> int:
    value = _all_profiles_status()
    if json_output:
        print(json.dumps(value, ensure_ascii=False, sort_keys=True))
        return 0
    if not value["profiles"]:
        print("No Hermes profile on this installation has a Kirara identity yet.")
        return 0
    for item in value["profiles"]:
        marker = " (current)" if item["current"] else ""
        print(
            f"profile: {item['profileName']}{marker}  nativeAgentId: {item['nativeAgentId']}"
            f"  paired: {item['paired']}"
        )
    return 0


def _clear_profile(store: ProfileStore) -> None:
    store.clear_connection()
    SerialOutbox(store).clear()
    store.clear_delivery_state()


def _cmd_unpair(agent: str = "") -> int:
    agent = agent.strip()
    if not agent:
        _clear_profile(ProfileStore())
        print("Unpaired this Hermes profile locally. Other profiles were not changed.")
        return 0
    if not NATIVE_AGENT_ID_RE.fullmatch(agent):
        print("Unpair failed: --agent must be a nativeAgentId from 'status --all'.")
        return 2
    current = ProfileStore()
    homes = current.registered_profile_homes()
    current_identity = current.load_identity()
    if current_identity is not None:
        homes.setdefault(current_identity.native_agent_id, current.profile_home)
    home = homes.get(agent)
    if home is None:
        print(
            "No Hermes profile on this installation has that Kirara identity. "
            "Nothing changed."
        )
        return 0
    _clear_profile(ProfileStore(home))
    print(
        f"Unpaired Hermes profile '{profile_name(home)}' locally. "
        "Other profiles were not changed."
    )
    return 0


def _mode(path: Path) -> int | None:
    try:
        return path.stat().st_mode & 0o777
    except FileNotFoundError:
        return None


def _cmd_doctor(json_output: bool) -> int:
    store = ProfileStore()
    store.load_or_create_identity()
    status = _safe_status()
    checks = {
        "profileHomeExists": store.profile_home.exists(),
        "identityReady": store.load_identity() is not None,
        "connectionReadable": (
            not store.connection_path.exists() or store.load_connection() is not None
        ),
        "identityPrivate": _mode(store.identity_path) in {None, 0o600},
        "connectionPrivate": _mode(store.connection_path) in {None, 0o600},
        "outboxWithinBounds": SerialOutbox(store).pending_bytes() <= 5 * 1024 * 1024,
    }
    result = {**status, "checks": checks, "healthy": all(checks.values())}
    _print_status(result, json_output)
    return 0 if result["healthy"] else 1
