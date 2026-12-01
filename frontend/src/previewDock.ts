export interface DockBox {
  top: number;
  height: number;
  intersectionRatio: number;
}

/** 露出的比例低于这个值就认为原地已经看不全。 */
export const DOCK_RATIO = 0.85;

/**
 * IntersectionObserver 只在跨过 threshold 时回调，0.85 必须列在里面，
 * 否则实际要等露出比例掉到相邻的下一档（0.6）才发现，侧贴会晚一大截。
 */
export const PREVIEW_DOCK_THRESHOLDS = [0, 0.2, 0.4, 0.6, DOCK_RATIO, 1];

/** 预览顶边滚进顶栏、原地已经看不全时收到侧面。还完整留在顶栏下面，或还在下方没滚到，保持原位。 */
export function shouldDockPreview(box: DockBox, header = 72): boolean {
  if (box.height <= 0) return false;
  if (box.top >= header) return false;
  return box.intersectionRatio < DOCK_RATIO;
}
