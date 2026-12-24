#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["python-fullykiosk>=0.0.17,<0.1", "aiohttp>=3.9"]
# ///
"""Keep the settings listed in fully-settings.json the same on a Fully Kiosk tablet.

    uv run sync_settings.py diff tablet.local            list what differs
    uv run sync_settings.py apply tablet.local [--yes]   change the tablet (a dry run without --yes)
    uv run sync_settings.py pull tablet.local            copy the tablet's values into the file

It talks to Fully's Remote Admin REST API (https://www.fully-kiosk.com/docs/en/api/rest) through
python-fullykiosk, the library behind Home Assistant's Fully integration. A tablet setting that
the file doesn't list is never compared, changed or printed.
"""

import argparse
import asyncio
import getpass
import json
import sys
from pathlib import Path
from urllib.parse import urlsplit

import aiohttp
from fullykiosk import FullyKiosk, FullyKioskError

REFERENCE = Path(__file__).with_name("fully-settings.json")

# The file is public and its settings are printed, so it can't list these.
PRIVATE = set(
    "kioskPin kioskWifiPin remoteAdminPassword "
    "wifiSSID wifiKey wifiConfiguration wifiEnterpriseIdentity wifiEnterprisePassword "
    "authUsername authPassword clientCaPassword volumeLicenseKey sebConfigKey sebExamKey "
    "mqttBrokerUrl mqttBrokerUsername mqttBrokerPassword mqttClientId".split()
)


def text(value) -> str:
    # Fully reports the same setting as "30" or 30, and as "true" or true.
    return str(value).lower() if isinstance(value, bool) else str(value)


def different(reference: dict, live: dict) -> list[str]:
    return [k for k, v in reference.items() if k in live and text(live[k]) != text(v)]


def reason(error: Exception, password: str) -> str:
    # Never the error's own text or an HTTP body: both can quote the URL, which holds the password.
    if not isinstance(error, FullyKioskError):
        return type(error).__name__
    if error.status_code != "Error":
        return f"HTTP {error.status_code}"
    return error.status.replace(password, "***") if password else error.status


def load_reference() -> dict:
    reference = json.loads(REFERENCE.read_text(encoding="utf-8"))
    # Fully writes some of them encrypted, as kioskPinEnc.
    if private := sorted(k for k in reference if k.removesuffix("Enc") in PRIVATE):
        sys.exit(
            f"Remove {', '.join(private)} from {REFERENCE.name}: it must hold no credentials."
        )
    return reference


async def sync(command: str, url, password: str, reference: dict, yes: bool) -> int:
    host = f"[{url.hostname}]" if ":" in url.hostname else url.hostname
    secure = url.scheme == "https"
    async with aiohttp.ClientSession(
        timeout=aiohttp.ClientTimeout(total=10)
    ) as session:
        fully = FullyKiosk(session, host, url.port or 2323, password, secure, secure)
        live = await fully.getSettings()
        for key in reference:
            if key not in live:
                print(f"{key}: the tablet has no such setting")
        differ = different(reference, live)

        if command == "pull":
            # The tablet decides the type, so any placeholder will do for a new key.
            switches = {"true": True, "false": False}
            for key in reference.keys() & live.keys():
                value = text(live[key])
                reference[key] = switches.get(value.lower(), value)
            content = json.dumps(reference, indent=2, ensure_ascii=False) + "\n"
            REFERENCE.write_text(content, encoding="utf-8", newline="\n")
            print(f"Changed in {REFERENCE.name}: {', '.join(differ) or 'nothing'}")
            return 0

        for key in differ:
            print(
                f"{key}: tablet {json.dumps(live[key])}, file {json.dumps(reference[key])}"
            )
        if not differ:
            print("No setting differs.")
        if command == "diff":
            return 1 if differ else 0
        if not differ:
            return 0
        if not yes:
            print("Dry run: nothing was changed. Add --yes to apply.")
            return 0

        for key in differ:
            value = reference[key]
            try:
                if isinstance(value, bool):
                    await fully.setConfigurationBool(key, text(value))
                else:
                    await fully.setConfigurationString(key, value)
            except FullyKioskError as error:
                # Go on with the others. The read-back below lists what did not change.
                print(f"{key}: {reason(error, password)}")
        left = different(reference, await fully.getSettings())
        if left:
            print(f"Still different after applying: {', '.join(left)}")
            return 1
        print("Applied and read back: nothing differs.")
        return 0


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("command", choices=["diff", "apply", "pull"])
    parser.add_argument("host", help="host, host:port or https://host:port")
    parser.add_argument(
        "--yes", action="store_true", help="apply: change the tablet for real"
    )
    args = parser.parse_args(argv)
    url = urlsplit(args.host if "//" in args.host else f"//{args.host}")
    # A misspelled https would send the password unencrypted.
    if url.scheme not in ("", "http", "https") or not url.hostname:
        parser.error(f"not a host name or http(s) URL: {args.host}")
    reference = load_reference()
    password = getpass.getpass("Remote Admin password of the tablet: ")
    try:
        code = asyncio.run(sync(args.command, url, password, reference, args.yes))
    except (
        FullyKioskError,
        aiohttp.ClientError,
        OSError,
        ValueError,
        KeyError,
    ) as error:
        print(f"{args.host}: {reason(error, password)}", file=sys.stderr)
        code = 2
    sys.exit(code)


if __name__ == "__main__":
    main()
