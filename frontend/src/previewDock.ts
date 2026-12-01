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

/** 收起前记下的预览位置。侧贴后布局会变，不能再用变过的盒子判断。 */
export interface DockAnchor {
  pageTop: number;
  height: number;
}

/**
 * 预览顶边滚进顶栏、原地已经看不全时收到侧面。还完整留在顶栏下面，或还在下方没滚到，保持原位。
 * 已经收到侧面后，要等顶边回到顶栏下面才放开。临界值附近布局一变就会把露出比例抬回去，没有这段间隔就会来回切。
 */
export function shouldDockPreview(box: DockBox, header = 72, docked = false): boolean {
  if (box.height <= 0) return false;
  if (docked) return box.top < header;
  if (box.top >= header) return false;
  return box.intersectionRatio < DOCK_RATIO;
}

/** 用收起前的位置和当前滚动距离决定要不要继续侧贴。 */
export function nextDock(live: DockBox, scrollY: number, docked: boolean, anchor: DockAnchor | null, header = 72): { docked: boolean; anchor: DockAnchor | null } {
  const frozen = docked ? anchor : null;
  const top = frozen ? frozen.pageTop - scrollY : live.top;
  const height = frozen ? frozen.height : live.height;
  const stay = shouldDockPreview(
    { top, height, intersectionRatio: live.intersectionRatio },
    header,
    Boolean(frozen),
  );
  if (!stay) return { docked: false, anchor: null };
  return {
    docked: true,
    anchor: frozen ?? { pageTop: live.top + scrollY, height: live.height },
  };
}
