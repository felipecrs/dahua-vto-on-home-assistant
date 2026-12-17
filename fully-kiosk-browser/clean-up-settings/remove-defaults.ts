import { differenceWith } from "npm:remeda@2";
import defaultSettings from "./default-settings.json" with { type: "json" };
import fullSettings from "./fully-settings.json" with { type: "json" };

function sortByKey(entries: [string, unknown][]) {
  return entries.sort(([key1], [key2]) => key1.localeCompare(key2));
}

function toEntries(obj: object) {
  const entries = Object.entries(obj);
  return sortByKey(entries);
}

function fromEntries(entries: [string, unknown][]) {
  const sortedEntries = sortByKey(entries);
  return Object.fromEntries(sortedEntries);
}

function toPrettyJson(obj: object) {
  return JSON.stringify(obj, null, 2);
}

const diffEntries = differenceWith(
  toEntries(fullSettings),
  toEntries(defaultSettings),
  // compare the values of the entries
  ([key1, value1], [key2, value2]) =>
    key1 === key2 && JSON.stringify(value1) === JSON.stringify(value2),
);

// Real credentials never reach the committed file. These settings are always
// written as placeholders, to be replaced before importing the file.
const placeholders = {
  kioskPin: "1234",
  remoteAdminPassword: "placeholder-change-me",
  wifiKey: "your-wifi-password",
  wifiSSID: "your-wifi-name",
};

// Dropped altogether: newer exports store the PIN and the password encrypted
// (*Enc) and the Wi-Fi network in wifiConfiguration, and the rest are other credentials.
const dropped = [
  "authPassword",
  "clientCaPassword",
  "kioskPinEnc",
  "kioskWifiPin",
  "mqttBrokerPassword",
  "remoteAdminPasswordEnc",
  "volumeLicenseKey",
  "wifiConfiguration",
  "wifiEnterprisePassword",
];

const kept = diffEntries.filter(
  ([key]) => !dropped.includes(key) && !(key in placeholders),
);
const diff = fromEntries([...kept, ...Object.entries(placeholders)]);

console.log(diff);

await Deno.writeTextFile(
  `${import.meta.dirname}/../fully-settings.json`,
  toPrettyJson(diff),
);
