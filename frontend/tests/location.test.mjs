import assert from "node:assert/strict";
import test from "node:test";
import { locationValue, parseLocation } from "../src/location.ts";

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
