import { Spin } from "antd";
import { useEffect, useRef, type ReactNode } from "react";
import videojs from "video.js";
import "video.js/dist/video-js.css";
import zhCN from "video.js/dist/lang/zh-CN.json";

import { classifyPlayerClick, playerClickIntent } from "./playerClick";

videojs.addLanguage("zh-CN", zhCN);

export type PlayerControls = {
  seek: (seconds: number, options?: { play?: boolean }) => void;
  element: HTMLVideoElement | null;
};

function sourceKey(url: string, mime: string): string {
  return `${url}\n${mime}`;
}

type PreviewPlayer = {
  el: () => Element | null;
  on: (type: string, listener: () => void) => void;
  currentTime: (seconds?: number) => number | undefined;
  play: () => Promise<void> | undefined;
  pause: () => void;
  paused: () => boolean;
  src: (source: { src: string; type: string }) => void;
  dispose: () => void;
  isDisposed: () => boolean;
};

function mountPlayer(element: HTMLVideoElement, url: string, mime: string): PreviewPlayer {
  // video.js 的 Player 类型在循环引用里会丢掉这些方法，这里按实际调用收窄。
  return videojs(element, {
    controls: true,
    preload: "auto",
    language: "zh-CN",
    playsinline: true,
    userActions: { doubleClick: false },
    controlBar: { pictureInPictureToggle: false },
    sources: [{ src: url, type: mime }],
  }) as PreviewPlayer;
}

function liveVideo(player: PreviewPlayer, fallback: HTMLVideoElement): HTMLVideoElement {
  const found = player.el()?.querySelector("video");
  return found instanceof HTMLVideoElement ? found : fallback;
}

export function VideoPane({
  mediaUrl,
  mimeType,
  emptyText,
  loading = false,
  overlay = null,
  onReady,
  onTime,
}: {
  mediaUrl: string | null;
  mimeType: string;
  emptyText: string;
  loading?: boolean;
  overlay?: ReactNode;
  onReady: (player: PlayerControls) => void;
  onTime?: (seconds: number, playing: boolean) => void;
}) {
  const hostRef = useRef<HTMLDivElement>(null);
  const onReadyRef = useRef(onReady);
  const onTimeRef = useRef(onTime);
  const mediaUrlRef = useRef(mediaUrl);
  const mimeRef = useRef(mimeType);
  const playerRef = useRef<PreviewPlayer | null>(null);
  const appliedKey = useRef<string | null>(null);
  const publishRef = useRef<() => void>(() => undefined);
  onReadyRef.current = onReady;
  onTimeRef.current = onTime;
  mediaUrlRef.current = mediaUrl;
  mimeRef.current = mimeType;
  const playerOpen = mediaUrl ? "on" : "off";

  useEffect(() => {
    const host = hostRef.current;
    const openingUrl = mediaUrlRef.current;
    if (!host || !openingUrl) return undefined;
    const openingMime = mimeRef.current || "video/mp4";
    const element = document.createElement("video");
    element.className = "video-js vjs-big-play-centered";
    element.setAttribute("playsinline", "true");
    element.setAttribute("webkit-playsinline", "true");
    host.replaceChildren(element);
    const player = mountPlayer(element, openingUrl, openingMime);
    playerRef.current = player;
    appliedKey.current = sourceKey(openingUrl, openingMime);
    const tech = () => liveVideo(player, element);
    const root = player.el();
    if (!root) {
      player.dispose();
      playerRef.current = null;
      appliedKey.current = null;
      return undefined;
    }
    const onClick = (event: Event) => {
      const target = event.target;
      if (!(target instanceof Element)) return;
      const intent = playerClickIntent(classifyPlayerClick(target));
      if (intent === "ignore") return;
      // 点在画面上时，WKWebView 会把视频地址当成一次页面跳转。控件自己的点击不能拦。
      event.preventDefault();
      if (intent === "block") return;
      if (player.paused()) {
        const pending = player.play();
        pending?.catch(() => undefined);
        return;
      }
      player.pause();
    };
    root.addEventListener("click", onClick, true);
    player.on("loadeddata", () => {
      if ((player.currentTime() || 0) < 0.01) player.currentTime(0.01);
    });
    const notify = () => onTimeRef.current?.(player.currentTime() || 0, !tech().paused);
    player.on("timeupdate", notify);
    player.on("seeked", notify);
    let releaseHold: (() => void) | null = null;
    const controls: PlayerControls = {
      element: tech(),
      seek: (seconds, options) => {
        releaseHold?.();
        releaseHold = null;
        const node = tech();
        const target = Math.max(0, seconds);
        if (options?.play !== false) {
          player.currentTime(target);
          const pending = player.play();
          pending?.catch(() => undefined);
          return;
        }
        // 先停住再跳。立刻 pause 不会取消随后的 seek；seeked 后再停一次，避免跳转过程中出声。
        const hold = () => {
          node.pause();
        };
        const finish = () => {
          node.removeEventListener("seeked", onSeeked);
          node.removeEventListener("loadedmetadata", onReadyMeta);
          releaseHold = null;
          hold();
        };
        const onSeeked = () => finish();
        const onReadyMeta = () => {
          node.removeEventListener("loadedmetadata", onReadyMeta);
          if (Math.abs(node.currentTime - target) < 0.05) {
            finish();
            return;
          }
          node.addEventListener("seeked", onSeeked);
          hold();
          player.currentTime(target);
        };
        releaseHold = () => {
          node.removeEventListener("seeked", onSeeked);
          node.removeEventListener("loadedmetadata", onReadyMeta);
        };
        hold();
        if (node.readyState >= 1 && Math.abs(node.currentTime - target) < 0.05) {
          finish();
          return;
        }
        if (node.readyState === 0) {
          node.addEventListener("loadedmetadata", onReadyMeta);
          return;
        }
        node.addEventListener("seeked", onSeeked);
        player.currentTime(target);
      },
    };
    const publish = () => {
      controls.element = tech();
      onReadyRef.current(controls);
    };
    publishRef.current = publish;
    publish();
    return () => {
      publishRef.current = () => undefined;
      root.removeEventListener("click", onClick, true);
      onReadyRef.current({ element: null, seek: () => undefined });
      try {
        tech().pause();
      } catch {
        // 元素已经拆掉时不用再停。
      }
      appliedKey.current = null;
      playerRef.current = null;
      player.dispose();
      if (host.isConnected) host.replaceChildren();
    };
    // 换原视频和剪辑结果时不拆播放器。拆掉再造，WKWebView 会留下一层吃掉点击的画面。
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [playerOpen]);

  useEffect(() => {
    const player = playerRef.current;
    if (!player || !mediaUrl || player.isDisposed()) return;
    const key = sourceKey(mediaUrl, mimeType || "video/mp4");
    if (appliedKey.current === key) return;
    appliedKey.current = key;
    player.pause();
    player.src({ src: mediaUrl, type: mimeType || "video/mp4" });
    publishRef.current();
  }, [mediaUrl, mimeType]);

  if (!mediaUrl) {
    return (
      <div className="video-empty">
        {loading ? (
          <Spin size="large" />
        ) : (
          <div className="empty-state">
            <span className="empty-mark">
              <svg width={22} height={22} viewBox="0 0 24 24" fill="none" aria-hidden="true">
                <rect x="3" y="5" width="18" height="14" rx="3" stroke="currentColor" strokeWidth="1.6" />
                <path d="M10 9.5l5 2.5-5 2.5v-5z" fill="currentColor" />
              </svg>
            </span>
            <span className="empty-title">{emptyText}</span>
          </div>
        )}
      </div>
    );
  }
  return (
    <div className="video-wrap">
      <div className="video-shell" ref={hostRef} />
      {overlay}
    </div>
  );
}
