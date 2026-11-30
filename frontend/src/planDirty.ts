import type { CutSpan, Mask } from "./types";

const EPS = 0.001;

function near(a: number, b: number): boolean {
  return Math.abs(a - b) <= EPS;
}

function sameCuts(a: readonly CutSpan[], b: readonly CutSpan[]): boolean {
  if (a.length !== b.length) return false;
  for (let i = 0; i < a.length; i += 1) {
    if (!near(a[i].start_sec, b[i].start_sec)) return false;
    if (!near(a[i].end_sec, b[i].end_sec)) return false;
  }
  return true;
}

function sameMask(a: Mask, b: Mask): boolean {
  if (a.enabled !== b.enabled) return false;
  if (a.style !== b.style) return false;
  if (a.sticker !== b.sticker) return false;
  if (a.pieces.length !== b.pieces.length) return false;
  for (let i = 0; i < a.pieces.length; i += 1) {
    const left = a.pieces[i];
    const right = b.pieces[i];
    if (!near(left.start_sec, right.start_sec)) return false;
    if (!near(left.end_sec, right.end_sec)) return false;
    if (!near(left.x, right.x)) return false;
    if (!near(left.y, right.y)) return false;
    if (!near(left.w, right.w)) return false;
    if (!near(left.h, right.h)) return false;
  }
  return true;
}

function byId(a: Mask, b: Mask): number {
  if (a.id < b.id) return -1;
  if (a.id > b.id) return 1;
  return 0;
}

/** 当前编辑方案和服务端已生成的方案是否一致。删除段和遮挡都要比。 */
export function samePlan(
  cuts: readonly CutSpan[],
  masks: readonly Mask[],
  savedCuts: readonly CutSpan[],
  savedMasks: readonly Mask[],
): boolean {
  if (!sameCuts(cuts, savedCuts)) return false;
  if (masks.length !== savedMasks.length) return false;
  const current = [...masks].sort(byId);
  const saved = [...savedMasks].sort(byId);
  for (let i = 0; i < current.length; i += 1) {
    if (!sameMask(current[i], saved[i])) return false;
  }
  return true;
}
