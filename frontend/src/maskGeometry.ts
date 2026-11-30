import type { Mask, MaskPiece, MaskStyle } from "./types";

export interface Rect {
  left: number;
  top: number;
  width: number;
  height: number;
}

const MIN_SIZE = 0.005;

function clamp(value: number, min: number, max: number): number {
  return Math.min(max, Math.max(min, value));
}

function fitPiece(piece: MaskPiece): MaskPiece {
  const width = Math.min(1, Math.max(MIN_SIZE, piece.w));
  const height = Math.min(1, Math.max(MIN_SIZE, piece.h));
  return {
    ...piece,
    x: clamp(piece.x, 0, 1 - width),
    y: clamp(piece.y, 0, 1 - height),
    w: width,
    h: height,
  };
}

/** video 元素里实际画面的位置（object-fit: contain 的黑边去掉）。视频尺寸未知时返回 null。 */
export function contentRect(elementW: number, elementH: number, videoW: number, videoH: number): Rect | null {
  if (!(elementW > 0) || !(elementH > 0) || !(videoW > 0) || !(videoH > 0)) return null;
  const scale = Math.min(elementW / videoW, elementH / videoH);
  const width = videoW * scale;
  const height = videoH * scale;
  return {
    left: (elementW - width) / 2,
    top: (elementH - height) / 2,
    width,
    height,
  };
}

/** 当前时刻要显示的分段：start_sec <= t < end_sec。只含启用的遮挡。 */
export function piecesAt(masks: Mask[], t: number): Array<[Mask, number]> {
  const found: Array<[Mask, number]> = [];
  for (const mask of masks) {
    if (!mask.enabled) continue;
    mask.pieces.forEach((piece, index) => {
      if (piece.start_sec <= t && t < piece.end_sec) found.push([mask, index]);
    });
  }
  return found;
}

/** 分段框（0–1）换成覆盖层里的像素矩形。 */
export function pieceToRect(piece: MaskPiece, content: Rect): Rect {
  return {
    left: content.left + piece.x * content.width,
    top: content.top + piece.y * content.height,
    width: piece.w * content.width,
    height: piece.h * content.height,
  };
}

/** 覆盖层像素矩形换回 0–1，并夹在 [0, 1] 内，宽高至少 0.005。 */
export function rectToPiece(rect: Rect, content: Rect, base: MaskPiece): MaskPiece {
  return fitPiece({
    ...base,
    x: (rect.left - content.left) / content.width,
    y: (rect.top - content.top) / content.height,
    w: rect.width / content.width,
    h: rect.height / content.height,
  });
}

/** 拖动或缩放。handle 为 move | nw | ne | sw | se。dx/dy 是 0–1 的增量。结果夹在画面内。 */
export function dragPiece(piece: MaskPiece, handle: string, dx: number, dy: number): MaskPiece {
  let x = piece.x;
  let y = piece.y;
  let width = piece.w;
  let height = piece.h;
  const west = handle === "nw" || handle === "sw";
  const east = handle === "ne" || handle === "se";
  const north = handle === "nw" || handle === "ne";
  const south = handle === "sw" || handle === "se";
  if (handle === "move") {
    x += dx;
    y += dy;
  } else {
    if (west) {
      x += dx;
      width -= dx;
    } else if (east) {
      width += dx;
    }
    if (north) {
      y += dy;
      height -= dy;
    } else if (south) {
      height += dy;
    }
  }
  if (width < MIN_SIZE) {
    if (west) x -= MIN_SIZE - width;
    width = MIN_SIZE;
  }
  if (height < MIN_SIZE) {
    if (north) y -= MIN_SIZE - height;
    height = MIN_SIZE;
  }
  return fitPiece({ ...piece, x, y, w: width, h: height });
}

/** 把一个分段的改动按同样的位移和缩放比例套到整条遮挡的所有分段上。 */
export function applyToWholeMask(mask: Mask, index: number, edited: MaskPiece): Mask {
  const base = mask.pieces[index];
  if (!base) return mask;
  const dx = edited.x - base.x;
  const dy = edited.y - base.y;
  const sx = base.w ? edited.w / base.w : 1;
  const sy = base.h ? edited.h / base.h : 1;
  return {
    ...mask,
    pieces: mask.pieces.map((piece, pieceIndex) => {
      if (pieceIndex === index) return fitPiece(edited);
      return fitPiece({
        ...piece,
        x: piece.x + dx,
        y: piece.y + dy,
        w: piece.w * sx,
        h: piece.h * sy,
      });
    }),
  };
}

/** 新建手动遮挡：一个分段，时间 [t - 1, t + 1] 夹到 [0, duration]，框在画面中央 20% × 10%。 */
export function newManualMask(t: number, duration: number, style: MaskStyle, sticker: string | null): Mask {
  const limit = Math.max(0, duration);
  const start = clamp(t - 1, 0, limit);
  const end = clamp(t + 1, 0, limit);
  return {
    id: `u${Date.now().toString(36)}`,
    enabled: true,
    manual: true,
    style,
    sticker,
    text: "",
    category: "",
    method: "manual",
    pieces: [
      {
        start_sec: start,
        end_sec: end > start ? end : start,
        x: 0.4,
        y: 0.45,
        w: 0.2,
        h: 0.1,
      },
    ],
  };
}
