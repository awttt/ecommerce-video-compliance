import assert from "node:assert/strict";
import test from "node:test";

import { samePlan } from "./src/planDirty.ts";
import type { CutSpan, Mask, MaskPiece } from "./src/types.ts";

function piece(partial: Partial<MaskPiece> = {}): MaskPiece {
  return { start_sec: 1, end_sec: 2, x: 0.2, y: 0.3, w: 0.2, h: 0.1, ...partial };
}

function mask(partial: Partial<Mask> = {}): Mask {
  return {
    id: "m1",
    enabled: true,
    manual: false,
    style: "mosaic",
    sticker: null,
    text: "99",
    category: "价格",
    method: "tracked",
    pieces: [piece()],
    ...partial,
  };
}

function cut(partial: Partial<CutSpan> = {}): CutSpan {
  return { start_sec: 1, end_sec: 2, ...partial };
}

test("identical plans compare equal", () => {
  const cuts = [cut(), cut({ start_sec: 3, end_sec: 4 })];
  const masks = [mask(), mask({ id: "m2", style: "blur" })];
  assert.equal(samePlan(cuts, masks, [cut(), cut({ start_sec: 3, end_sec: 4 })], [mask(), mask({ id: "m2", style: "blur" })]), true);
});

test("empty cuts and empty masks compare equal", () => {
  assert.equal(samePlan([], [], [], []), true);
});

test("a 0.002 shift in a cut start counts as dirty", () => {
  assert.equal(samePlan([cut({ start_sec: 1.002 })], [], [cut({ start_sec: 1 })], []), false);
});

test("a 0.002 shift in a mask x counts as dirty", () => {
  assert.equal(samePlan([], [mask({ pieces: [piece({ x: 0.202 })] })], [], [mask()]), false);
});

test("flipping mask enabled counts as dirty", () => {
  assert.equal(samePlan([], [mask({ enabled: false })], [], [mask({ enabled: true })]), false);
});

test("reordered but identical masks still compare equal", () => {
  const first = mask({ id: "a" });
  const second = mask({ id: "b", style: "blur", pieces: [piece({ x: 0.5 })] });
  assert.equal(samePlan([], [second, first], [], [first, second]), true);
});

test("a different number of cuts counts as dirty", () => {
  assert.equal(samePlan([cut()], [], [], []), false);
});

test("a different number of masks counts as dirty", () => {
  assert.equal(samePlan([], [mask()], [], []), false);
});

test("a different number of pieces counts as dirty", () => {
  const two = mask({ pieces: [piece(), piece({ start_sec: 3, end_sec: 4 })] });
  assert.equal(samePlan([], [two], [], [mask()]), false);
});

test("text, category and method are ignored", () => {
  const edited = mask({ text: "129", category: "品牌", method: "manual" });
  assert.equal(samePlan([], [edited], [], [mask()]), true);
});
