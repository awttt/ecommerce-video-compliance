import assert from "node:assert/strict";
import test from "node:test";

import { DOCK_RATIO, PREVIEW_DOCK_THRESHOLDS, nextDock, shouldDockPreview } from "./src/previewDock.ts";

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

test("once docked, a ratio nudged back over the cutoff stays docked", () => {
  const box = { top: 20, height: 380, intersectionRatio: 0.9 };
  assert.equal(shouldDockPreview(box), false);
  assert.equal(shouldDockPreview(box, 72, true), true);
});

test("a docked preview releases only after its top clears the header", () => {
  assert.equal(shouldDockPreview({ top: 72, height: 380, intersectionRatio: 0.2 }, 72, true), false);
  assert.equal(shouldDockPreview({ top: 40, height: 380, intersectionRatio: 0.99 }, 72, true), true);
});

test("layout shift after docking does not flip the preview back", () => {
  const first = nextDock({ top: -20, height: 500, intersectionRatio: 0.8 }, 400, false, null);
  assert.equal(first.docked, true);
  const shifted = nextDock({ top: 80, height: 140, intersectionRatio: 1 }, 400, true, first.anchor);
  assert.equal(shifted.docked, true);
  assert.deepEqual(shifted.anchor, first.anchor);
});

test("scrolling the frozen preview back under the header releases it", () => {
  const anchor = { pageTop: 300, height: 500 };
  const released = nextDock({ top: 200, height: 140, intersectionRatio: 1 }, 200, true, anchor);
  assert.equal(released.docked, false);
  assert.equal(released.anchor, null);
});
