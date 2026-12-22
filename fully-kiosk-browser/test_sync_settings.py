# /// script
# requires-python = ">=3.11"
# dependencies = ["python-fullykiosk>=0.0.17", "aiohttp>=3.9"]
# ///
"""Run with: uv run test_sync_settings.py"""

import asyncio
import json
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import sync_settings
from sync_settings import (
    APPLIED_CREDENTIALS,
    DEFAULTS,
    Env,
    ToolError,
    mask,
    parse_secrets,
)

SECRET_VALUES = [
    "enc-secret",
    "tablet-pw",
    "new-pw",
    "pin-0420",
    "wifi-name-x",
    "wifi-pass-x",
]

REFERENCE = {
    "batteryWarning": "30",
    "disablePowerButton": False,
    "enablePullToRefresh": True,
    "kioskPin": "1234",
    "remoteAdminPassword": "placeholder-change-me",
    "screenBrightness": "200",
    "startURL": "http://homeassistant.local:8123/lovelace/0",
    "wifiKey": "your-wifi-password",
    "wifiSSID": "your-wifi-name",
}


class FakeTablet:
    """Answers like Fully's Remote Admin, and remembers what it was asked."""

    def __init__(self, echo_values=False, odd_content_type=False, password="tablet-pw"):
        self.live = {
            **DEFAULTS,
            **REFERENCE,
            "batteryWarning": 30,  # Fully may report a number where the file has text.
            "brandNewSetting": "50",  # Not in default-settings.json.
            "screenBrightness": "120",
            "startURL": "http://another-dashboard.local/",
            "deviceName": "Kitchen",
            "actionBarTitle": "Kept by hand",
            "kioskPin": "tablet-pin",
            "kioskPinEnc": "enc-secret",
            "remoteAdminPassword": "tablet-pw",
            "wifiKey": "tablet-wifi-key",
        }
        del self.live["disablePowerButton"]  # This Fully does not list it.
        self.password = password
        self.sets = []
        tablet = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                query = {
                    k: v[0] for k, v in parse_qs(urlsplit(self.path).query).items()
                }
                if query.get("password") != tablet.password:
                    body = {"status": "Error", "statustext": "Please login"}
                elif query["cmd"] == "listSettings":
                    body = tablet.live
                else:
                    key, value = query["key"], query["value"]
                    tablet.sets.append(f"{query['cmd']} {key}")
                    if echo_values and key in APPLIED_CREDENTIALS:
                        body = {
                            "status": "Error",
                            "statustext": f"Cannot set {key} to {value}",
                        }
                    else:
                        tablet.live[key] = (
                            value == "true"
                            if query["cmd"] == "setBooleanSetting"
                            else value
                        )
                        if key == "remoteAdminPassword":
                            tablet.password = value
                        body = {"status": "OK", "statustext": f"Saved {key}"}
                data = json.dumps(body).encode()
                self.send_response(200)
                # aiohttp rejects this one and quotes the request URL in its error.
                kind = "Application/JSON" if odd_content_type else "application/json"
                self.send_header("Content-Type", kind)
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
        self.output = []
        self.env = Env(
            log=self.output.append,
            # The tablet still has its old password, so it is asked for.
            ask=lambda message: "tablet-pw" if message.startswith("Current") else None,
            reference=Path(folder.name) / "fully-settings.json",
            secrets=Path(folder.name) / "secrets.yaml",
        )
        self.env.reference.write_text(json.dumps(REFERENCE))

    def tablet(self, **options):
        tablet = FakeTablet(**options)
        self.addCleanup(tablet.close)
        return tablet

    def secrets(self, content):
        self.env.secrets.write_text(content)

    def run_tool(self, *argv):
        return asyncio.run(sync_settings.run(list(argv), self.env))

    @property
    def text(self):
        return "\n".join(self.output)

    def test_diff_reports_a_real_difference_and_ignores_credentials(self):
        tablet = self.tablet()
        self.assertEqual(self.run_tool("diff", tablet.host), 1)
        self.assertIn('screenBrightness: reference "200", tablet "120"', self.text)
        self.assertIn("actionBarTitle", self.text)
        self.assertIn("this Fully does not list them", self.text)
        self.assertIn("not in default-settings.json", self.text)
        for hidden in ["brandNewSetting", "startURL", "kioskPin", "wifiKey", "Kitchen"]:
            self.assertNotIn(hidden, self.text)

        tablet.live["screenBrightness"] = "200"
        self.assertEqual(self.run_tool("diff", tablet.host), 0)
        # --set brings a per-tablet key back into the comparison.
        self.assertEqual(
            self.run_tool("diff", tablet.host, "--set", "startURL=http://x.local/"), 1
        )

    def test_apply_is_a_dry_run_unless_yes_is_given(self):
        tablet = self.tablet()
        self.secrets("kioskPin: pin-0420")
        self.assertEqual(self.run_tool("apply", tablet.host), 0)
        self.assertEqual(tablet.sets, [])
        self.assertEqual(tablet.live["screenBrightness"], "120")
        self.assertIn("Tablet: http://127.0.0.1:", self.text)
        self.assertIn('screenBrightness: "120" -> "200"', self.text)
        self.assertIn("Dry run", self.text)

    def test_apply_yes_sends_only_the_differing_keys_with_the_password_last(self):
        tablet = self.tablet()
        tablet.live["enablePullToRefresh"] = False
        self.secrets(
            "# comment\nremoteAdminPassword: new-pw\nkioskPin: pin-0420\n"
            "wifiSSID: wifi-name-x\nwifiKey: wifi-pass-x\n"
        )
        self.assertEqual(self.run_tool("apply", tablet.host, "--yes"), 0)
        self.assertEqual(
            tablet.sets,
            [
                "setBooleanSetting enablePullToRefresh",
                "setStringSetting screenBrightness",
                "setStringSetting wifiSSID",
                "setStringSetting wifiKey",
                "setStringSetting kioskPin",
                "setStringSetting remoteAdminPassword",
            ],
        )
        self.assertIs(tablet.live["enablePullToRefresh"], True)
        self.assertEqual(tablet.live["screenBrightness"], "200")
        self.assertEqual(tablet.live["startURL"], "http://another-dashboard.local/")
        self.assertIn("every setting matches", self.text)

    def test_secrets_never_reach_the_output_or_an_error(self):
        tablet = self.tablet()
        self.secrets(
            "remoteAdminPassword: new-pw\nkioskPin: pin-0420\nwifiKey: wifi-pass-x"
        )
        self.run_tool("apply", tablet.host, "--yes")
        # A tablet that refuses the credentials and says what it was sent. Every other
        # setting is taken, so only the refusals make the exit code 1.
        self.assertEqual(
            self.run_tool("apply", self.tablet(echo_values=True).host, "--yes"), 1
        )
        self.assertIn("FAILED  kioskPin", self.text)
        # Fully's own reason stays, with the value hidden, even if it says "password".
        self.assertIn("Cannot set remoteAdminPassword to ***", self.text)
        # Nothing listens on the port of a tablet that was shut down.
        gone = FakeTablet()
        gone.close()
        with self.assertRaises(ToolError) as error:
            self.run_tool("diff", gone.host)
        # Older libraries quote the whole request URL in the error.
        quoted = (
            "error sending request for url (http://h:2323/?cmd=setStringSetting&key=wifiKey"
            "&value=s3cr3t&type=json&password=p%40ss%29): refused"
        )
        masked = mask(quoted, "p@ss)")
        self.assertNotIn("p%40ss", masked)
        self.assertNotIn("s3cr3t", masked)
        self.assertNotIn(
            "tail", mask("?password=Pa$$w0rd)tail&type=json", "Pa$$w0rd)tail")
        )
        # A real error that quotes the request URL. aiohttp hides the password in it too,
        # so mask() is the second line of defense, here for a secret with a ")".
        self.secrets("remoteAdminPassword: odd)tail")
        odd = self.tablet(odd_content_type=True, password="odd)tail")
        with self.assertRaises(ToolError) as odd_error:
            self.run_tool("diff", odd.host)
        self.assertNotIn("tail", str(odd_error.exception))
        self.assertIn("***", str(odd_error.exception))
        for secret in SECRET_VALUES:
            self.assertNotIn(secret, self.text)
            self.assertNotIn(secret, str(error.exception))
        with self.assertRaisesRegex(ToolError, "secrets.yaml"):
            self.run_tool("apply", tablet.host, "--set", "kioskPin=1111")
        # The example file's values are not real credentials.
        self.secrets("kioskPin: 1234")
        with self.assertRaisesRegex(ToolError, "example value"):
            self.run_tool("apply", tablet.host, "--yes")

    def test_secrets_file_parses_as_text_comments_and_quotes_aside(self):
        self.assertEqual(
            parse_secrets(
                "# note\nkioskPin: \"0420\"\nwifiSSID: My Net\nwifiKey: 'a: b #c'\r\n"
                "remoteAdminPassword:   pw  # note\n\n"
            ),
            {
                "kioskPin": "0420",
                "wifiSSID": "My Net",
                "wifiKey": "a: b #c",
                "remoteAdminPassword": "pw",
            },
        )


if __name__ == "__main__":
    unittest.main()
