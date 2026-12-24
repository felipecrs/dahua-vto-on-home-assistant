#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["python-fullykiosk>=0.0.17,<0.1", "aiohttp>=3.9"]
# ///
"""Keep the settings listed in fully-settings.json the same on a Fully Kiosk tablet.

    uv run sync_settings.py diff tablet.local            list what differs
    uv run sync_settings.py apply tablet.local [--yes]   change the tablet (a dry run without --yes)
    uv run sync_settings.py pull tablet.local            copy the tablet's values into the files

fully-settings.local.json, which git ignores, adds your own settings, passwords included. Its
values win and are never printed. It talks to Fully's Remote Admin REST API
(https://www.fully-kiosk.com/docs/en/api/rest) through python-fullykiosk, the library behind
Home Assistant's Fully integration. A tablet setting that neither file lists is never compared,
changed or printed.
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

# REFERENCE is public, so these only go into the local file.
PRIVATE = set(
    "kioskPin kioskWifiPin remoteAdminPassword "
    "wifiSSID wifiKey wifiConfiguration wifiEnterpriseIdentity wifiEnterprisePassword "
    "authUsername authPassword clientCaPassword volumeLicenseKey sebConfigKey sebExamKey "
    "mqttBrokerUrl mqttBrokerUsername mqttBrokerPassword mqttClientId".split()
)
# Sent after the rest: the password changes the login, and Wi-Fi may drop the connection.
# The key goes before the name, so the tablet has it when it joins the network.
LAST = {"remoteAdminPassword": 1, "wifiKey": 2, "wifiSSID": 3}


def is_private(key: str) -> bool:
    # Fully writes some of them encrypted, as kioskPinEnc.
    return key.removesuffix("Enc") in PRIVATE


def local_file() -> Path:
    return REFERENCE.with_name(f"{REFERENCE.stem}.local.json")


def text(value) -> str:
    # Fully reports the same setting as "30" or 30, and as "true" or true.
    return str(value).lower() if isinstance(value, bool) else str(value)


def different(reference: dict, live: dict) -> list[str]:
    return [k for k, v in reference.items() if k in live and text(live[k]) != text(v)]


def reason(error: Exception, secrets: list[str]) -> str:
    # Never the error's own text or an HTTP body: both can quote the URL, which holds the password.
    if not isinstance(error, FullyKioskError):
        return type(error).__name__
    if error.status_code != "Error":
        return f"HTTP {error.status_code}"
    message = error.status
    for secret in sorted(filter(None, secrets), key=len, reverse=True):
        message = message.replace(secret, "***")
    return message


def load(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except ValueError as error:
        sys.exit(f"{path.name}: {error}")


def load_files() -> tuple[dict, dict]:
    shared = load(REFERENCE)
    if private := sorted(filter(is_private, shared)):
        sys.exit(
            f"Move {', '.join(private)} from {REFERENCE.name}, which is public, "
            f"to {local_file().name}."
        )
    local = load(local_file()) if local_file().exists() else {}
    # An unedited example as the PIN would lock you out.
    if unfilled := [k for k, v in local.items() if v is None or str(v).startswith("<")]:
        sys.exit(f"Fill in {', '.join(unfilled)} in {local_file().name}, or remove it.")
    return shared, local


def update(path: Path, settings: dict, live: dict, skip) -> None:
    """Copies the tablet's values into a file, for the settings it already lists."""
    changed = []
    for key, old in settings.items():
        # Credentials are typed, never read back: the tablet may report them masked.
        if key in live and key not in skip and not is_private(key):
            # The tablet decides the type, so any placeholder will do for a new key.
            value = text(live[key])
            new = {"true": True, "false": False}.get(value.lower(), value)
            if text(new) != text(old):
                changed.append(key)
            settings[key] = new
    content = json.dumps(settings, indent=2, ensure_ascii=False) + "\n"
    path.write_text(content, encoding="utf-8", newline="\n")
    print(f"Changed in {path.name}: {', '.join(changed) or 'nothing'}")


async def sync(
    command: str, url, shared: dict, local: dict, yes: bool, secrets: list[str]
) -> int:
    # A value left empty in the local file is not set yet, so it is never sent.
    reference = shared | {k: v for k, v in local.items() if v != ""}
    host = f"[{url.hostname}]" if ":" in url.hostname else url.hostname
    secure = url.scheme == "https"
    async with aiohttp.ClientSession(
        timeout=aiohttp.ClientTimeout(total=10)
    ) as session:

        def client(password: str) -> FullyKiosk:
            secrets.append(password)
            return FullyKiosk(session, host, url.port or 2323, password, secure, secure)

        password, live = text(local.get("remoteAdminPassword", "")), None
        if password:
            fully = client(password)
            try:
                live = await fully.getSettings()
            except FullyKioskError as error:
                if error.status_code != "Error":
                    raise
        if live is None:
            # A new tablet, which doesn't have the password of the local file yet.
            password = getpass.getpass("Current Remote Admin password of the tablet: ")
            fully = client(password)
            live = await fully.getSettings()
        # The one that just worked, however the tablet reports it.
        live["remoteAdminPassword"] = password

        for key in reference:
            if key not in live and not is_private(key):
                print(f"{key}: the tablet has no such setting")

        if command == "pull":
            update(REFERENCE, shared, live, skip=local)
            # Only what you left empty there: the file isn't in git, so a value is never replaced.
            if "" in local.values():
                typed = {k for k, v in local.items() if v != ""}
                update(local_file(), local, live, skip=typed)
            return 0

        differ = different(reference, live)
        # A credential the tablet doesn't list can't be compared, so apply sends it.
        # It may list an encrypted copy, as kioskPinEnc.
        blind = [k for k in reference if k not in live and is_private(k)]
        for key in differ:
            if key in local:
                print(f"{key}: differs (value hidden)")
            else:
                print(
                    f"{key}: tablet {json.dumps(live[key])}, file {json.dumps(reference[key])}"
                )
        for key in blind:
            how = "keeps it encrypted" if f"{key}Enc" in live else "doesn't report it"
            print(f"{key}: the tablet {how}, so it can't be compared")
        if not differ:
            print("No setting differs.")
        if command == "diff":
            return 1 if differ else 0

        todo = sorted(differ + blind, key=lambda k: LAST.get(k, 0))
        if not todo:
            return 0
        if not yes:
            print(f"Dry run: nothing was changed. --yes sends: {', '.join(todo)}")
            return 0

        refused = []
        for key in todo:
            value = reference[key]
            try:
                if isinstance(value, bool):
                    await fully.setConfigurationBool(key, text(value))
                else:
                    await fully.setConfigurationString(key, value)
            except FullyKioskError as error:
                # Go on with the others. The read-back below lists what did not change.
                refused.append(key)
                print(f"{key}: {reason(error, secrets)}")
            else:
                if key == "remoteAdminPassword":
                    password = text(value)
                    fully = client(password)

        after = await fully.getSettings()
        after["remoteAdminPassword"] = password
        # Fully may report a credential masked, so only the other settings are checked.
        left = [k for k in different(reference, after) if not is_private(k)]
        if left:
            print(f"Still different after applying: {', '.join(left)}")
        for key in todo:
            # The read-back logging in already proves the Remote Admin password.
            if not is_private(key) or key in refused or key == "remoteAdminPassword":
                continue
            encrypted = f"{key}Enc"
            if encrypted in after:
                # Fully adds nothing random: the same value gives the same text.
                same = after[encrypted] == live.get(encrypted)
                print(f"{key}: {'the tablet had it already' if same else 'changed'}")
            elif text(after.get(key)) != text(reference[key]):
                print(f"{key}: sent, it can't be read back")
        if left or refused:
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
    # A misspelled https would send the password unencrypted: htps://tablet, or
    # https:/tablet, which reads as a host named https.
    no_host = url.hostname in (None, "http", "https")
    if url.scheme not in ("", "http", "https") or no_host:
        parser.error("the host is not a host name or http(s) URL")
    shared, local = load_files()
    secrets = [text(v) for v in local.values()]
    try:
        code = asyncio.run(sync(args.command, url, shared, local, args.yes, secrets))
    except (
        FullyKioskError,
        aiohttp.ClientError,
        OSError,
        ValueError,
        KeyError,
    ) as error:
        # Not args.host: a pasted URL can carry the password.
        print(f"{url.hostname}: {reason(error, secrets)}", file=sys.stderr)
        code = 2
    sys.exit(code)


if __name__ == "__main__":
    main()
