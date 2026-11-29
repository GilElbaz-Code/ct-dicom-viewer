import assert from "node:assert/strict";
import { test } from "vitest";
import { knownIndex, locationValue, parseLocation } from "../src/location.ts";

test("switching units and pressing Show retains the lower slice chosen at a midpoint", () => {
  const located = { index: 0, z: -10 };
  const index = locationValue("index", { z: -8.75 }, located);
  assert.deepEqual(parseLocation("index", index), { index: 0 });
  assert.equal(locationValue("mm", { index }, located), -10);
});

test("conversion waits for the located slice and preserves its full coordinate", () => {
  const target = { index: 2 };
  assert.equal(locationValue("mm", target), "");
  const z = locationValue("mm", target, { index: 2, z: 0.0041 });
  assert.deepEqual(parseLocation("mm", z), { z: 0.0041 });
});

test("an index names its image at once; a location in mm or an index outside the scan waits for the API", () => {
  assert.equal(knownIndex({ index: 4 }, 5), 4);
  assert.equal(knownIndex({ z: -10 }, 5), undefined);
  assert.equal(knownIndex({ index: 5 }, 5), undefined);
  assert.equal(knownIndex({ index: 1.5 }, 5), undefined);
});
