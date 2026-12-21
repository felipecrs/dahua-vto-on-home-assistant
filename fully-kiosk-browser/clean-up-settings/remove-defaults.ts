import fullSettings from "./fully-settings.json" with { type: "json" };
import { removeDefaults, toPrettyJson } from "./settings.ts";

const diff = removeDefaults(fullSettings);

console.log(diff);

await Deno.writeTextFile(
  `${import.meta.dirname}/../fully-settings.json`,
  toPrettyJson(diff),
);
