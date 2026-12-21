// deno test --allow-net=127.0.0.1 --allow-read --allow-write fully-kiosk-browser
import {
  assertEquals,
  assertFalse,
  assertRejects,
  assertStringIncludes,
} from "jsr:@std/assert@1";
import { defaultSettings } from "./clean-up-settings/settings.ts";
import { type Env, maskPassword, parseSecrets, run } from "./sync-settings.ts";

const secretValues = [
  "enc-secret",
  "tablet-pw",
  "new-pw",
  "pin-0420",
  "wifi-name-x",
  "wifi-pass-x",
];

const reference = {
  batteryWarning: "30",
  disablePowerButton: false,
  enablePullToRefresh: true,
  kioskPin: "1234",
  remoteAdminPassword: "placeholder-change-me",
  screenBrightness: "200",
  startURL: "http://homeassistant.local:8123/lovelace/0",
  wifiKey: "your-wifi-password",
  wifiSSID: "your-wifi-name",
};

/** A tablet that answers like Fully's Remote Admin, and remembers what it was asked. */
function fakeTablet({ echoValues = false } = {}) {
  const live: Record<string, unknown> = {
    ...defaultSettings,
    ...reference,
    batteryWarning: 30, // Fully may report a number where the file has text.
    brandNewSetting: "50", // Not in default-settings.json.
    screenBrightness: "120",
    startURL: "http://another-dashboard.local/",
    deviceName: "Kitchen",
    actionBarTitle: "Kept by hand",
    kioskPin: "tablet-pin",
    kioskPinEnc: "enc-secret",
    remoteAdminPassword: "tablet-pw",
    wifiKey: "tablet-wifi-key",
  };
  delete live.disablePowerButton; // This Fully does not list it.
  let password = "tablet-pw";
  const sets: string[] = [];
  const server = Deno.serve(
    { hostname: "127.0.0.1", port: 0, onListen() {} },
    (request) => {
      const query = new URL(request.url).searchParams;
      if (query.get("password") !== password) {
        return Response.json({ status: "Error", statustext: "Please login" });
      }
      const cmd = query.get("cmd");
      if (cmd === "listSettings") return Response.json(live);
      const key = query.get("key")!;
      const value = query.get("value")!;
      sets.push(`${cmd} ${key}`);
      if (echoValues) {
        return Response.json({
          status: "Error",
          statustext: `Cannot set ${key} to ${value}`,
        });
      }
      live[key] = cmd === "setBooleanSetting" ? value === "true" : value;
      if (key === "remoteAdminPassword") password = value;
      return Response.json({ status: "OK", statustext: `Saved ${key}` });
    },
  );
  return {
    host: `127.0.0.1:${server.addr.port}`,
    live,
    sets,
    close: () => server.shutdown(),
  };
}

async function setup(secrets = "") {
  const dir = await Deno.makeTempDir();
  const referencePath = `${dir}/fully-settings.json`;
  const secretsPath = `${dir}/secrets.yaml`;
  await Deno.writeTextFile(referencePath, JSON.stringify(reference));
  if (secrets) await Deno.writeTextFile(secretsPath, secrets);
  const output: string[] = [];
  const env: Env = {
    log: (line) => output.push(line),
    ask: (message) => message.startsWith("Current") ? "tablet-pw" : null,
    referencePath,
    secretsPath,
  };
  return { env, output, text: () => output.join("\n"), referencePath };
}

Deno.test("diff reports a real difference and ignores credentials", async () => {
  const tablet = fakeTablet();
  const { env, text } = await setup();
  try {
    assertEquals(await run(["diff", tablet.host], env), 1);
    assertStringIncludes(
      text(),
      'screenBrightness: reference "200", tablet "120"',
    );
    assertStringIncludes(text(), "actionBarTitle");
    assertStringIncludes(text(), "this Fully does not list them");
    assertStringIncludes(text(), "not in default-settings.json");
    assertFalse(text().includes("brandNewSetting"));
    assertStringIncludes(text(), "ignored");
    for (const ignored of ["startURL", "kioskPin", "wifiKey", "Kitchen"]) {
      assertFalse(text().includes(ignored), ignored);
    }

    tablet.live.screenBrightness = "200";
    assertEquals(await run(["diff", tablet.host], env), 0);
    // --set brings a per-tablet key back into the comparison.
    assertEquals(
      await run(
        ["diff", tablet.host, "--set", "startURL=http://x.local/"],
        env,
      ),
      1,
    );
  } finally {
    await tablet.close();
  }
});

Deno.test("apply is a dry run unless --yes is given", async () => {
  const tablet = fakeTablet();
  const { env, text } = await setup("kioskPin: pin-0420");
  try {
    assertEquals(await run(["apply", tablet.host], env), 0);
    assertEquals(tablet.sets, []);
    assertEquals(tablet.live.screenBrightness, "120");
    assertStringIncludes(text(), "Tablet: http://127.0.0.1:");
    assertStringIncludes(text(), 'screenBrightness: "120" -> "200"');
    assertStringIncludes(text(), "Dry run");
  } finally {
    await tablet.close();
  }
});

Deno.test("apply --yes sends only the differing keys, credentials from the file, password last", async () => {
  const tablet = fakeTablet();
  const { env, text } = await setup(
    [
      "# comment",
      "remoteAdminPassword: new-pw",
      "kioskPin: pin-0420",
      "wifiSSID: wifi-name-x",
      "wifiKey: wifi-pass-x",
    ].join("\n"),
  );
  try {
    tablet.live.enablePullToRefresh = false;
    // The tablet still has its old password, so it is asked for.
    assertEquals(await run(["apply", tablet.host, "--yes"], env), 0);
    assertEquals(tablet.sets, [
      "setBooleanSetting enablePullToRefresh",
      "setStringSetting screenBrightness",
      "setStringSetting wifiSSID",
      "setStringSetting wifiKey",
      "setStringSetting kioskPin",
      "setStringSetting remoteAdminPassword",
    ]);
    assertEquals(tablet.live.enablePullToRefresh, true);
    assertEquals(tablet.live.screenBrightness, "200");
    assertEquals(tablet.live.startURL, "http://another-dashboard.local/");
    assertStringIncludes(text(), "every setting matches");
  } finally {
    await tablet.close();
  }
});

Deno.test("secrets never reach the output or an error", async () => {
  const tablet = fakeTablet();
  const { env, text } = await setup(
    "remoteAdminPassword: new-pw\nkioskPin: pin-0420\nwifiKey: wifi-pass-x",
  );
  try {
    await run(["apply", tablet.host, "--yes"], env);
    // A tablet that refuses the credentials and says what it was sent.
    const refusing = fakeTablet({ echoValues: true });
    try {
      assertEquals(await run(["apply", refusing.host, "--yes"], env), 1);
    } finally {
      await refusing.close();
    }
    assertStringIncludes(text(), "FAILED  kioskPin");
    // Nothing listens on the port of a tablet that was shut down.
    const gone = fakeTablet();
    await gone.close();
    const error = await assertRejects(() => run(["diff", gone.host], env));
    // Older Deno versions quote the whole request URL in the error.
    const quoted =
      "error sending request for url (http://h:2323/?cmd=setStringSetting&key=wifiKey&value=s3cr3t&type=json&password=p%40ss%29): refused";
    const masked = maskPassword(quoted, "p@ss)");
    assertFalse(masked.includes("p%40ss") || masked.includes("s3cr3t"));
    for (const secret of secretValues) {
      assertFalse(text().includes(secret), secret);
      assertFalse((error as Error).message.includes(secret), secret);
    }
    // The cause of the failure may quote the URL, with the password masked.
    assertFalse(/password=(?!\*\*\*)/.test((error as Error).message));
    await assertRejects(
      () => run(["apply", tablet.host, "--set", "kioskPin=1111"], env),
      Error,
      "secrets.yaml",
    );
    // The example file's values are not real credentials.
    await Deno.writeTextFile(env.secretsPath, "kioskPin: 1234");
    await assertRejects(
      () => run(["apply", tablet.host, "--yes"], env),
      Error,
      "example value",
    );
  } finally {
    await tablet.close();
  }
});

Deno.test("secrets file parses as text, comments and quotes aside", () => {
  assertEquals(
    parseSecrets(
      "# note\nkioskPin: \"0420\"\nwifiSSID: My Net\nwifiKey: 'a: b #c'\r\nremoteAdminPassword:   pw  # note\n\n",
    ),
    {
      kioskPin: "0420",
      wifiSSID: "My Net",
      wifiKey: "a: b #c",
      remoteAdminPassword: "pw",
    },
  );
});
