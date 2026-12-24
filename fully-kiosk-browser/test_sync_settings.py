# /// script
# requires-python = ">=3.11"
# dependencies = ["python-fullykiosk>=0.0.17,<0.1", "aiohttp>=3.9"]
# ///
"""Run with: uv run test_sync_settings.py"""

import io
import json
import tempfile
import threading
import unittest
from contextlib import redirect_stderr, redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qs, urlsplit

import sync_settings

REFERENCE = {
    "batteryWarning": "30",
    "enablePullToRefresh": True,
    "notOnThisTablet": "1",
    "screenBrightness": "200",
}
# What the tablet holds beside the listed settings. None of it may show up.
UNLISTED = {
    "kioskPinEnc": "enc-secret",
    "remoteAdminPassword": "tablet-pw",
    "startURL": "http://private.example/",
    "wifiKey": "wifi-secret",
}


class FakeTablet:
    """Answers like Fully's Remote Admin, and remembers what it was asked."""

    def __init__(self, refuse=(), http_error=False, redirect=False):
        self.live = {
            **UNLISTED,
            "batteryWarning": 30,  # Fully may report a number where the file has text.
            "enablePullToRefresh": False,
            "screenBrightness": "120",
        }
        self.sets = []
        tablet = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                query = {
                    k: v[0] for k, v in parse_qs(urlsplit(self.path).query).items()
                }
                status = 200
                if redirect:
                    self.send_response(302)
                    self.send_header("Location", self.path)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if http_error:
                    status, body = 500, f"proxy error for {self.path}"
                elif query["password"] != "tablet-pw":
                    body = {"status": "Error", "statustext": "Please login"}
                elif query["cmd"] == "listSettings":
                    body = tablet.live
                else:
                    key, value = query["key"], query["value"]
                    tablet.sets.append(f"{query['cmd']} {key} {value}")
                    if key in refuse:
                        text = f"Cannot set {key} with {query['password']}"
                        body = {"status": "Error", "statustext": text}
                    else:
                        is_switch = query["cmd"] == "setBooleanSetting"
                        tablet.live[key] = value == "true" if is_switch else value
                        body = {"status": "OK", "statustext": "Saved"}
                data = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(
            target=self.server.serve_forever,
            kwargs={"poll_interval": 0.01},
            daemon=True,
        ).start()
        self.host = f"127.0.0.1:{self.server.server_port}"

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class SyncSettingsTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.reference = Path(folder.name) / "fully-settings.json"
        self.reference.write_text(json.dumps(REFERENCE))
        patch = mock.patch.object(sync_settings, "REFERENCE", self.reference)
        patch.start()
        self.addCleanup(patch.stop)

    def tablet(self, **options):
        tablet = FakeTablet(**options)
        self.addCleanup(tablet.close)
        return tablet

    def run_tool(self, *argv, password="tablet-pw"):
        output = io.StringIO()
        with (
            mock.patch("getpass.getpass", return_value=password) as prompt,
            redirect_stdout(output),
            redirect_stderr(output),
            self.assertRaises(SystemExit) as exit,
        ):
            sync_settings.main(list(argv))
        self.prompts = prompt.call_count
        self.output = output.getvalue() + str(exit.exception.code)
        for secret in [password, *UNLISTED.values()]:
            self.assertNotIn(secret, self.output)
        return exit.exception.code

    def test_diff_shows_only_the_listed_settings_that_differ(self):
        tablet = self.tablet()
        self.assertEqual(self.run_tool("diff", tablet.host), 1)
        self.assertIn('screenBrightness: tablet "120", file "200"', self.output)
        self.assertIn("enablePullToRefresh: tablet false, file true", self.output)
        self.assertIn("notOnThisTablet: the tablet has no such setting", self.output)
        self.assertNotIn("batteryWarning", self.output)

        tablet.live.update(screenBrightness="200", enablePullToRefresh=True)
        self.assertEqual(self.run_tool("diff", tablet.host), 0)

    def test_apply_changes_only_the_differing_settings_and_only_with_yes(self):
        tablet = self.tablet()
        self.assertEqual(self.run_tool("apply", tablet.host), 0)
        self.assertEqual(tablet.sets, [])
        self.assertIn("Dry run", self.output)

        self.assertEqual(self.run_tool("apply", tablet.host, "--yes"), 0)
        self.assertEqual(
            tablet.sets,
            [
                "setBooleanSetting enablePullToRefresh true",
                "setStringSetting screenBrightness 200",
            ],
        )
        self.assertIn("nothing differs", self.output)

    def test_apply_goes_on_past_a_refused_setting_and_reports_it(self):
        tablet = self.tablet(refuse=["enablePullToRefresh"])
        self.assertEqual(self.run_tool("apply", tablet.host, "--yes"), 1)
        self.assertEqual(tablet.live["screenBrightness"], "200")
        self.assertIn("Cannot set enablePullToRefresh with ***", self.output)
        self.assertIn(
            "Still different after applying: enablePullToRefresh", self.output
        )

    def test_pull_copies_the_values_of_the_listed_settings_only(self):
        # New keys added by hand with a placeholder of the wrong type.
        added = {"swipeTabs": "", "screensaverBrightness": False, "kioskMode": "true"}
        self.reference.write_text(json.dumps({**REFERENCE, **added}))
        tablet = self.tablet()
        tablet.live.update(swipeTabs=True, screensaverBrightness="0", kioskMode=True)
        tablet.live["enablePullToRefresh"] = "false"  # A switch reported as text.
        self.assertEqual(self.run_tool("pull", tablet.host), 0)
        self.assertEqual(
            json.loads(self.reference.read_text()),
            {
                "batteryWarning": "30",
                "enablePullToRefresh": False,
                "notOnThisTablet": "1",
                "screenBrightness": "120",
                "swipeTabs": True,
                "screensaverBrightness": "0",
                "kioskMode": True,  # Read as equal to "true", still given its type.
            },
        )

    def test_a_file_that_lists_a_credential_is_refused_before_anything_else(self):
        for key in ["kioskPin", "wifiKeyEnc"]:
            self.reference.write_text(json.dumps({**REFERENCE, key: "1234"}))
            self.assertIn(key, self.run_tool("pull", self.tablet().host))
            self.assertEqual(self.prompts, 0)
            self.assertIn(key, self.reference.read_text())  # Not rewritten.

    def test_errors_never_show_the_password(self):
        tablet = self.tablet()
        self.assertEqual(self.run_tool("diff", tablet.host, password="wrong-pw"), 2)
        self.assertIn("Please login", self.output)
        # A proxy that answers with the request URL in the body.
        broken = self.tablet(http_error=True)
        self.assertEqual(self.run_tool("diff", broken.host), 2)
        self.assertIn("HTTP 500", self.output)
        # aiohttp's own error text quotes the URL, password included.
        self.assertEqual(self.run_tool("diff", self.tablet(redirect=True).host), 2)
        self.assertIn("TooManyRedirects", self.output)
        # https must not quietly become http.
        self.assertEqual(self.run_tool("diff", f"https://{tablet.host}"), 2)
        gone = FakeTablet()
        gone.close()
        self.assertEqual(self.run_tool("diff", gone.host), 2)
        # A misspelled https must not fall back to sending the password unencrypted.
        self.assertEqual(self.run_tool("diff", f"htps://{tablet.host}"), 2)
        self.assertEqual(self.prompts, 0)


if __name__ == "__main__":
    unittest.main()
