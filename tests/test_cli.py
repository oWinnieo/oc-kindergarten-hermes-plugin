from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from kindergarten.cli import kindergarten_command
from kindergarten.config import ProfileStore

TOKEN = "ockg_rt_" + "A" * 43


class PairHandler(BaseHTTPRequestHandler):
    request_payload = None

    def do_POST(self):
        length = int(self.headers.get("content-length", "0"))
        payload = json.loads(self.rfile.read(length))
        PairHandler.request_payload = payload
        discovery = payload["discovery"]
        response = {
            "ok": True,
            "pairing": {
                "provider": "hermes",
                "runtimeInstanceId": discovery["runtimeInstanceId"],
                "nativeAgentId": discovery["nativeAgentId"],
                "credential": {"token": TOKEN, "tokenType": "Bearer"},
            },
        }
        body = json.dumps(response).encode("utf-8")
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):
        return None


class CliTest(unittest.TestCase):
    def test_pair_status_and_profile_local_unpair(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / ".hermes"
            current = root / "profiles" / "current"
            sibling = ProfileStore(root / "profiles" / "sibling")
            sibling.load_or_create_identity("sibling")
            sibling.save_connection(
                "https://kindergarten.example", "ockg_rt_" + "B" * 43
            )
            server = ThreadingHTTPServer(("127.0.0.1", 0), PairHandler)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            endpoint = f"http://127.0.0.1:{server.server_port}"
            try:
                with patch.dict(os.environ, {"HERMES_HOME": str(current)}), patch(
                    "kindergarten.cli.SerialOutbox.start", return_value=None
                ):
                    output = io.StringIO()
                    with contextlib.redirect_stdout(output):
                        result = kindergarten_command(
                            argparse.Namespace(
                                kindergarten_command="pair",
                                pairing_code="ABCDE-F0123-45678-9ABCD",
                                endpoint=endpoint,
                                label="default",
                                share_replies=False,
                            )
                        )
                    self.assertEqual(result, 0)
                    self.assertNotIn(TOKEN, output.getvalue())
                    request = PairHandler.request_payload
                    self.assertEqual(request["discovery"]["provider"], "hermes")
                    self.assertNotIn("token", json.dumps(request).lower())

                    output = io.StringIO()
                    with contextlib.redirect_stdout(output):
                        self.assertEqual(
                            kindergarten_command(
                                argparse.Namespace(
                                    kindergarten_command="status", json_output=True
                                )
                            ),
                            0,
                        )
                    self.assertNotIn(TOKEN, output.getvalue())

                    with contextlib.redirect_stdout(io.StringIO()):
                        self.assertEqual(
                            kindergarten_command(
                                argparse.Namespace(kindergarten_command="unpair")
                            ),
                            0,
                        )
                self.assertIsNone(ProfileStore(current).load_connection())
                self.assertIsNotNone(sibling.load_connection())
            finally:
                server.shutdown()
                server.server_close()


if __name__ == "__main__":
    unittest.main()
