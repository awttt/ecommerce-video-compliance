import assert from "node:assert/strict";
import test from "node:test";

import { playerClickIntent } from "./src/playerClick.ts";

test("control clicks stay with video.js", () => {
  assert.equal(playerClickIntent("control"), "ignore");
});

test("a click on the video only blocks the document navigation", () => {
  assert.equal(playerClickIntent("video"), "block");
  assert.equal(playerClickIntent("poster"), "block");
});

test("a click on the player surface toggles playback", () => {
  assert.equal(playerClickIntent("surface"), "toggle");
});
