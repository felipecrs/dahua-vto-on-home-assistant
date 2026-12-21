// Compares a tablet's live Fully Kiosk settings with fully-settings.json, and
// can apply the reference to the tablet or pull the tablet's settings into it.
//
//   deno run --allow-net --allow-read --allow-write sync-settings.ts <diff|apply|pull> <host> [--yes] [--set key=value]
//
// It talks to Fully's Remote Admin REST API: https://www.fully-kiosk.com/docs/en/api/rest
import { parseArgs } from "jsr:@std/cli@1/parse-args";
import { promptSecret } from "jsr:@std/cli@1/prompt-secret";
import {
  defaultSettings,
  dropped,
  perTablet,
  placeholders,
  removeDefaults,
  same,
  type Settings,
  toPrettyJson,
} from "./clean-up-settings/settings.ts";

const credentialKeys = [...Object.keys(placeholders), ...dropped];
const ignoredKeys = [...credentialKeys, ...perTablet];
// Applied after the other settings, the Remote Admin password last because it
// changes how to reach the tablet.
const appliedCredentials = [
  "wifiSSID",
  "wifiKey",
  "kioskPin",
  "remoteAdminPassword",
];

const USAGE = `Usage: sync-settings.ts <diff|apply|pull> <host> [options]

  diff   Show how the tablet differs from fully-settings.json.
  apply  Show what would change (default), or change it with --yes.
  pull   Write the tablet's settings (defaults removed) to fully-settings.json.

  <host>             tablet.local, tablet.local:2323 or https://tablet.local:2323
  --yes              apply: change the tablet for real
  --set key=value    use this value instead of the reference's, once (repeatable)

Credentials come from secrets.yaml (see secrets.example.yaml) or a hidden prompt.`;

export interface Env {
  log: (line: string) => void;
  /** Hidden prompt. Returns an empty string or null when there is no answer. */
  ask: (message: string) => string | null;
  referencePath: string;
  secretsPath: string;
}

const defaultEnv: Env = {
  log: console.log,
  ask: (message) => promptSecret(`${message}: `),
  referencePath: `${import.meta.dirname}/fully-settings.json`,
  secretsPath: `${import.meta.dirname}/secrets.yaml`,
};

class AuthError extends Error {}

/** Flat `name: value` lines, like Home Assistant's secrets.yaml. Values stay text, so a PIN keeps its leading zeros. A ` #` starts a comment unless the value is quoted. */
export function parseSecrets(text: string): Record<string, string> {
  const secrets: Record<string, string> = {};
  for (const line of text.replace(/^\uFEFF/, "").split(/\r?\n/)) {
    const match = line.match(
      /^([A-Za-z]\w*):[ \t]*(?:"([^"]*)"|'([^']*)'|(.*?))[ \t]*(?:[ \t]#.*)?$/,
    );
    if (match) secrets[match[1]] = match[2] ?? match[3] ?? match[4];
  }
  return secrets;
}

/** Fully takes the password, and the value of a setter, in the query string, and some errors quote the whole URL. */
export function maskPassword(text: string, password: string) {
  const masked = text.replace(
    /([?&](?:password|value)=)[^&\s)]*/g,
    "$1***",
  );
  return password ? masked.replaceAll(password, "***") : masked;
}

class Tablet {
  constructor(public base: URL, public password: string) {}

  async call(cmd: string, params: Record<string, string> = {}) {
    const url = new URL(this.base);
    url.search = new URLSearchParams({
      cmd,
      ...params,
      type: "json",
      password: this.password,
    }).toString();
    let response: Response;
    try {
      response = await fetch(url, { signal: AbortSignal.timeout(10_000) });
    } catch (error) {
      // The request URL, with the password in it, is part of the error text.
      const cause = (error as Error).cause;
      throw new Error(this.mask(
        `${this.base.origin}: ${(error as Error).message}${
          cause ? `: ${cause}` : ""
        }`,
      ));
    }
    if (response.status === 401 || response.status === 403) {
      throw new AuthError("Remote Admin rejected the password");
    }
    if (!response.ok) {
      throw new Error(`${this.base.origin}: HTTP ${response.status}`);
    }
    const body = await response.json().catch(() => {
      throw new Error(`${this.base.origin}: the answer is not JSON`);
    });
    if (body.status === "Error") {
      if (/login|password/i.test(body.statustext)) {
        throw new AuthError("Remote Admin rejected the password");
      }
      throw new Error(this.mask(String(body.statustext)));
    }
    return body;
  }

  mask(text: string) {
    return maskPassword(text, this.password);
  }

  listSettings(): Promise<Settings> {
    return this.call("listSettings");
  }

  set(key: string, value: unknown) {
    return typeof value === "boolean"
      ? this.call("setBooleanSetting", { key, value: String(value) })
      : this.call("setStringSetting", { key, value: String(value) });
  }
}

async function readIfExists(path: string) {
  try {
    return await Deno.readTextFile(path);
  } catch (error) {
    if (error instanceof Deno.errors.NotFound) return "";
    throw error;
  }
}

function tabletUrl(host: string) {
  const url = new URL(/^https?:\/\//.test(host) ? host : `http://${host}`);
  if (!/:\d+\/?$/.test(host)) url.port = "2323";
  return url;
}

/** Connects with the password from secrets.yaml, asking for the tablet's current one when it is missing or rejected. */
async function connect(
  host: string,
  secrets: Record<string, string>,
  env: Env,
) {
  const tablet = new Tablet(tabletUrl(host), secrets.remoteAdminPassword ?? "");
  for (let attempt = 0; attempt < 3; attempt++) {
    if (!tablet.password) {
      tablet.password =
        env.ask("Current Remote Admin password of the tablet") ?? "";
      if (!tablet.password) {
        throw new Error(
          "No Remote Admin password (or it was rejected): put the tablet's in secrets.yaml, or run in a terminal to be asked.",
        );
      }
    }
    try {
      return { tablet, live: await tablet.listSettings() };
    } catch (error) {
      if (!(error instanceof AuthError)) throw error;
      tablet.password = "";
    }
  }
  throw new Error("Remote Admin rejected the password 3 times.");
}

function parseOverrides(pairs: string[], reference: Settings) {
  const overrides: Settings = {};
  for (const pair of pairs) {
    const [key, ...rest] = pair.split("=");
    const value = rest.join("=");
    if (!key || !pair.includes("=")) {
      throw new Error(`--set expects key=value, got "${pair}"`);
    }
    if (credentialKeys.includes(key)) {
      throw new Error(
        `--set ${key}: credentials never go on the command line, put them in secrets.yaml`,
      );
    }
    const known = reference[key] ?? (defaultSettings as Settings)[key];
    if (typeof known === "boolean" && !["true", "false"].includes(value)) {
      throw new Error(`--set ${key}: use true or false, got "${value}"`);
    }
    overrides[key] = typeof known === "boolean" ? value === "true" : value;
  }
  return overrides;
}

/** The reference without credentials and per-tablet values, plus the --set overrides. */
function wantedSettings(reference: Settings, overrides: Settings): Settings {
  const kept = Object.entries(reference).filter(([key]) =>
    !ignoredKeys.includes(key)
  );
  return { ...Object.fromEntries(kept), ...overrides };
}

function compare(wanted: Settings, live: Settings, overrides: Settings) {
  const differ = Object.entries(wanted)
    .filter(([key, value]) => key in live && !same(live[key], value))
    .map(([key, want]) => ({ key, want, have: live[key] }));
  // Settings this Fully does not list: it may be older or newer than the reference.
  const absent = Object.keys(wanted).filter((key) => !(key in live));
  const others = Object.entries(live)
    .filter(([key]) => !(key in wanted) && !ignoredKeys.includes(key));
  const extra = others.filter(([key, value]) =>
    key in defaultSettings && !same(value, (defaultSettings as Settings)[key])
  );
  // default-settings.json is older than the tablet's Fully, so it cannot say
  // whether the settings it lacks are at their defaults.
  const unknown = others.filter(([key]) => !(key in defaultSettings)).length;
  const ignored = ignoredKeys.filter((key) =>
    key in live && !(key in overrides)
  );
  return { differ, absent, extra, unknown, ignored };
}

const show = (value: unknown) =>
  value === undefined ? "(missing)" : JSON.stringify(value);

type Difference = ReturnType<typeof compare>["differ"][number];

function report(
  result: ReturnType<typeof compare>,
  env: Env,
  heading: string,
  line: (d: Difference) => string,
) {
  const { differ, absent, extra, unknown, ignored } = result;
  if (differ.length) {
    env.log(`\n${heading} (${differ.length}):`);
    for (const difference of differ) env.log(`  ${line(difference)}`);
  } else {
    env.log("\nNo setting differs from the reference.");
  }
  if (absent.length) {
    env.log(
      `\nIn the reference, but this Fully does not list them, so apply skips them (${absent.length}):\n  ${
        absent.join(", ")
      }`,
    );
  }
  if (extra.length) {
    env.log(
      `\nNon-default on the tablet, not in the reference (${extra.length}, apply leaves them alone):`,
    );
    for (const [key, value] of extra) env.log(`  ${key}: ${show(value)}`);
  }
  if (unknown) {
    env.log(
      `\n${unknown} settings are not in default-settings.json (newer than it), so they can't be compared with Fully's defaults.`,
    );
  }
  env.log(`\n${ignored.length} credential and per-tablet settings ignored.`);
}

async function loadReference(env: Env): Promise<Settings> {
  return JSON.parse(await Deno.readTextFile(env.referencePath));
}

export async function run(
  argv: string[],
  env: Env = defaultEnv,
): Promise<number> {
  const args = parseArgs(argv, {
    string: ["set"],
    boolean: ["yes", "help"],
    collect: ["set"],
    // A typo such as --st would otherwise drop an override silently.
    unknown: (arg, key) => {
      if (key) throw new Error(`Unknown option ${arg}`);
      return true;
    },
  });
  const [command, host] = args._.map(String);
  if (args.help || !["diff", "apply", "pull"].includes(command) || !host) {
    env.log(USAGE);
    return args.help ? 0 : 2;
  }

  const secrets = parseSecrets(await readIfExists(env.secretsPath));
  for (const name of Object.keys(secrets)) {
    if (!appliedCredentials.includes(name)) {
      throw new Error(
        `secrets.yaml: unknown name ${name}, expected ${
          appliedCredentials.join(", ")
        }.`,
      );
    }
  }
  for (const [name, placeholder] of Object.entries(placeholders)) {
    if (secrets[name] === placeholder) {
      throw new Error(
        `secrets.yaml: ${name} still has the example value. Fill it in or remove the line.`,
      );
    }
  }
  const reference = await loadReference(env);
  if (command === "pull" && args.set.length) {
    throw new Error("--set works with diff and apply, not pull.");
  }
  const overrides = parseOverrides(args.set, reference);
  const wanted = wantedSettings(reference, overrides);
  const { tablet, live } = await connect(host, secrets, env);
  env.log(`Tablet: ${tablet.base.origin}`);
  for (const key of Object.keys(overrides)) {
    if (!(key in live)) {
      throw new Error(`--set ${key}: the tablet has no such setting`);
    }
  }

  if (command === "pull") {
    const pulled = removeDefaults(live);
    // Keep the reference's own value when it only differs in type ("30" and 30).
    for (const key in pulled) {
      if (key in reference && same(reference[key], pulled[key])) {
        pulled[key] = reference[key];
      }
    }
    // Settings default-settings.json lacks can't be told from defaults, so only
    // the ones the reference already lists are kept.
    for (const key in pulled) {
      if (
        !(key in defaultSettings) && !(key in placeholders) &&
        !(key in reference)
      ) delete pulled[key];
    }
    // The tablet's own start URL and name stay out of the public file.
    for (const key of perTablet) {
      if (key in reference) pulled[key] = reference[key];
      else delete pulled[key];
    }
    await Deno.writeTextFile(env.referencePath, toPrettyJson(pulled));
    const changed = [
      ...new Set([...Object.keys(reference), ...Object.keys(pulled)]),
    ]
      .filter((key) =>
        !(key in reference) || !(key in pulled) ||
        !same(reference[key], pulled[key])
      );
    env.log(
      `Wrote ${env.referencePath}: ${changed.length} settings changed${
        changed.length ? ` (${changed.join(", ")})` : ""
      }.`,
    );
    env.log(
      "Check the diff before committing, and keep credentials out of it.",
    );
    return 0;
  }

  const result = compare(wanted, live, overrides);
  if (command === "diff") {
    report(
      result,
      env,
      "Differ from the reference",
      ({ key, want, have }) =>
        `${key}: reference ${show(want)}, tablet ${show(have)}`,
    );
    return result.differ.length ? 1 : 0;
  }

  // apply
  report(
    result,
    env,
    args.yes ? "Changing" : "Would change",
    ({ key, want, have }) => `${key}: ${show(have)} -> ${show(want)}`,
  );
  if (!args.yes) {
    const fromFile = appliedCredentials.filter((name) => name in secrets);
    env.log(
      `\nCredentials from secrets.yaml: ${
        fromFile.join(", ") || "none"
      }. The others are asked for, empty skips them.`,
    );
    env.log("Dry run: nothing was changed. Add --yes to apply.");
    return 0;
  }

  let failed = false;
  const outcome = async (
    name: string,
    action: () => Promise<unknown>,
    secret = "",
  ) => {
    try {
      await action();
      env.log(`  ok      ${name}`);
      return true;
    } catch (error) {
      failed = true;
      env.log(
        `  FAILED  ${name}: ${maskPassword((error as Error).message, secret)}`,
      );
      return false;
    }
  };

  env.log("");
  for (const { key, want } of result.differ) {
    await outcome(key, () => tablet.set(key, want));
  }
  for (const name of appliedCredentials) {
    const value = secrets[name] ?? env.ask(`${name} to set (empty to skip)`);
    const current = name === "remoteAdminPassword"
      ? tablet.password
      : live[name];
    if (!value) {
      env.log(`  skipped ${name} (no value given)`);
    } else if (current !== undefined && same(current, value)) {
      env.log(`  skipped ${name} (the tablet has it already)`);
    } else if (
      await outcome(
        `${name} (sent, not verified)`,
        () => tablet.set(name, value),
        value,
      )
    ) {
      if (name === "remoteAdminPassword") tablet.password = value;
    }
  }

  let after: Settings;
  try {
    after = await tablet.listSettings();
  } catch (error) {
    env.log(`\nCould not read the settings back: ${(error as Error).message}`);
    return 2;
  }
  const verify = compare(wanted, after, overrides);
  if (verify.differ.length) {
    env.log(
      `\nStill different after applying (${verify.differ.length}). Fully did not take them, or needs a restart:`,
    );
    for (const { key, want, have } of verify.differ) {
      env.log(`  ${key}: ${show(have)} -> ${show(want)}`);
    }
  } else {
    env.log("\nRe-read the tablet: every setting matches the reference.");
  }
  if (result.differ.some(({ key }) => key === "startURL")) {
    env.log("The start URL changed: reload it on the tablet.");
  }
  return failed || verify.differ.length ? 1 : 0;
}

if (import.meta.main) {
  try {
    Deno.exit(await run(Deno.args));
  } catch (error) {
    console.error((error as Error).message);
    Deno.exit(2);
  }
}
