import { Spin } from "antd";
import { useEffect, useRef, type ReactNode } from "react";
import videojs from "video.js";
import "video.js/dist/video-js.css";
import zhCN from "video.js/dist/lang/zh-CN.json";

videojs.addLanguage("zh-CN", zhCN);

export type PlayerControls = {
  seek: (seconds: number, options?: { play?: boolean }) => void;
  element: HTMLVideoElement | null;
};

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
  onReadyRef.current = onReady;
  onTimeRef.current = onTime;

  useEffect(() => {
    const host = hostRef.current;
    if (!host || !mediaUrl) return undefined;
    const element = document.createElement("video");
    element.className = "video-js vjs-big-play-centered";
    element.setAttribute("playsinline", "true");
    element.setAttribute("webkit-playsinline", "true");
    // 点在画面上时，WKWebView 会把视频地址当成一次页面跳转，工具页就白了。
    element.addEventListener("click", (event) => event.preventDefault());
    host.replaceChildren(element);
    const player = videojs(element, {
      controls: true,
      preload: "auto",
      language: "zh-CN",
      playsinline: true,
      userActions: { doubleClick: false },
      controlBar: { pictureInPictureToggle: false },
      sources: [{ src: mediaUrl, type: mimeType || "video/mp4" }],
    });
    player.on("loadeddata", () => {
      if ((player.currentTime() || 0) < 0.01) player.currentTime(0.01);
    });
    const notify = () => onTimeRef.current?.(player.currentTime() || 0, !element.paused);
    player.on("timeupdate", notify);
    player.on("seeked", notify);
    let releaseHold: (() => void) | null = null;
    onReadyRef.current({
      element,
      seek: (seconds, options) => {
        releaseHold?.();
        releaseHold = null;
        const target = Math.max(0, seconds);
        if (options?.play !== false) {
          player.currentTime(target);
          const pending = player.play();
          pending?.catch(() => undefined);
          return;
        }
        // 先停住再跳。立刻 pause 不会取消随后的 seek；seeked 后再停一次，避免跳转过程中出声。
        const hold = () => {
          element.pause();
        };
        const finish = () => {
          element.removeEventListener("seeked", onSeeked);
          element.removeEventListener("loadedmetadata", onReadyMeta);
          releaseHold = null;
          hold();
        };
        const onSeeked = () => finish();
        const onReadyMeta = () => {
          element.removeEventListener("loadedmetadata", onReadyMeta);
          if (Math.abs(element.currentTime - target) < 0.05) {
            finish();
            return;
          }
          element.addEventListener("seeked", onSeeked);
          hold();
          player.currentTime(target);
        };
        releaseHold = () => {
          element.removeEventListener("seeked", onSeeked);
          element.removeEventListener("loadedmetadata", onReadyMeta);
        };
        hold();
        if (element.readyState >= 1 && Math.abs(element.currentTime - target) < 0.05) {
          finish();
          return;
        }
        if (element.readyState === 0) {
          element.addEventListener("loadedmetadata", onReadyMeta);
          return;
        }
        element.addEventListener("seeked", onSeeked);
        player.currentTime(target);
      },
    });
    return () => {
      onReadyRef.current({ element: null, seek: () => undefined });
      player.dispose();
      host.replaceChildren();
    };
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
