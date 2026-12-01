/** 播放器上一次点击该怎么处理。控件交给 video.js，画面只拦跳转。 */
export type PlayerClickIntent = "ignore" | "block" | "toggle";

export type PlayerClickTarget = "control" | "video" | "poster" | "surface";

/**
 * 控件和中间的大播放按钮自己会切换播放。
 * 点在 video 或封面上时，video.js 也会切换，这里只 preventDefault，避免点两次。
 * 画面不接点击时，事件落在播放器根节点，要在这里切换。
 */
export function playerClickIntent(target: PlayerClickTarget): PlayerClickIntent {
  if (target === "control") return "ignore";
  if (target === "video" || target === "poster") return "block";
  return "toggle";
}

const CONTROL_SELECTOR = [
  ".vjs-control-bar",
  ".vjs-big-play-button",
  ".vjs-menu",
  ".vjs-modal-dialog",
  ".vjs-loading-spinner",
].join(", ");

export function classifyPlayerClick(target: Element): PlayerClickTarget {
  if (target.closest(CONTROL_SELECTOR)) return "control";
  if (target.closest("video")) return "video";
  if (target.closest(".vjs-poster")) return "poster";
  return "surface";
}
