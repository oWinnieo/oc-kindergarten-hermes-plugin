"""Small stdlib HTTP client with non-sensitive outcomes."""

from __future__ import annotations

import http.client
import json
import socket
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any

from . import PLUGIN_VERSION


@dataclass(frozen=True)
class HttpOutcome:
    status: int | None
    category: str
    payload: dict[str, Any] | None = None

    @property
    def successful(self) -> bool:
        return self.status is not None and 200 <= self.status < 300


def _decode_json(body: bytes) -> dict[str, Any] | None:
    if len(body) > 65_536:
        return None
    try:
        value = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    return value if isinstance(value, dict) else None


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class KindergartenClient:
    def __init__(self, endpoint: str, timeout_seconds: float = 5.0):
        self.endpoint = endpoint.rstrip("/")
        self.timeout_seconds = timeout_seconds

    def pair(self, payload: dict[str, Any]) -> HttpOutcome:
        return self._post("/api/runtime/enrollments/pair", payload, None)

    def allows_preview(self, event: dict[str, Any], token: str) -> bool:
        identity = {key: event.get(key) for key in (
            "provider", "nativeAgentId", "runtimeInstanceId", "observedAt"
        )}
        try:
            result = self._post("/api/runtime/reply-consent", identity, token)
            return result.successful and (result.payload or {}).get("enabled") is True
        except Exception:
            # Fail closed: without a clear yes, send status only.
            return False

    def send_event(self, payload: dict[str, Any], token: str) -> HttpOutcome:
        return self._post("/api/runtime/events", payload, token)

    def _post(
        self,
        path: str,
        payload: dict[str, Any],
        token: str | None,
    ) -> HttpOutcome:
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": f"kirara-hermes/{PLUGIN_VERSION}",
        }
        if token:
            headers["Authorization"] = f"Bearer {token}"
        request = urllib.request.Request(
            f"{self.endpoint}{path}",
            data=json.dumps(payload, separators=(",", ":")).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        try:
            with urllib.request.build_opener(_NoRedirect()).open(
                request, timeout=2 if path.endswith("/reply-consent") else self.timeout_seconds
            ) as response:
                body = response.read(65_537)
                return HttpOutcome(
                    response.status,
                    "success",
                    _decode_json(body),
                )
        except urllib.error.HTTPError as error:
            try:
                body = error.read(65_537)
            except Exception:
                body = b""
            status = int(error.code)
            if status == 401:
                category = "unauthorized"
            elif status == 409:
                category = "inactive"
            elif status == 429:
                category = "rate_limited"
            elif status >= 500:
                category = "server_error"
            else:
                category = "client_error"
            return HttpOutcome(status, category, _decode_json(body))
        except (
            urllib.error.URLError,
            TimeoutError,
            socket.timeout,
            ConnectionError,
            OSError,
            http.client.HTTPException,
        ):
            return HttpOutcome(None, "network_error")
        except Exception:
            # Malformed responses or library surprises must not escape into
            # the delivery thread; treat them like a retryable network error.
            return HttpOutcome(None, "invalid_response")
