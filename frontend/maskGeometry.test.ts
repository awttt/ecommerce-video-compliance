import assert from "node:assert/strict";
import test from "node:test";

import {
  applyToWholeMask,
  contentRect,
  dragPiece,
  newManualMask,
  pieceToRect,
  piecesAt,
  rectToPiece,
} from "./src/maskGeometry.ts";
import type { Mask, MaskPiece } from "./src/types.ts";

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

test("16:9 video in a 4:3 frame letterboxes the top and bottom", () => {
  const rect = contentRect(400, 300, 1600, 900);
  assert.ok(rect);
  assert.equal(rect.left, 0);
  assert.equal(rect.width, 400);
  assert.equal(rect.height, 225);
  assert.equal(rect.top, 37.5);
});

test("9:16 video pillarboxes the left and right", () => {
  const rect = contentRect(400, 300, 900, 1600);
  assert.ok(rect);
  assert.equal(rect.top, 0);
  assert.equal(rect.height, 300);
  assert.equal(rect.width, 168.75);
  assert.equal(rect.left, 115.625);
});

test("piecesAt is half-open and skips disabled masks", () => {
  const enabled = mask({ pieces: [piece({ start_sec: 1, end_sec: 2 })] });
  const disabled = mask({ id: "off", enabled: false, pieces: [piece()] });
  assert.deepEqual(piecesAt([enabled, disabled], 1).map(([item, index]) => [item.id, index]), [["m1", 0]]);
  assert.equal(piecesAt([enabled], 2).length, 0);
  assert.equal(piecesAt([enabled], 0.999).length, 0);
});

test("rectToPiece round-trips a piece inside the frame", () => {
  const content = { left: 10, top: 20, width: 200, height: 100 };
  const original = piece({ x: 0.25, y: 0.4, w: 0.5, h: 0.2 });
  const back = rectToPiece(pieceToRect(original, content), content, original);
  assert.ok(Math.abs(back.x - original.x) < 1e-6);
  assert.ok(Math.abs(back.y - original.y) < 1e-6);
  assert.ok(Math.abs(back.w - original.w) < 1e-6);
  assert.ok(Math.abs(back.h - original.h) < 1e-6);
});

test("dragPiece clamps a box that leaves the frame", () => {
  const moved = dragPiece(piece({ x: 0.1, y: 0.1, w: 0.2, h: 0.2 }), "move", -1, -1);
  assert.equal(moved.x, 0);
  assert.equal(moved.y, 0);
  assert.equal(moved.w, 0.2);
  assert.equal(moved.h, 0.2);
});

test("applyToWholeMask translates every piece", () => {
  const source = mask({
    pieces: [piece({ x: 0.1, y: 0.2 }), piece({ x: 0.4, y: 0.5, start_sec: 2, end_sec: 3 })],
  });
  const edited = { ...source.pieces[0], x: 0.2, y: 0.25 };
  const next = applyToWholeMask(source, 0, edited);
  assert.equal(next.pieces[0].x, 0.2);
  assert.equal(next.pieces[0].y, 0.25);
  assert.equal(next.pieces[1].x, 0.5);
  assert.equal(next.pieces[1].y, 0.55);
  assert.equal(next.pieces[1].start_sec, 2);
});

test("newManualMask clamps to the head and tail of the video", () => {
  const head = newManualMask(0, 10, "mosaic", null);
  assert.equal(head.pieces[0].start_sec, 0);
  assert.equal(head.pieces[0].end_sec, 1);
  assert.equal(head.pieces[0].x, 0.4);
  assert.equal(head.pieces[0].y, 0.45);
  assert.equal(head.pieces[0].w, 0.2);
  assert.equal(head.pieces[0].h, 0.1);
  assert.equal(head.manual, true);
  assert.match(head.id, /^u/);
  const tail = newManualMask(10, 10, "blur", null);
  assert.equal(tail.pieces[0].start_sec, 9);
  assert.equal(tail.pieces[0].end_sec, 10);
});
