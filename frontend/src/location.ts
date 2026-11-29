import type { Located, SliceTarget } from "./api";

export type LocationUnit = "mm" | "index";

export function parseLocation(unit: LocationUnit, input: string | number): SliceTarget | undefined {
  const value = Number(input);
  if (input === "" || !Number.isFinite(value)) return undefined;
  return unit === "mm" ? { z: value } : { index: value };
}

/** The slice an index target names, known without asking the API. A location in mm, or a bad index, needs the API. */
export function knownIndex(target: SliceTarget, numSlices: number): number | undefined {
  if (!("index" in target)) return undefined;
  return Number.isInteger(target.index) && target.index >= 0 && target.index < numSlices ? target.index : undefined;
}

/** Keep a requested coordinate in its own unit. Use the located slice for the other unit. */
export function locationValue(unit: LocationUnit, target: SliceTarget, slice?: Located): number | "" {
  if (unit === "mm") return "z" in target ? target.z : (slice?.z ?? "");
  return "index" in target ? target.index : (slice?.index ?? "");
}
