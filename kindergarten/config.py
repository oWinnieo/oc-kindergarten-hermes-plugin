"""Profile-scoped identity and credential persistence."""

from __future__ import annotations

import contextlib
import json
import os
import re
import tempfile
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

TOKEN_RE = re.compile(r"^ockg_rt_[A-Za-z0-9_-]{43}$")
RUNTIME_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
DELIVERY_STATE_KEYS = {
    "blockedReason",
    "lastHttpStatus",
    "lastSuccessAt",
    "lastErrorAt",
    "lastErrorType",
    "lastErrorReason",
}
LAST_ERROR_KEYS = {"lastErrorAt", "lastErrorType", "lastErrorReason"}
# Retired hosts now redirect or are gone, and the client refuses redirects.
LEGACY_HOSTS = {
    "kindergarten-dev.rococo.dev": "dev.kirara.ing",
    "kindergarten.rococo.dev": "kirara.ing",
}
_LEGACY_HOST_RE = re.compile(
    r"^(https?://)(kindergarten-dev\.rococo\.dev|kindergarten\.rococo\.dev)(?=[:/?#]|$)",
    re.IGNORECASE,
)


def rewrite_legacy_host(url: str) -> tuple[str, str | None, str | None]:
    """Swap a retired host for its Kirara host; keep everything else as is.

    Returns (url, old_host, new_host); the hosts are None when nothing changed.
    """
    match = _LEGACY_HOST_RE.match(url)
    if not match:
        return url, None, None
    authority = re.split(r"[/?#]", url[len(match.group(1)):], maxsplit=1)[0]
    if "@" in authority:
        # Userinfo would make the real host something else; leave it to validation.
        return url, None, None
    old_host = match.group(2).lower()
    new_host = LEGACY_HOSTS[old_host]
    return match.group(1) + new_host + url[match.end():], old_host, new_host


def get_profile_home() -> Path:
    try:
        from hermes_constants import get_hermes_home

        return Path(get_hermes_home()).expanduser().resolve()
    except Exception:
        configured = os.environ.get("HERMES_HOME", "").strip()
        return Path(configured or "~/.hermes").expanduser().resolve()


def get_installation_home(profile_home: Path | None = None) -> Path:
    home = profile_home or get_profile_home()
    if home.parent.name == "profiles":
        return home.parent.parent
    return home


def profile_name(profile_home: Path | None = None) -> str:
    home = profile_home or get_profile_home()
    if home.parent.name == "profiles":
        return home.name
    return "default"


def normalize_endpoint(value: str) -> str:
    endpoint = value.strip().rstrip("/")
    parsed = urlparse(endpoint)
    is_local_http = parsed.scheme == "http" and parsed.hostname in {
        "127.0.0.1",
        "localhost",
        "::1",
    }
    if parsed.scheme != "https" and not is_local_http:
        raise ValueError("endpoint must use HTTPS (HTTP is allowed only for localhost)")
    if not parsed.hostname or parsed.username or parsed.password:
        raise ValueError("endpoint must be an absolute URL without embedded credentials")
    if parsed.query or parsed.fragment:
        raise ValueError("endpoint must not contain a query or fragment")
    return endpoint


def endpoint_host(endpoint: str) -> str:
    parsed = urlparse(endpoint)
    return parsed.netloc


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return None
    return value if isinstance(value, dict) else None


def write_private_json(path: Path, value: dict[str, Any]) -> None:
    """Atomically write a 0600 JSON file inside a 0700 directory."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.", dir=path.parent
    )
    temporary_path = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(value, handle, ensure_ascii=False, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary_path, 0o600)
        os.replace(temporary_path, path)
        os.chmod(path, 0o600)
    finally:
        try:
            temporary_path.unlink()
        except FileNotFoundError:
            pass


_write_private_json = write_private_json


@contextlib.contextmanager
def registry_lock(path: Path) -> Iterator[None]:
    """Serialise read-modify-write of an installation registry across processes."""
    try:
        import fcntl
    except ImportError:  # not available on Windows; best effort there
        yield
        return
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    descriptor = os.open(f"{path}.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_UN)
        finally:
            os.close(descriptor)


@dataclass(frozen=True)
class RuntimeIdentity:
    runtime_instance_id: str
    native_agent_id: str
    profile_label: str

    def wire(self) -> dict[str, str]:
        return {
            "provider": "hermes",
            "runtimeInstanceId": self.runtime_instance_id,
            "nativeAgentId": self.native_agent_id,
        }


@dataclass(frozen=True)
class Connection:
    endpoint: str
    token: str
    paired_at: str
    share_replies: bool = False


class ProfileStore:
    def __init__(self, profile_home: Path | None = None):
        self.profile_home = profile_home or get_profile_home()
        self.installation_home = get_installation_home(self.profile_home)
        self.profile_dir = self.profile_home / "kirara"
        self.instance_path = self.installation_home / "kirara" / "instance.json"
        self.profile_registry_path = (
            self.installation_home / "kirara" / "profiles.json"
        )
        self.identity_path = self.profile_dir / "identity.json"
        self.connection_path = self.profile_dir / "connection.json"
        self.outbox_dir = self.profile_dir / "outbox"
        self.delivery_state_path = self.profile_dir / "delivery-state.json"

    def load_or_create_identity(self, label: str | None = None) -> RuntimeIdentity:
        # The registry prunes entries whose identity file is missing, so the
        # registry update and this profile's identity write happen together.
        with registry_lock(self.profile_registry_path):
            return self._load_or_create_identity(label)

    def _load_or_create_identity(self, label: str | None = None) -> RuntimeIdentity:
        instance = _read_json(self.instance_path) or {}
        runtime_id = instance.get("runtimeInstanceId")
        if not isinstance(runtime_id, str) or not runtime_id:
            runtime_id = str(uuid.uuid4())
            _write_private_json(
                self.instance_path,
                {"schemaVersion": 1, "runtimeInstanceId": runtime_id},
            )

        profile = _read_json(self.identity_path) or {}
        native_id = profile.get("nativeAgentId")
        if not isinstance(native_id, str) or not native_id:
            native_id = str(uuid.uuid4())
        # Set only by the 0.1.x migration: the runtime instance ID the server
        # bound this profile's credential to, if it differs from instance.json.
        installation_runtime_id = runtime_id
        runtime_override = profile.get("runtimeInstanceId")
        if isinstance(runtime_override, str) and RUNTIME_ID_RE.fullmatch(runtime_override):
            runtime_id = runtime_override
        else:
            runtime_override = None
        identity_location = str(self.identity_path.resolve())
        cloned_profile = False
        registry = _read_json(self.profile_registry_path) or {"schemaVersion": 1}
        registered_profiles = registry.get("profiles")
        if not isinstance(registered_profiles, dict):
            registered_profiles = {}
        registered_location = registered_profiles.get(native_id)
        if (
            isinstance(registered_location, str)
            and registered_location != identity_location
            and Path(registered_location).exists()
        ):
            # A live profile already owns this ID, so this directory is a clone.
            # Rotate before reading any copied credential.
            native_id = str(uuid.uuid4())
            cloned_profile = True
            runtime_override = None
            runtime_id = installation_runtime_id
        registered_profiles = {
            key: value
            for key, value in registered_profiles.items()
            if isinstance(key, str)
            and isinstance(value, str)
            and (Path(value).exists() or key == native_id)
        }
        registered_profiles[native_id] = identity_location
        _write_private_json(
            self.profile_registry_path,
            {"schemaVersion": 1, "profiles": registered_profiles},
        )
        normalized_label = (label or profile.get("profileLabel") or profile_name(
            self.profile_home
        )).strip()
        if not normalized_label:
            normalized_label = profile_name(self.profile_home)
        normalized_label = normalized_label[:48]
        identity_value: dict[str, Any] = {
            "schemaVersion": 1,
            "nativeAgentId": native_id,
            "profileLabel": normalized_label,
        }
        if runtime_override:
            identity_value["runtimeInstanceId"] = runtime_override
        _write_private_json(self.identity_path, identity_value)
        if cloned_profile:
            for private_path in (self.connection_path, self.delivery_state_path):
                try:
                    private_path.unlink()
                except FileNotFoundError:
                    pass
            if self.outbox_dir.exists():
                for outbox_path in self.outbox_dir.glob("*.json"):
                    try:
                        outbox_path.unlink()
                    except FileNotFoundError:
                        pass
        return RuntimeIdentity(runtime_id, native_id, normalized_label)

    def registered_profile_homes(self) -> dict[str, Path]:
        """Profile homes on this installation, keyed by Kirara nativeAgentId.

        Reads only the installation registry and each profile's identity file (no
        credentials). Stale entries whose identity no longer matches are skipped.
        """
        registry = _read_json(self.profile_registry_path) or {}
        entries = registry.get("profiles")
        result: dict[str, Path] = {}
        if not isinstance(entries, dict):
            return result
        for native_id, location in entries.items():
            if not isinstance(native_id, str) or not isinstance(location, str):
                continue
            identity_path = Path(location)
            if identity_path.name != "identity.json" or identity_path.parent.name != "kirara":
                continue
            profile_home = identity_path.parent.parent
            identity = ProfileStore(profile_home).load_identity()
            if identity is not None and identity.native_agent_id == native_id:
                result[native_id] = profile_home
        return result

    def load_identity(self) -> RuntimeIdentity | None:
        instance = _read_json(self.instance_path) or {}
        profile = _read_json(self.identity_path) or {}
        runtime_id = instance.get("runtimeInstanceId")
        runtime_override = profile.get("runtimeInstanceId")
        if isinstance(runtime_override, str) and RUNTIME_ID_RE.fullmatch(runtime_override):
            runtime_id = runtime_override
        native_id = profile.get("nativeAgentId")
        label = profile.get("profileLabel")
        if not all(isinstance(value, str) and value for value in (
            runtime_id,
            native_id,
            label,
        )):
            return None
        return RuntimeIdentity(runtime_id, native_id, label)

    def save_connection(
        self,
        endpoint: str,
        token: str,
        share_replies: bool = False,
    ) -> Connection:
        normalized_endpoint = normalize_endpoint(endpoint)
        if not TOKEN_RE.fullmatch(token):
            raise ValueError("server returned an invalid runtime credential")
        connection = Connection(
            endpoint=normalized_endpoint,
            token=token,
            paired_at=datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            share_replies=bool(share_replies),
        )
        identity = self.load_or_create_identity()
        _write_private_json(
            self.connection_path,
            {
                "schemaVersion": 1,
                "endpoint": connection.endpoint,
                "token": connection.token,
                "pairedAt": connection.paired_at,
                "shareReplies": connection.share_replies,
                "runtimeInstanceId": identity.runtime_instance_id,
                "nativeAgentId": identity.native_agent_id,
            },
        )
        return connection

    def load_connection(self) -> Connection | None:
        value = _read_json(self.connection_path) or {}
        endpoint = value.get("endpoint")
        if isinstance(endpoint, str):
            endpoint = rewrite_legacy_host(endpoint)[0]
        token = value.get("token")
        paired_at = value.get("pairedAt")
        identity = self.load_identity()
        try:
            normalized_endpoint = normalize_endpoint(endpoint) if isinstance(endpoint, str) else ""
        except ValueError:
            return None
        if (
            not TOKEN_RE.fullmatch(token or "")
            or not isinstance(paired_at, str)
            or identity is None
            or value.get("runtimeInstanceId") != identity.runtime_instance_id
            or value.get("nativeAgentId") != identity.native_agent_id
        ):
            return None
        return Connection(
            normalized_endpoint,
            token,
            paired_at,
            bool(value.get("shareReplies", False)),
        )

    def endpoint_rewrite(self) -> str | None:
        """'old -> new' host names if the stored endpoint uses a retired host."""
        endpoint = (_read_json(self.connection_path) or {}).get("endpoint")
        if not isinstance(endpoint, str):
            return None
        _, old_host, new_host = rewrite_legacy_host(endpoint)
        return f"{old_host} -> {new_host}" if old_host else None

    def set_share_replies(self, enabled: bool) -> bool:
        """Change only the local reply-sharing switch; keep the pairing as is."""
        if self.load_connection() is None:
            return False
        value = _read_json(self.connection_path)
        if value is None:
            return False
        value["shareReplies"] = bool(enabled)
        _write_private_json(self.connection_path, value)
        return True

    def clear_connection(self) -> None:
        try:
            self.connection_path.unlink()
        except FileNotFoundError:
            pass

    def save_delivery_state(self, value: dict[str, Any]) -> None:
        safe = {
            key: item
            for key, item in value.items()
            if key in DELIVERY_STATE_KEYS and isinstance(item, (str, int))
        }
        if not LAST_ERROR_KEYS & safe.keys():
            # Keep the last delivery error visible in status until a newer one.
            previous = self.load_delivery_state()
            for key in LAST_ERROR_KEYS:
                item = previous.get(key)
                if isinstance(item, (str, int)):
                    safe[key] = item
        _write_private_json(self.delivery_state_path, safe)

    def load_delivery_state(self) -> dict[str, Any]:
        return _read_json(self.delivery_state_path) or {}

    def clear_delivery_state(self) -> None:
        try:
            self.delivery_state_path.unlink()
        except FileNotFoundError:
            pass
