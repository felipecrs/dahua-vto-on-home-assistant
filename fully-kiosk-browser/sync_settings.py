#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["python-fullykiosk>=0.0.17,<0.1", "aiohttp>=3.9"]
# ///
"""Compare a tablet's live Fully Kiosk settings with fully-settings.json, apply
the reference to the tablet, or pull the tablet's settings into the reference.

    uv run sync_settings.py diff tablet.local
    uv run sync_settings.py apply tablet.local [--yes] [--set key=value] [--ask kioskPin]
    uv run sync_settings.py pull tablet.local
    uv run sync_settings.py clean export.json

It talks to Fully's Remote Admin REST API (https://www.fully-kiosk.com/docs/en/api/rest)
through python-fullykiosk, the library behind Home Assistant's Fully integration.
"""

import argparse
import asyncio
import getpass
import json
import re
import sys
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any
from urllib.parse import quote, quote_plus, urlsplit

import aiohttp
from fullykiosk import FullyKiosk
from fullykiosk.exceptions import FullyKioskError

HERE = Path(__file__).parent
DEFAULTS: dict[str, Any] = json.loads(
    (HERE / "clean-up-settings" / "default-settings.json").read_text(encoding="utf-8")
)

# Real credentials never reach the committed file. These settings are always
# written as placeholders, to be replaced before importing the file.
PLACEHOLDERS = {
    "kioskPin": "1234",
    "remoteAdminPassword": "placeholder-change-me",
    "wifiKey": "your-wifi-password",
    "wifiSSID": "your-wifi-name",
}

# Dropped altogether: newer exports store the PIN and the password encrypted
# (*Enc) and the Wi-Fi network in wifiConfiguration, and the rest are other
# credentials and the address or user name of other services.
DROPPED = [
    "authPassword",
    "authUsername",
    "clientCaPassword",
    "kioskPinEnc",
    "kioskWifiPin",
    "mqttBrokerPassword",
    "mqttBrokerUrl",
    "mqttBrokerUsername",
    "mqttClientId",
    "remoteAdminPasswordEnc",
    "sebConfigKey",
    "sebExamKey",
    "volumeLicenseKey",
    "wifiConfiguration",
    "wifiEnterpriseIdentity",
    "wifiEnterprisePassword",
]

# Different on every tablet, so the reference only holds an example.
PER_TABLET = ["deviceName", "startURL"]

CREDENTIALS = [*PLACEHOLDERS, *DROPPED]
IGNORED = [*CREDENTIALS, *PER_TABLET]
# Applied after the other settings, the Remote Admin password last because it
# changes how to reach the tablet.
APPLIED_CREDENTIALS = ["wifiSSID", "wifiKey", "kioskPin", "remoteAdminPassword"]

Settings = dict[str, Any]
# A value that may name a private host, so pull and clean point it out.
ADDRESS = re.compile(
    r"https?://|\b\d{1,3}(\.\d{1,3}){3}\b|\.(local|lan|home|internal)\b"
)


class ToolError(Exception):
    """A problem to show the user without a traceback."""


class AuthError(ToolError):
    pass


@dataclass
class Env:
    log: Callable[[str], None] = print
    # Hidden prompt. Returns an empty string or None when there is no answer.
    # Windows calls NUL a terminal, so stdout has to be one too.
    ask: Callable[[str], str | None] = lambda message: (
        getpass.getpass(f"{message}: ")
        if sys.stdin.isatty() and sys.stdout.isatty()
        else None
    )
    reference: Path = HERE / "fully-settings.json"
    secrets: Path = HERE / "secrets.yaml"


# Fully reports numbers and booleans as text in some places and as native
# values in others, so compare their text.
def text(value: Any) -> str:
    return str(value).lower() if isinstance(value, bool) else str(value)


def same(a: Any, b: Any) -> bool:
    return text(a) == text(b)


def show(value: Any) -> str:
    return json.dumps(value)


def to_json(settings: Settings) -> str:
    ordered = sorted(settings.items(), key=lambda item: (item[0].lower(), item[0]))
    return json.dumps(dict(ordered), indent=2, ensure_ascii=False) + "\n"


def clean(settings: Settings) -> Settings:
    """Keeps the settings that differ from Fully's defaults, credentials as placeholders."""
    kept = {
        key: value
        for key, value in settings.items()
        if key not in DROPPED
        and key not in PLACEHOLDERS
        and not (key in DEFAULTS and same(value, DEFAULTS[key]))
    }
    return {**kept, **PLACEHOLDERS}


def parse_secrets(content: str) -> dict[str, str]:
    """Flat `name: value` lines, like Home Assistant's secrets.yaml.

    Values stay text, so a PIN keeps its leading zeros. A ` #` starts a comment
    unless the value is quoted.
    """
    secrets = {}
    for number, line in enumerate(content.splitlines(), 1):
        match = re.fullmatch(
            r"""([A-Za-z]\w*):[ \t]*(?:"([^"]*)"|'([^']*)'|(.*?))[ \t]*(?:[ \t]#.*)?""",
            line,
        )
        if match:
            secrets[match[1]] = next(g for g in match.groups()[1:] if g is not None)
        elif line.strip() and not line.lstrip().startswith("#"):
            # Never the text of the line: it may hold a secret.
            raise ToolError(f"secrets.yaml line {number} is not `name: value`")
    return secrets


def mask(message: str, *secrets: str) -> str:
    """Fully takes the password, and the value of a setter, in the query string."""
    # The longest first, so a secret that starts another leaves no tail of it.
    for secret in sorted(set(filter(None, secrets)), key=len, reverse=True):
        # json.dumps is how show() prints a value: quotes, backslashes and accents escaped.
        for form in (
            secret,
            json.dumps(secret)[1:-1],
            quote_plus(secret),
            quote(secret),
        ):
            message = message.replace(form, "***")
    return re.sub(r"""(?i)\b(password|value)=[^&\s'"]*""", r"\1=***", message)


def credential_values(live: Settings) -> list[str]:
    """Credential values the tablet reports (PINs and passwords come as *Enc), to keep out of any output."""
    values = (str(live[key]) for key in CREDENTIALS if key in live)
    return [
        v for v in values if len(v) >= 4 and v.lower() not in ("true", "false", "none")
    ]


class Tablet:
    def __init__(self, session: aiohttp.ClientSession, host: str, password: str):
        # Values that must never be printed: from secrets.yaml, or in the export.
        self.vault: list[str] = []
        url = urlsplit(host if "://" in host else f"http://{host}")
        try:
            port = url.port or 2323
        except ValueError:
            port = None
        if not url.hostname or port is None or url.scheme not in ("http", "https"):
            raise ToolError(f'"{host}" is not a host name, host:port or http(s) URL')
        self.session, self.url, self.port = session, url, port
        self.host = f"[{url.hostname}]" if ":" in url.hostname else url.hostname
        self.origin = f"{url.scheme}://{self.host}:{port}"
        self.use(password)

    def use(self, password: str) -> None:
        self.password = password
        secure = self.url.scheme == "https"
        self.fully = FullyKiosk(
            self.session,
            self.host,
            self.port,
            password,
            use_ssl=secure,
            verify_ssl=secure,
        )

    def mask(self, message: str) -> str:
        return mask(message, self.password, *self.vault)

    async def _call(self, request, login: bool = False) -> Any:
        try:
            return await request
        except FullyKioskError as error:
            status = str(error.status)
            # A refused setter keeps Fully's own reason, even if it says "password".
            if error.status_code in (401, 403) or (
                login
                and error.status_code == "Error"
                and re.search(r"login|password", status, re.IGNORECASE)
            ):
                raise AuthError("Remote Admin rejected the password") from None
            raise ToolError(f"{self.origin}: {self.mask(status)[:200]}") from None
        except aiohttp.ClientResponseError as error:
            # Its text quotes the request URL, so say only what went wrong.
            raise ToolError(
                f"{self.origin}: HTTP {error.status}, {error.message[:120]}"
            ) from None
        except (aiohttp.ClientError, OSError) as error:
            raise ToolError(
                self.mask(f"{self.origin}: {str(error) or type(error).__name__}")
            ) from None
        except (ValueError, KeyError):
            # Not JSON, or no Content-Type header for the library to read.
            raise ToolError(f"{self.origin}: the answer is not JSON") from None

    async def settings(self) -> Settings:
        result = await self._call(self.fully.getSettings(), login=True)
        if not isinstance(result, dict):
            raise ToolError(f"{self.origin}: the answer is not a list of settings")
        return result

    def set(self, key: str, value: Any) -> Any:
        if isinstance(value, bool):
            # The docs show true|false, so pass the text, not the bool ("True").
            return self._call(self.fully.setConfigurationBool(key, text(value)))
        return self._call(self.fully.setConfigurationString(key, str(value)))


async def connect(
    session: aiohttp.ClientSession, host: str, secrets: dict[str, str], env: Env
) -> tuple[Tablet, Settings]:
    """Connects with the password from secrets.yaml, asking for the tablet's current one when it is missing or rejected."""
    tablet = Tablet(session, host, secrets.get("remoteAdminPassword", ""))
    for _ in range(3):
        if not tablet.password:
            password = env.ask("Current Remote Admin password of the tablet")
            if not password:
                raise ToolError(
                    "No Remote Admin password (or it was rejected): put the tablet's in "
                    "secrets.yaml, or run in a terminal to be asked."
                )
            tablet.use(password)
        try:
            return tablet, await tablet.settings()
        except AuthError:
            tablet.use("")
    raise ToolError("Remote Admin rejected the password 3 times.")


def refuse_credentials(pairs: list[str]) -> None:
    for pair in pairs:
        if pair.partition("=")[0] in CREDENTIALS:
            raise ToolError(
                f"--set {pair.partition('=')[0]}: credentials never go on the command line, "
                "put them in secrets.yaml, or ask for one with apply --ask"
            )


def parse_overrides(pairs: list[str], live: Settings) -> Settings:
    overrides: Settings = {}
    for pair in pairs:
        key, equals, value = pair.partition("=")
        if not key or not equals:
            raise ToolError(f'--set expects key=value, got "{pair}"')
        if key not in live:
            raise ToolError(f"--set {key}: the tablet has no such setting")
        if isinstance(live[key], bool):
            if value not in ("true", "false"):
                raise ToolError(f'--set {key}: use true or false, got "{value}"')
            overrides[key] = value == "true"
        else:
            overrides[key] = value
    return overrides


@dataclass
class Comparison:
    differ: list[tuple[str, Any, Any]]  # key, wanted, on the tablet
    absent: list[str]  # in the reference, not listed by the tablet's Fully
    extra: dict[str, Any]  # non-default on the tablet, not in the reference
    unknown: int  # not in default-settings.json, so can't be compared
    ignored: list[str]


def compare(wanted: Settings, live: Settings, overrides: Settings) -> Comparison:
    others = {k: v for k, v in live.items() if k not in wanted and k not in IGNORED}
    return Comparison(
        differ=[
            (k, want, live[k])
            for k, want in wanted.items()
            if k in live and not same(live[k], want)
        ],
        absent=[k for k in wanted if k not in live],
        extra={
            k: v
            for k, v in others.items()
            if k in DEFAULTS and not same(v, DEFAULTS[k])
        },
        # default-settings.json is older than the tablet's Fully, so it cannot say
        # whether the settings it lacks are at their defaults.
        unknown=sum(k not in DEFAULTS for k in others),
        ignored=[k for k in IGNORED if k in live and k not in overrides],
    )


def report(
    result: Comparison, env: Env, heading: str, line: Callable[[str, Any, Any], str]
) -> None:
    if result.differ:
        env.log(f"\n{heading} ({len(result.differ)}):")
        for key, want, have in result.differ:
            env.log(f"  {line(key, want, have)}")
    else:
        env.log("\nNo setting differs from the reference.")
    if result.absent:
        env.log(
            f"\nIn the reference, but this Fully does not list them, so apply skips them "
            f"({len(result.absent)}):\n  {', '.join(result.absent)}"
        )
    if result.extra:
        env.log(
            f"\nNon-default on the tablet, not in the reference "
            f"({len(result.extra)}, apply leaves them alone):"
        )
        for key, value in result.extra.items():
            env.log(f"  {key}: {show(value)}")
    if result.unknown:
        env.log(
            f"\n{result.unknown} settings are not in default-settings.json (newer than it), "
            "so they can't be compared with Fully's defaults."
        )
    env.log(
        f"\n{len(result.ignored)} credential and per-tablet settings ignored "
        f"(names only, never values): {', '.join(result.ignored)}."
    )


@dataclass
class Job:
    env: Env
    tablet: Tablet
    live: Settings
    wanted: Settings
    overrides: Settings
    secrets: dict[str, str] = field(default_factory=dict)


async def cmd_diff(job: Job) -> int:
    result = compare(job.wanted, job.live, job.overrides)
    report(
        result,
        job.env,
        "Differ from the reference",
        lambda key, want, have: f"{key}: reference {show(want)}, tablet {show(have)}",
    )
    return 1 if result.differ else 0


def named_credentials(job: Job, ask: list[str]) -> list[str]:
    """The credentials to set: the ones asked for with --ask or given in secrets.yaml."""
    return [
        name
        for name in APPLIED_CREDENTIALS
        if name in ask
        # The password in secrets.yaml is also how the tablet was reached.
        or (name in job.secrets and job.secrets[name] != job.tablet.password)
    ]


async def cmd_apply(job: Job, yes: bool, ask: list[str]) -> int:
    env, tablet = job.env, job.tablet
    named = named_credentials(job, ask)
    result = compare(job.wanted, job.live, job.overrides)
    report(
        result,
        env,
        "Changing" if yes else "Would change",
        lambda key, want, have: f"{key}: {show(have)} -> {show(want)}",
    )
    if not yes:
        sources = [
            f"{n} ({'asked' if n in ask else 'secrets.yaml'}"
            + (", replaces the tablet's" if n == "remoteAdminPassword" else "")
            + ")"
            for n in named
        ]
        env.log(
            "\nCredentials to set: "
            + (
                ", ".join(sources)
                or "none, the tablet keeps its own PIN, password and Wi-Fi"
            )
            + "."
        )
        env.log("Dry run: nothing was changed. Add --yes to apply.")
        return 0

    failed = False

    # Ask before the first write: no terminal or Ctrl-C then leaves nothing half done.
    values = {}
    for name in named:
        value = env.ask(f"{name} to set") if name in ask else job.secrets[name]
        if not value:
            raise ToolError(f"{name}: no value given")
        values[name] = value
        tablet.vault.append(value)

    async def outcome(name: str, action) -> bool:
        nonlocal failed
        try:
            await action
            env.log(f"  ok      {name}")
            return True
        except ToolError as error:
            failed = True
            env.log(f"  FAILED  {name}: {error}")
            return False

    env.log("")
    for key, want, _ in result.differ:
        await outcome(key, tablet.set(key, want))
    new_password = False
    for name, value in values.items():
        current = (
            tablet.password if name == "remoteAdminPassword" else job.live.get(name)
        )
        if current is not None and same(current, value):
            env.log(f"  skipped {name} (the tablet has it already)")
        elif await outcome(f"{name} (sent, not verified)", tablet.set(name, value)):
            if name == "remoteAdminPassword":
                tablet.use(value)
                new_password = True

    try:
        after = await tablet.settings()
    except ToolError as error:
        env.log(f"\nCould not read the settings back: {error}")
        if new_password:
            env.log(
                "A new Remote Admin password was sent: the tablet has it now, "
                "or still has the old one if it did not take it."
            )
        return 2
    verify = compare(job.wanted, after, job.overrides)
    if verify.differ:
        env.log(
            f"\nStill different after applying ({len(verify.differ)}). "
            "Fully did not take them, or needs a restart:"
        )
        for key, want, have in verify.differ:
            env.log(f"  {key}: {show(have)} -> {show(want)}")
    else:
        env.log("\nRe-read the tablet: every setting it lists matches the reference.")
    if any(key == "startURL" for key, _, _ in result.differ):
        env.log("The start URL changed: reload it on the tablet.")
    return 1 if failed or verify.differ else 0


def write_reference(job_env: Env, reference: Settings, settings: Settings) -> None:
    pulled = clean(settings)
    for key in pulled:
        # Keep the reference's own value when it only differs in type ("30" and 30).
        if key in reference and same(reference[key], pulled[key]):
            pulled[key] = reference[key]
    # Settings default-settings.json lacks can't be told from defaults, so only
    # the ones the reference already lists are kept.
    unknown = [
        k
        for k in pulled
        if k not in DEFAULTS and k not in PLACEHOLDERS and k not in reference
    ]
    for key in unknown:
        del pulled[key]
    # A credential copied into an ordinary setting would land in the public file.
    secrets = credential_values(settings)
    leaky = [
        k
        for k, v in pulled.items()
        if k not in PLACEHOLDERS
        and k not in PER_TABLET
        and isinstance(v, str)
        and any(secret in v for secret in secrets)
    ]
    for key in leaky:
        if key in reference:
            pulled[key] = reference[key]
        else:
            del pulled[key]
    # A setting this Fully doesn't list is no sign that it is at its default.
    kept = [
        k
        for k in reference
        if k not in settings and k not in pulled and k not in IGNORED
    ]
    for key in kept:
        pulled[key] = reference[key]
    # The tablet's own start URL and name stay out of the public file.
    for key in PER_TABLET:
        if key in reference:
            pulled[key] = reference[key]
        else:
            pulled.pop(key, None)
    job_env.reference.write_text(to_json(pulled), encoding="utf-8", newline="\n")
    changed = [
        key
        for key in dict.fromkeys([*reference, *pulled])
        if key not in reference
        or key not in pulled
        or not same(reference[key], pulled[key])
    ]
    job_env.log(
        f"Wrote {job_env.reference}: {len(changed)} settings changed"
        + (f" ({', '.join(changed)})." if changed else ".")
    )
    addresses = [
        k
        for k in changed
        if isinstance(pulled.get(k), str) and ADDRESS.search(pulled[k])
    ]
    if addresses:
        job_env.log(
            "Check before publishing, these changed values look like addresses: "
            f"{', '.join(addresses)}."
        )
    if leaky:
        job_env.log(
            f"Not written, they contain a credential: {', '.join(leaky)}. "
            "Add them by hand if they are meant to be public."
        )
    if unknown:
        job_env.log(
            f"Left out {len(unknown)} settings that default-settings.json doesn't know, "
            "since they can't be told from defaults."
        )
    if kept:
        job_env.log(
            f"Kept {len(kept)} settings of the reference that this Fully does not list: "
            f"{', '.join(kept)}."
        )
    job_env.log("Check the diff before committing, and keep credentials out of it.")


def load_secrets(env: Env) -> dict[str, str]:
    path = env.secrets
    secrets = parse_secrets(
        path.read_text(encoding="utf-8-sig") if path.exists() else ""
    )
    for name in secrets:
        if name not in APPLIED_CREDENTIALS:
            raise ToolError(
                f"secrets.yaml: unknown name {name}, expected {', '.join(APPLIED_CREDENTIALS)}."
            )
    for name, placeholder in PLACEHOLDERS.items():
        if secrets.get(name) == placeholder:
            raise ToolError(
                f"secrets.yaml: {name} still has the example value. Fill it in or remove the line."
            )
    return secrets


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Compare a tablet's Fully Kiosk settings with fully-settings.json, "
        "apply them, or pull them. Credentials come from secrets.yaml or a hidden prompt."
    )
    commands = parser.add_subparsers(dest="command", required=True)
    host = "tablet.local, tablet.local:2323 or https://tablet.local:2323"

    def tablet_command(name: str, help: str) -> argparse.ArgumentParser:
        command = commands.add_parser(name, help=help)
        command.add_argument("host", help=host)
        return command

    def with_set(command: argparse.ArgumentParser) -> argparse.ArgumentParser:
        command.add_argument(
            "--set",
            action="append",
            default=[],
            metavar="key=value",
            help="use this value instead of the reference's, once (repeatable)",
        )
        return command

    with_set(
        tablet_command("diff", "show how the tablet differs from fully-settings.json")
    )
    apply = with_set(
        tablet_command("apply", "show what would change, or change it with --yes")
    )
    apply.add_argument("--yes", action="store_true", help="change the tablet for real")
    apply.add_argument(
        "--ask",
        action="append",
        default=[],
        choices=APPLIED_CREDENTIALS,
        metavar="NAME",
        help="ask for this credential and set it (repeatable); the ones in "
        "secrets.yaml are set too, and any other stays as the tablet has it",
    )
    tablet_command(
        "pull", "write the tablet's settings (defaults removed) to fully-settings.json"
    )
    clean_command = commands.add_parser(
        "clean", help="the same for an export file from Fully's own settings screen"
    )
    clean_command.add_argument("export", type=Path, help="the exported settings JSON")
    return parser


def read_json(path: Path) -> Settings:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise ToolError(f"{path}: {error}") from None


async def run(argv: list[str], env: Env | None = None) -> int:
    env = env or Env()
    args = build_parser().parse_args(argv)
    reference = read_json(env.reference)

    if args.command == "clean":
        write_reference(env, reference, read_json(args.export))
        return 0

    secrets = load_secrets(env)
    refuse_credentials(getattr(args, "set", []))
    async with aiohttp.ClientSession(
        timeout=aiohttp.ClientTimeout(total=10)
    ) as session:
        tablet, live = await connect(session, args.host, secrets, env)
        # Whatever is printed from here on goes through the vault, so a credential
        # in the export or in secrets.yaml can't show up by accident.
        tablet.vault = [*filter(None, secrets.values()), *credential_values(live)]
        env = replace(env, log=lambda line, log=env.log: log(tablet.mask(line)))
        env.log(f"Tablet: {tablet.origin}")
        overrides = parse_overrides(getattr(args, "set", []), live)
        wanted = {k: v for k, v in reference.items() if k not in IGNORED} | overrides
        job = Job(env, tablet, live, wanted, overrides, secrets)
        if args.command == "pull":
            write_reference(env, reference, live)
            return 0
        return await (
            cmd_diff(job)
            if args.command == "diff"
            else cmd_apply(job, args.yes, args.ask)
        )


def main() -> None:
    try:
        sys.exit(asyncio.run(run(sys.argv[1:])))
    except ToolError as error:
        print(error, file=sys.stderr)
        sys.exit(2)
    except KeyboardInterrupt:
        sys.exit(130)


if __name__ == "__main__":
    main()
