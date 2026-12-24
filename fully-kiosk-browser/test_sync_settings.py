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
# A whole tablet's own values. This one's PIN is not reported, its Wi-Fi name is.
LOCAL = {
    "kioskPin": "pin-0420",
    "remoteAdminPassword": "new-pw",
    "startURL": "http://dash.example/",
    "wifiSSID": "net-name",
    "wifiKey": "wifi-new",
}
# What the tablet holds beside the listed settings. None of it may show up.
UNLISTED = {"kioskPinEnc": "enc-secret", "actionBarTitle": "private title"}
SECRETS = [*LOCAL.values(), "enc-secret", "private title", "tablet-pw", "wifi-old"]
SECRETS.append("net-old")
SECRETS.append("0240-nip")  # The fake encrypted copy of the PIN.


class FakeTablet:
    """Answers like Fully's Remote Admin, and remembers what it was asked."""

    def __init__(
        self, password="tablet-pw", refuse=(), http_error=False, redirect=False
    ):
        self.password = password
        self.live = {
            **UNLISTED,
            "batteryWarning": 30,  # Fully may report a number where the file has text.
            "enablePullToRefresh": False,
            "screenBrightness": "120",
            "startURL": "http://old.example/",
            "wifiSSID": "net-name",
            "wifiKey": "wifi-old",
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
                elif query["password"] != tablet.password:
                    body = {"status": "Error", "statustext": "Please login"}
                elif query["cmd"] == "listSettings":
                    body = tablet.live
                else:
                    key, value = query["key"], query["value"]
                    tablet.sets.append(f"{key}={value}")
                    if key in refuse:
                        text = f"Cannot set {key} to {value} as {query['password']}"
                        body = {"status": "Error", "statustext": text}
                    else:
                        is_switch = query["cmd"] == "setBooleanSetting"
                        value = value == "true" if is_switch else value
                        if key == "remoteAdminPassword":
                            tablet.password = value
                        elif key == "kioskPin":
                            tablet.live["kioskPinEnc"] = f"<{value[::-1]}>"
                        elif key != "wifiKey":
                            tablet.live[key] = value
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
        self.local = Path(folder.name) / "fully-settings.local.json"
        self.reference.write_text(json.dumps(REFERENCE))
        patch = mock.patch.object(sync_settings, "REFERENCE", self.reference)
        patch.start()
        self.addCleanup(patch.stop)

    def tablet(self, **options):
        tablet = FakeTablet(**options)
        self.addCleanup(tablet.close)
        return tablet

    def write_local(self, **values):
        self.local.write_text(json.dumps(values))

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
        for secret in [password, *SECRETS]:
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
            tablet.sets, ["enablePullToRefresh=true", "screenBrightness=200"]
        )
        self.assertIn("nothing differs", self.output)

    def test_the_local_file_sets_up_a_new_tablet(self):
        self.write_local(**LOCAL)
        tablet = self.tablet()
        tablet.live["wifiSSID"] = "net-old"
        self.assertEqual(self.run_tool("apply", tablet.host), 0)
        self.assertEqual(tablet.sets, [])
        self.assertIn("startURL: differs (value hidden)", self.output)

        self.assertEqual(self.run_tool("apply", tablet.host, "--yes"), 0)
        self.assertEqual(self.prompts, 1)  # It doesn't have the local password yet.
        self.assertEqual(
            tablet.sets,
            [
                "enablePullToRefresh=true",
                "screenBrightness=200",
                "startURL=http://dash.example/",
                "kioskPin=pin-0420",  # Not reported, so it is just sent.
                "remoteAdminPassword=new-pw",
                "wifiKey=wifi-new",  # Before the name, and both last.
                "wifiSSID=net-name",
            ],
        )
        self.assertIn("kioskPin: changed", self.output)
        self.assertIn("wifiKey: sent, the read-back doesn't show it", self.output)
        self.assertNotIn("wifiSSID: sent", self.output)  # The tablet shows it.

        # Set up now: the local password connects. This tablet reports no PIN and
        # keeps showing the old Wi-Fi key, so both are sent again without failing.
        tablet.sets.clear()
        self.assertEqual(self.run_tool("apply", tablet.host, "--yes"), 0)
        self.assertEqual(self.prompts, 0)
        self.assertEqual(tablet.sets, ["kioskPin=pin-0420", "wifiKey=wifi-new"])
        self.assertIn("kioskPin: the tablet keeps it encrypted", self.output)
        self.assertIn("kioskPin: unchanged", self.output)

        del tablet.live["kioskPinEnc"]
        self.run_tool("diff", tablet.host)
        self.assertIn("kioskPin: the tablet doesn't report it", self.output)

    def test_a_value_left_empty_in_the_local_file_is_never_sent(self):
        self.write_local(
            kioskPin="",
            remoteAdminPassword="",
            wifiKey="",
            startURL="",
            enablePullToRefresh=False,  # A switch turned off is a value, not empty.
        )
        tablet = self.tablet()
        tablet.live["enablePullToRefresh"] = True
        self.assertEqual(self.run_tool("apply", tablet.host, "--yes"), 0)
        self.assertEqual(self.prompts, 1)
        self.assertEqual(
            tablet.sets, ["enablePullToRefresh=false", "screenBrightness=200"]
        )

    def test_apply_goes_on_past_a_refused_setting_and_reports_it(self):
        self.write_local(**LOCAL)
        tablet = self.tablet(refuse=["enablePullToRefresh", "kioskPin"])
        self.assertEqual(self.run_tool("apply", tablet.host, "--yes"), 1)
        self.assertEqual(tablet.live["screenBrightness"], "200")
        # The tablet's own words, with the values and the password hidden.
        self.assertIn("Cannot set kioskPin to *** as ***", self.output)
        self.assertIn(
            "Still different after applying: enablePullToRefresh", self.output
        )
        self.assertIn("wifiKey: sent, the read-back doesn't show it", self.output)
        # A refused PIN is not reported as changed or as already there.
        self.assertNotIn("kioskPin: changed", self.output)
        self.assertNotIn("kioskPin: unchanged", self.output)
        # A refused credential alone is a failure too.
        only_pin = self.tablet(refuse=["kioskPin"])
        self.assertEqual(self.run_tool("apply", only_pin.host, "--yes"), 1)

    def test_pull_copies_the_values_of_the_listed_settings_only(self):
        # New keys added by hand with a placeholder of the wrong type.
        added = {"swipeTabs": "", "screensaverBrightness": False, "kioskMode": "true"}
        self.reference.write_text(json.dumps({**REFERENCE, **added}))
        typed = {
            **LOCAL,
            "remoteAdminPassword": "tablet-pw",
            "screenBrightness": "99",
            "motionDetection": False,
        }
        self.write_local(**{**typed, "startURL": ""})
        tablet = self.tablet()
        tablet.live.update(
            swipeTabs=True,
            screensaverBrightness="0",
            kioskMode=True,
            motionDetection=True,
        )
        tablet.live["enablePullToRefresh"] = "false"  # A switch reported as text.
        self.assertEqual(self.run_tool("pull", tablet.host), 0)
        self.assertEqual(
            json.loads(self.reference.read_text()),
            {
                "batteryWarning": "30",
                "enablePullToRefresh": False,
                "notOnThisTablet": "1",
                "screenBrightness": "200",
                "swipeTabs": True,
                "screensaverBrightness": "0",
                "kioskMode": True,  # Read as equal to "true", still given its type.
            },
        )
        # The local file gets only what was left empty. What was typed stays, and
        # its screenBrightness keeps the tablet's out of the public file above.
        self.assertEqual(
            json.loads(self.local.read_text()),
            {**typed, "startURL": "http://old.example/"},
        )

    def test_credentials_stay_out_of_the_public_file_and_examples_out_of_the_tablet(
        self,
    ):
        for key in ["kioskPin", "wifiKeyEnc"]:
            self.reference.write_text(json.dumps({**REFERENCE, key: "1234"}))
            self.assertIn(key, self.run_tool("pull", self.tablet().host))
            self.assertEqual(self.prompts, 0)
            self.assertIn(key, self.reference.read_text())  # Not rewritten.
        self.reference.write_text(json.dumps(REFERENCE))
        for key, value in [
            ("kioskPin", "<your PIN>"),
            ("kioskPin", None),
        ]:
            self.write_local(**{key: value})
            self.assertIn(f"Fill in {key}", self.run_tool("apply", self.tablet().host))
        self.local.write_text('{"kioskPin": "pin-0420",}')  # A typo in the JSON.
        self.assertIn(
            "fully-settings.local.json", self.run_tool("diff", self.tablet().host)
        )

    def test_errors_never_show_a_password(self):
        gone = FakeTablet()
        gone.close()
        gone_host = gone.host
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
        # https must not quietly become http, or skip the certificate check.
        real = sync_settings.FullyKiosk
        with mock.patch.object(sync_settings, "FullyKiosk", wraps=real) as client:
            self.assertEqual(self.run_tool("diff", f"https://{tablet.host}"), 2)
        self.assertEqual(client.call_args.args[-2:], (True, True))
        # A pasted URL with the password in it is not echoed back.
        pasted = f"http://{gone_host}/?password=tablet-pw"
        self.assertEqual(self.run_tool("diff", pasted), 2)
        self.assertEqual(self.run_tool("diff", gone_host), 2)
        # A misspelled https must not fall back to sending the password unencrypted.
        self.assertEqual(self.run_tool("diff", f"htps://{tablet.host}"), 2)
        self.assertEqual(self.run_tool("diff", "https:/tablet.example"), 2)
        self.assertEqual(self.prompts, 0)


if __name__ == "__main__":
    unittest.main()
