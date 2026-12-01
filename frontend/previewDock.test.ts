import assert from "node:assert/strict";
import test from "node:test";

import { DOCK_RATIO, PREVIEW_DOCK_THRESHOLDS, shouldDockPreview } from "./src/previewDock.ts";

test("the dock cutoff is observed, not skipped between thresholds", () => {
  assert.ok(PREVIEW_DOCK_THRESHOLDS.includes(DOCK_RATIO));
});

test("a preview still on screen stays in place", () => {
  assert.equal(shouldDockPreview({ top: 120, height: 380, intersectionRatio: 1 }), false);
  assert.equal(shouldDockPreview({ top: 80, height: 380, intersectionRatio: 0.95 }), false);
  assert.equal(shouldDockPreview({ top: 40, height: 380, intersectionRatio: 0.9 }), false);
});

test("a preview scrolled above the header docks", () => {
  assert.equal(shouldDockPreview({ top: -320, height: 380, intersectionRatio: 0 }), true);
  assert.equal(shouldDockPreview({ top: -105, height: 380, intersectionRatio: 0.53 }), true);
  assert.equal(shouldDockPreview({ top: 20, height: 380, intersectionRatio: 0.15 }), true);
});

test("a preview still below the fold does not dock", () => {
  assert.equal(shouldDockPreview({ top: 900, height: 380, intersectionRatio: 0 }), false);
});

test("an empty box does not dock", () => {
  assert.equal(shouldDockPreview({ top: -10, height: 0, intersectionRatio: 0 }), false);
});
