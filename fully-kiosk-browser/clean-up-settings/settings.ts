import defaultSettings from "./default-settings.json" with { type: "json" };

export type Settings = Record<string, unknown>;

export { defaultSettings };

// Real credentials never reach the committed file. These settings are always
// written as placeholders, to be replaced before importing the file.
export const placeholders = {
  kioskPin: "1234",
  remoteAdminPassword: "placeholder-change-me",
  wifiKey: "your-wifi-password",
  wifiSSID: "your-wifi-name",
};

// Dropped altogether: newer exports store the PIN and the password encrypted
// (*Enc) and the Wi-Fi network in wifiConfiguration, and the rest are other
// credentials and the address or user name of other services.
export const dropped = [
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
];

// Different on every tablet, so the reference only holds an example.
export const perTablet = ["deviceName", "startURL"];

// Fully reports numbers and booleans as strings in some places and as native
// values in others, so compare their text.
export const same = (a: unknown, b: unknown) => String(a) === String(b);

export function sortByKey(settings: Settings): Settings {
  return Object.fromEntries(
    Object.entries(settings).sort(([a], [b]) => a.localeCompare(b)),
  );
}

export function toPrettyJson(settings: Settings) {
  return JSON.stringify(sortByKey(settings), null, 2) + "\n";
}

/** Keeps the settings that differ from Fully's defaults, with the credentials replaced by placeholders. */
export function removeDefaults(settings: Settings): Settings {
  const kept = Object.entries(settings).filter(
    ([key, value]) =>
      !dropped.includes(key) &&
      !(key in placeholders) &&
      !(key in defaultSettings &&
        same(value, (defaultSettings as Settings)[key])),
  );
  return sortByKey({ ...Object.fromEntries(kept), ...placeholders });
}
