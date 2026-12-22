# /// script
# requires-python = ">=3.11"
# dependencies = ["python-fullykiosk>=0.0.17,<0.1", "aiohttp>=3.9"]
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
    DROPPED,
    Env,
    ToolError,
    mask,
    parse_secrets,
)

# What the fake tablet holds: they must never show up in any output.
EXPORT_SECRETS = ["tablet-pin", "tablet-wifi-key", "enc-secret", "tablet-pw"]
# What is typed or put in secrets.yaml.
TYPED_SECRETS = ["new-pw", "pin-0420", "wifi-name-x", "wifi-pass-x"]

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

    def __init__(
        self,
        echo_values=False,
        odd_content_type=False,
        pad=0,
        password="tablet-pw",
        stubborn=(),
    ):
        self.live = {
            **DEFAULTS,
            **REFERENCE,
            "batteryWarning": 30,  # Fully may report a number where the file has text.
            "brandNewSetting": "50",  # Not in default-settings.json.
            "screenBrightness": "120",
            "startURL": "http://another-dashboard.local/",
            "deviceName": "Kitchen",
            # A credential value turning up in an ordinary setting.
            "actionBarTitle": "Kept by hand tablet-pin",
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
                            "statustext": f"{'x' * pad}Cannot set {key} to {value}",
                        }
                    else:
                        if key not in stubborn:  # Says OK, keeps the old value.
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
        self.asked = []
        answers = {"Current": "tablet-pw", "kioskPin": "pin-0420"}

        def ask(message):
            self.asked.append(message)
            return answers.get(message.split()[0])

        self.env = Env(
            log=self.output.append,
            ask=ask,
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
        # The ignored credentials are named, never shown.
        self.assertIn("kioskPinEnc", self.text)
        for hidden in [
            "brandNewSetting",
            "Kitchen",
            "another-dashboard",
            *EXPORT_SECRETS[1:],
        ]:
            self.assertNotIn(hidden, self.text)
        # A credential value from the export is hidden even in an ordinary setting.
        self.assertIn('actionBarTitle: "Kept by hand ***"', self.text)
        self.assertNotIn("tablet-pin", self.text)

        tablet.live["screenBrightness"] = "200"
        self.assertEqual(self.run_tool("diff", tablet.host), 0)
        # --set brings a per-tablet key back into the comparison.
        self.assertEqual(
            self.run_tool("diff", tablet.host, "--set", "startURL=http://x.local/"), 1
        )

    def test_apply_is_a_dry_run_unless_yes_is_given(self):
        tablet = self.tablet()
        self.secrets("kioskPin: pin-0420")
        self.assertEqual(self.run_tool("apply", tablet.host, "--ask", "wifiKey"), 0)
        self.assertEqual(tablet.sets, [])
        self.assertEqual(tablet.live["screenBrightness"], "120")
        self.assertIn("Tablet: http://127.0.0.1:", self.text)
        self.assertIn('screenBrightness: "120" -> "200"', self.text)
        self.assertIn(
            "Credentials to set: wifiKey (asked), kioskPin (secrets.yaml).", self.text
        )
        self.assertIn("Dry run", self.text)
        # Only the connection password was asked for.
        self.assertEqual(self.asked, ["Current Remote Admin password of the tablet"])
        # The connection password in secrets.yaml is not a change, a new one is.
        self.secrets("remoteAdminPassword: tablet-pw")
        self.run_tool("apply", tablet.host)
        self.assertIn("Credentials to set: none", self.text)
        self.secrets("remoteAdminPassword: new-pw")
        self.run_tool("apply", tablet.host)
        self.assertIn(
            "remoteAdminPassword (secrets.yaml, replaces the tablet's)", self.text
        )

    def test_apply_yes_on_a_configured_tablet_touches_no_credentials(self):
        tablet = self.tablet()
        tablet.live["enablePullToRefresh"] = False
        before = {
            k: tablet.live[k]
            for k in ["kioskPin", "kioskPinEnc", "wifiKey", "wifiSSID"]
        }
        self.assertEqual(self.run_tool("apply", tablet.host, "--yes"), 0)
        self.assertEqual(
            tablet.sets,
            [
                "setBooleanSetting enablePullToRefresh",
                "setStringSetting screenBrightness",
            ],
        )
        self.assertIs(tablet.live["enablePullToRefresh"], True)
        self.assertEqual({k: tablet.live[k] for k in before}, before)
        # No credential prompt, and nothing about credentials in the output.
        self.assertEqual(self.asked, ["Current Remote Admin password of the tablet"])
        self.assertIn("every setting it lists matches", self.text)

        # A tablet that says OK but keeps the old value shows up in the read-back.
        stubborn = self.tablet(stubborn=["screenBrightness"])
        self.assertEqual(self.run_tool("apply", stubborn.host, "--yes"), 1)
        self.assertIn("Still different after applying (1)", self.text)

    def test_apply_yes_sets_only_the_named_credentials_with_the_password_last(self):
        tablet = self.tablet()
        tablet.live["enablePullToRefresh"] = False
        self.secrets(
            "# comment\nremoteAdminPassword: new-pw\nwifiSSID: wifi-name-x\n"
            "wifiKey: tablet-wifi-key\n"
        )
        # The PIN is asked for by name. The Wi-Fi key is the tablet's own already.
        self.assertEqual(
            self.run_tool("apply", tablet.host, "--yes", "--ask", "kioskPin"), 0
        )
        self.assertEqual(
            tablet.sets,
            [
                "setBooleanSetting enablePullToRefresh",
                "setStringSetting screenBrightness",
                "setStringSetting wifiSSID",
                "setStringSetting kioskPin",
                "setStringSetting remoteAdminPassword",
            ],
        )
        self.assertEqual(tablet.live["kioskPin"], "pin-0420")
        self.assertEqual(tablet.live["remoteAdminPassword"], "new-pw")
        # The tablet's old password is asked for once, then only the named key.
        self.assertEqual(
            self.asked,
            ["Current Remote Admin password of the tablet", "kioskPin to set"],
        )
        self.assertIn("skipped wifiKey (the tablet has it already)", self.text)
        self.assertIn("every setting it lists matches", self.text)

        # A tablet that says OK but keeps its password can't be read back with the new one.
        self.secrets("remoteAdminPassword: new-pw")
        stubborn = self.tablet(stubborn=["remoteAdminPassword"])
        self.assertEqual(self.run_tool("apply", stubborn.host, "--yes"), 2)
        self.assertIn("Could not read the settings back", self.text)
        self.assertIn("or still has the old one", self.text)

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
        # Older libraries quote the whole request URL in the error. A secret with a ")"
        # and a "#" is not what the URL shows: yarl keeps one and encodes the other.
        quoted = (
            "error sending request for url (http://h:2323/?cmd=setStringSetting&key=wifiKey"
            "&value=s3cr3t&type=json&password=p%40ss%29): refused"
        )
        masked = mask(quoted, "p@ss)")
        self.assertNotIn("p%40ss", masked)
        self.assertNotIn("s3cr3t", masked)
        tail = mask(
            "url='http://h/?password=Abc)d%23efSECRET&type=json'", "Abc)d#efSECRET"
        )
        self.assertNotIn("SECRET", tail)
        for secret in [*EXPORT_SECRETS, *TYPED_SECRETS]:
            self.assertNotIn(secret, self.text)
            self.assertNotIn(secret, str(error.exception))
        # A real error that quotes the request URL (aiohttp's, for an answer it rejects).
        self.secrets("remoteAdminPassword: odd)ta#il")
        odd = self.tablet(odd_content_type=True, password="odd)ta#il")
        with self.assertRaises(ToolError) as odd_error:
            self.run_tool("diff", odd.host)
        for form in ["odd)ta#il", "ta%23il", "ta#il"]:
            self.assertNotIn(form, str(odd_error.exception))
        # The first apply gave this tablet the password new-pw.
        self.secrets("remoteAdminPassword: new-pw")
        with self.assertRaisesRegex(ToolError, "secrets.yaml"):
            self.run_tool("apply", tablet.host, "--set", "kioskPin=1111")
        with self.assertRaisesRegex(ToolError, "no such setting"):
            self.run_tool("diff", tablet.host, "--set", "nope=1")
        with self.assertRaisesRegex(ToolError, "true or false"):
            self.run_tool("diff", tablet.host, "--set", "enablePullToRefresh=maybe")
        # The example file's values are not real credentials, and typos are caught.
        self.secrets("kioskPin: 1234")
        with self.assertRaisesRegex(ToolError, "example value"):
            self.run_tool("apply", tablet.host, "--yes")
        self.secrets("kioskpin: 4321")
        with self.assertRaisesRegex(ToolError, "unknown name"):
            self.run_tool("apply", tablet.host, "--yes")

    def test_credentials_from_the_tablet_hide_in_every_form(self):
        tablet = self.tablet()
        # Quotes, a backslash and an accent are escaped when a value is printed, and
        # one credential can start another.
        tablet.live["wifiSSID"] = 'Casa Vov\u00f3 "q" b\\s'
        tablet.live["wifiKey"] = "HomeNetSecret99"
        tablet.live["kioskWifiPin"] = "HomeNet"
        tablet.live["actionBarTitle"] = (
            'Casa Vov\u00f3 "q" b\\s and HomeNetSecret99 end'
        )
        self.run_tool("diff", tablet.host)
        self.assertIn('actionBarTitle: "*** and *** end"', self.text)
        for form in ["Vov", "HomeNet", "Secret99", "b\\\\s", "q\\"]:
            self.assertNotIn(form, self.text)

    def test_ask_collects_the_answers_before_any_write(self):
        tablet = self.tablet(echo_values=True)
        tablet.live["enablePullToRefresh"] = False
        # No answer for a named credential: nothing is written, and it is an error.
        with self.assertRaisesRegex(ToolError, "wifiKey: no value given"):
            self.run_tool("apply", tablet.host, "--yes", "--ask", "wifiKey")
        self.assertEqual(tablet.sets, [])
        # A typed value is masked even when the tablet's text is cut short around it.
        long = self.tablet(echo_values=True, pad=172)
        self.run_tool("apply", long.host, "--yes", "--ask", "kioskPin")
        self.assertNotIn("pin-", self.text)
        # A typed value is masked in what the tablet echoes back.
        self.assertEqual(
            self.run_tool("apply", tablet.host, "--yes", "--ask", "kioskPin"), 1
        )
        self.assertIn("Cannot set kioskPin to ***", self.text)
        self.assertNotIn("pin-0420", self.text)

    def test_pull_writes_the_cleaned_reference(self):
        tablet = self.tablet()
        tablet.live["errorURL"] = "http://nas.local/error.html"
        self.assertEqual(self.run_tool("pull", tablet.host), 0)
        self.assertIn("look like addresses: errorURL", self.text)
        content = self.env.reference.read_text()
        pulled = json.loads(content)
        for key in DROPPED:
            self.assertNotIn(key, pulled)
        self.assertEqual(pulled["kioskPin"], "1234")
        self.assertEqual(pulled["wifiKey"], "your-wifi-password")
        # The tablet's own start URL and name stay out of the public file.
        self.assertEqual(pulled["startURL"], REFERENCE["startURL"])
        self.assertNotIn("deviceName", pulled)
        # The reference's own value and type stay, and so does a setting this Fully lacks.
        self.assertEqual(pulled["batteryWarning"], "30")
        self.assertIs(pulled["disablePowerButton"], False)
        self.assertNotIn("brandNewSetting", pulled)
        # The credential inside an ordinary setting is not written, and the output says so.
        self.assertNotIn("actionBarTitle", pulled)
        self.assertIn(
            "Not written, they contain a credential: actionBarTitle", self.text
        )
        for secret in EXPORT_SECRETS:
            self.assertNotIn(secret, content)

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
        # A line it can't read is an error, so a credential isn't skipped by a typo.
        with self.assertRaisesRegex(ToolError, "line 2"):
            parse_secrets("kioskPin: 1\nkiosk-pin: 2")


if __name__ == "__main__":
    unittest.main()
