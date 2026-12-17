import assert from "node:assert/strict";
import test from "node:test";

import { greeting } from "../src/app.js";

test("greeting identifies the bridge fixture", () => {
  assert.match(greeting("world"), /Hello from Tim bridge, world!/);
});
