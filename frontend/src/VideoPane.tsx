import { Spin } from "antd";
import { useEffect, useRef, useState, type ReactNode } from "react";
import videojs from "video.js";
import "video.js/dist/video-js.css";
import zhCN from "video.js/dist/lang/zh-CN.json";

videojs.addLanguage("zh-CN", zhCN);

export type PlayerControls = {
  seek: (seconds: number, options?: { play?: boolean }) => void;
  element: HTMLVideoElement | null;
};

type PreviewPlayer = {
  on: (type: string, listener: () => void) => void;
  currentTime: (seconds?: number) => number | undefined;
  play: () => Promise<void> | undefined;
  pause: () => void;
  src: (source: { src: string; type: string }) => void;
  dispose: () => void;
  isDisposed: () => boolean;
};

function sourceKey(url: string, mime: string): string {
  return `${url}\n${mime}`;
}

const PLAYBACK_RATES = [2, 1.5, 1.25, 1, 0.75];
const SEEK_STEP = 0.01;
const HOLD_SPEEDS = [10, 20, 30, 50];
const HOLD_SPEED_KEY = "evc-seek-hold-ms";
const VOLUME_STEP = 0.1;
const HOLD_MS = 280;

type Snap = {
  paused: boolean;
  current: number;
  duration: number;
  volume: number;
  muted: boolean;
  rate: number;
  buffered: number;
  fullscreen: boolean;
};

const EMPTY_SNAP: Snap = {
  paused: true,
  current: 0,
  duration: 0,
  volume: 1,
  muted: false,
  rate: 1,
  buffered: 0,
  fullscreen: false,
};

export function VideoPane({
  mediaUrl,
  mimeType,
  emptyText,
  loading = false,
  pip = false,
  onTogglePip,
  overlay = null,
  onReady,
  onTime,
}: {
  mediaUrl: string | null;
  mimeType: string;
  emptyText: string;
  loading?: boolean;
  pip?: boolean;
  onTogglePip?: () => void;
  overlay?: ReactNode;
  onReady: (player: PlayerControls) => void;
  onTime?: (seconds: number, playing: boolean) => void;
}) {
  const hostRef = useRef<HTMLDivElement>(null);
  const shellRef = useRef<HTMLDivElement>(null);
  const videoRef = useRef<HTMLVideoElement | null>(null);
  const onReadyRef = useRef(onReady);
  const onTimeRef = useRef(onTime);
  const onKeyRef = useRef<(event: KeyboardEvent) => void>(() => undefined);
  const lastVolume = useRef(1);
  const restoreRate = useRef(1);
  const hideTimer = useRef<number | null>(null);
  const toastTimer = useRef<number | null>(null);
  const holdTimer = useRef<number | null>(null);
  const awakeRef = useRef(true);
  const menuOpenRef = useRef(false);
  const volOpenRef = useRef(false);
  const boostRef = useRef(false);
  const scrubRef = useRef(false);
  const suppressClick = useRef(false);
  const stepTarget = useRef<number | null>(null);
  const stepHold = useRef<number | null>(null);
  const stepDir = useRef<number | null>(null);
  const holdMsRef = useRef(readHoldMs());
  const mediaUrlRef = useRef(mediaUrl);
  const mimeRef = useRef(mimeType);
  const playerRef = useRef<PreviewPlayer | null>(null);
  const appliedKey = useRef<string | null>(null);
  const publishRef = useRef<() => void>(() => undefined);
  mediaUrlRef.current = mediaUrl;
  mimeRef.current = mimeType;
  const playerOpen = mediaUrl ? "on" : "off";
  const [snap, setSnap] = useState<Snap>(EMPTY_SNAP);
  const [awake, setAwake] = useState(true);
  const [toast, setToast] = useState<string | null>(null);
  const [rateOpen, setRateOpen] = useState(false);
  const [holdOpen, setHoldOpen] = useState(false);
  const [holdMs, setHoldMsState] = useState(holdMsRef.current);
  const [volOpen, setVolOpen] = useState(false);
  const [boost, setBoost] = useState(false);
  const [boostFrom, setBoostFrom] = useState(1);
  const [scrubbing, setScrubbing] = useState(false);
  const [stepping, setStepping] = useState(false);
  const [tip, setTip] = useState<{ ratio: number; label: string } | null>(null);
  const rateRef = useRef<HTMLDivElement>(null);
  const holdRef = useRef<HTMLDivElement>(null);
  onReadyRef.current = onReady;
  onTimeRef.current = onTime;
  menuOpenRef.current = rateOpen || holdOpen;
  holdMsRef.current = holdMs;
  volOpenRef.current = volOpen;
  boostRef.current = boost;

  function flash(text: string) {
    setToast(text);
    if (toastTimer.current != null) window.clearTimeout(toastTimer.current);
    toastTimer.current = window.setTimeout(() => {
      toastTimer.current = null;
      setToast(null);
    }, 700);
  }

  function armHide() {
    if (hideTimer.current != null) window.clearTimeout(hideTimer.current);
    hideTimer.current = window.setTimeout(() => {
      hideTimer.current = null;
      const el = videoRef.current;
      if (!el || el.paused || menuOpenRef.current || volOpenRef.current || boostRef.current || scrubRef.current) return;
      awakeRef.current = false;
      setAwake(false);
    }, 2200);
  }

  function wake() {
    if (!awakeRef.current) {
      awakeRef.current = true;
      setAwake(true);
    }
    armHide();
  }

  function togglePlay() {
    const el = videoRef.current;
    if (!el) return;
    stepTarget.current = null;
    if (stepHold.current != null) {
      window.clearInterval(stepHold.current);
      stepHold.current = null;
    }
    stepDir.current = null;
    setStepping(false);
    if (el.paused) {
      if (el.ended || (Number.isFinite(el.duration) && el.currentTime >= el.duration - 0.05)) el.currentTime = 0;
      void el.play()?.catch(() => undefined);
    } else {
      el.pause();
    }
    wake();
  }

  function seekBy(delta: number) {
    const el = videoRef.current;
    if (!el) return;
    if (!el.paused) el.pause();
    const duration = Number.isFinite(el.duration) ? el.duration : Number.POSITIVE_INFINITY;
    const base = stepTarget.current ?? (el.currentTime || 0);
    const hundredths = Math.round(base * 100) + Math.round(delta * 100);
    const next = Math.min(Math.max(0, hundredths / 100), duration);
    stepTarget.current = next;
    if (Math.abs((el.currentTime || 0) - next) > 0.0001) el.currentTime = next;
    setStepping(true);
    wake();
  }

  function stopStepHold() {
    if (stepHold.current == null) return;
    window.clearInterval(stepHold.current);
    stepHold.current = null;
  }

  function startStepHold(delta: number) {
    stopStepHold();
    stepDir.current = delta;
    seekBy(delta);
    stepHold.current = window.setInterval(() => seekBy(delta), holdMsRef.current);
  }

  function chooseHoldMs(ms: number) {
    holdMsRef.current = ms;
    setHoldMsState(ms);
    try {
      sessionStorage.setItem(HOLD_SPEED_KEY, String(ms));
    } catch {
      // 隐私模式写不进时，这次播放仍然用选中的速度。
    }
    setHoldOpen(false);
    if (stepDir.current != null && stepHold.current != null) startStepHold(stepDir.current);
    wake();
  }

  function seekRatio(ratio: number) {
    const el = videoRef.current;
    if (!el || !Number.isFinite(el.duration) || el.duration <= 0) return;
    el.currentTime = Math.min(1, Math.max(0, ratio)) * el.duration;
  }

  function applyVolume(next: number, announce: boolean) {
    const el = videoRef.current;
    if (!el) return;
    const value = Math.min(1, Math.max(0, next));
    if (value <= 0.001) {
      if (!el.muted && el.volume > 0.001) lastVolume.current = el.volume;
      el.muted = true;
      if (announce) flash("已静音");
    } else {
      el.muted = false;
      el.volume = value;
      lastVolume.current = value;
      if (announce) flash(`音量 ${Math.round(value * 100)}%`);
    }
    wake();
  }

  function bumpVolume(delta: number) {
    const el = videoRef.current;
    if (!el) return;
    const base = el.muted ? 0 : el.volume;
    applyVolume(base + delta, true);
  }

  function toggleMute() {
    const el = videoRef.current;
    if (!el) return;
    if (el.muted || el.volume <= 0.001) {
      applyVolume(lastVolume.current > 0.001 ? lastVolume.current : 0.8, true);
      return;
    }
    lastVolume.current = el.volume;
    el.muted = true;
    flash("已静音");
    wake();
  }

  function setRate(rate: number) {
    const el = videoRef.current;
    if (!el || boostRef.current) return;
    el.playbackRate = rate;
    setRateOpen(false);
    flash(`${rateText(rate)}x`);
    wake();
  }

  function toggleFullscreen() {
    const shell = shellRef.current;
    if (!shell) return;
    const doc = document as Document & { webkitFullscreenElement?: Element; webkitExitFullscreen?: () => void };
    if (document.fullscreenElement || doc.webkitFullscreenElement) {
      if (document.exitFullscreen) void document.exitFullscreen().catch(() => undefined);
      else doc.webkitExitFullscreen?.();
    } else {
      const anyShell = shell as HTMLElement & { webkitRequestFullscreen?: () => void };
      if (shell.requestFullscreen) void shell.requestFullscreen().catch(() => undefined);
      else anyShell.webkitRequestFullscreen?.();
    }
    wake();
  }

  function endHold() {
    if (holdTimer.current != null) {
      window.clearTimeout(holdTimer.current);
      holdTimer.current = null;
    }
    if (!boostRef.current) return;
    boostRef.current = false;
    setBoost(false);
    const el = videoRef.current;
    if (el) el.playbackRate = restoreRate.current || 1;
    armHide();
  }

  onKeyRef.current = (event: KeyboardEvent) => {
    const ctx = keyContext(event);
    if (ctx === "ignore") return;
    if (ctx === "cuts" && event.key.startsWith("Arrow")) return;
    if (event.key === "Escape") {
      const menuWasOpen = menuOpenRef.current || volOpenRef.current;
      setRateOpen(false);
      setHoldOpen(false);
      setVolOpen(false);
      if (!menuWasOpen && shellIsFullscreen(shellRef.current)) {
        const doc = document as Document & { webkitExitFullscreen?: () => void };
        if (document.exitFullscreen) void document.exitFullscreen().catch(() => undefined);
        else doc.webkitExitFullscreen?.();
      }
      return;
    }
    if (event.key === " " || event.code === "Space") {
      if (ctx === "button" || event.defaultPrevented) return;
      event.preventDefault();
      if (event.repeat) return;
      togglePlay();
      return;
    }
    if (event.key === "ArrowLeft" || event.key === "ArrowRight") {
      event.preventDefault();
      if (event.repeat) return;
      startStepHold(event.key === "ArrowLeft" ? -SEEK_STEP : SEEK_STEP);
      return;
    }
    if (event.key === "ArrowUp" || event.key === "ArrowDown") {
      event.preventDefault();
      bumpVolume(event.key === "ArrowUp" ? VOLUME_STEP : -VOLUME_STEP);
      return;
    }
    if (event.shiftKey && (event.code === "Equal" || event.code === "NumpadAdd")) {
      event.preventDefault();
      bumpVolume(VOLUME_STEP);
      return;
    }
    if (event.shiftKey && (event.code === "Minus" || event.code === "NumpadSubtract")) {
      event.preventDefault();
      bumpVolume(-VOLUME_STEP);
      return;
    }
    if (event.repeat || event.shiftKey) return;
    if (event.key === "h" || event.key === "H" || event.key === "f" || event.key === "F") {
      event.preventDefault();
      toggleFullscreen();
      return;
    }
    if (event.key === "m" || event.key === "M") {
      event.preventDefault();
      toggleMute();
    }
  };

  useEffect(() => {
    const host = hostRef.current;
    const shell = shellRef.current;
    const openingUrl = mediaUrlRef.current;
    const openingMime = mimeRef.current || "video/mp4";
    if (!host || !shell || !openingUrl) return undefined;
    setSnap(EMPTY_SNAP);
    setToast(null);
    setRateOpen(false);
    setBoost(false);
    setAwake(true);
    awakeRef.current = true;
    const element = document.createElement("video");
    element.className = "video-js vjs-big-play-centered";
    element.setAttribute("playsinline", "true");
    element.setAttribute("webkit-playsinline", "true");
    // 点在画面上时，WKWebView 会把视频地址当成一次页面跳转，工具页就白了。
    element.addEventListener("click", (event) => event.preventDefault());
    host.replaceChildren(element);
    videoRef.current = element;
    const player = videojs(element, {
      controls: false,
      bigPlayButton: false,
      controlBar: false,
      preload: "auto",
      language: "zh-CN",
      playsinline: true,
      userActions: { click: false, doubleClick: false, hotkeys: false },
      sources: [{ src: openingUrl, type: openingMime }],
    }) as PreviewPlayer;
    let dead = false;
    const sync = () => {
      if (dead) return;
      setSnap(readSnap(element, shell));
    };
    player.on("loadeddata", () => {
      if ((player.currentTime() || 0) < 0.01) player.currentTime(0.01);
    });
    const notify = () => onTimeRef.current?.(player.currentTime() || 0, !element.paused);
    const onPlay = () => {
      sync();
      if (!awakeRef.current) {
        awakeRef.current = true;
        setAwake(true);
      }
      armHide();
    };
    const onPause = () => {
      sync();
      awakeRef.current = true;
      setAwake(true);
    };
    player.on("timeupdate", () => {
      sync();
      notify();
    });
    player.on("seeked", () => {
      sync();
      notify();
    });
    element.addEventListener("play", onPlay);
    element.addEventListener("pause", onPause);
    element.addEventListener("volumechange", sync);
    element.addEventListener("ratechange", sync);
    element.addEventListener("durationchange", sync);
    element.addEventListener("loadedmetadata", sync);
    element.addEventListener("progress", sync);
    document.addEventListener("fullscreenchange", sync);
    document.addEventListener("webkitfullscreenchange", sync);
    let releaseHold: (() => void) | null = null;
    const controls: PlayerControls = {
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
    };
    const publish = () => onReadyRef.current(controls);
    publishRef.current = publish;
    playerRef.current = player;
    appliedKey.current = sourceKey(openingUrl, openingMime);
    publish();
    const onKey = (event: KeyboardEvent) => onKeyRef.current(event);
    const onKeyUp = (event: KeyboardEvent) => {
      if (event.key !== "ArrowLeft" && event.key !== "ArrowRight") return;
      if (stepHold.current != null) {
        window.clearInterval(stepHold.current);
        stepHold.current = null;
      }
      stepDir.current = null;
      stepTarget.current = null;
    };
    window.addEventListener("keydown", onKey);
    window.addEventListener("keyup", onKeyUp);
    return () => {
      dead = true;
      if (hideTimer.current != null) window.clearTimeout(hideTimer.current);
      if (holdTimer.current != null) window.clearTimeout(holdTimer.current);
      if (stepHold.current != null) window.clearInterval(stepHold.current);
      window.removeEventListener("keydown", onKey);
      window.removeEventListener("keyup", onKeyUp);
      document.removeEventListener("fullscreenchange", sync);
      document.removeEventListener("webkitfullscreenchange", sync);
      publishRef.current = () => undefined;
      appliedKey.current = null;
      playerRef.current = null;
      onReadyRef.current({ element: null, seek: () => undefined });
      videoRef.current = null;
      try {
        element.pause();
      } catch {
        // 元素已经拆掉时不用再停。
      }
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
    boostRef.current = false;
    setBoost(false);
    setSnap(EMPTY_SNAP);
    player.src({ src: mediaUrl, type: mimeType || "video/mp4" });
    publishRef.current();
  }, [mediaUrl, mimeType]);

  useEffect(() => {
    return () => {
      if (hideTimer.current != null) window.clearTimeout(hideTimer.current);
      if (toastTimer.current != null) window.clearTimeout(toastTimer.current);
      if (holdTimer.current != null) window.clearTimeout(holdTimer.current);
    };
  }, []);

  useEffect(() => {
    if (!rateOpen && !holdOpen) return undefined;
    const onDown = (event: PointerEvent) => {
      const target = event.target;
      if (!(target instanceof Node)) return;
      if (rateRef.current?.contains(target) || holdRef.current?.contains(target)) return;
      setRateOpen(false);
      setHoldOpen(false);
    };
    window.addEventListener("pointerdown", onDown);
    return () => window.removeEventListener("pointerdown", onDown);
  }, [rateOpen, holdOpen]);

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

  const ready = snap.duration > 0;
  const shownRate = boost ? boostFrom : snap.rate;
  const volumeIcon = snap.muted || snap.volume <= 0.001 ? "muted" : snap.volume < 0.45 ? "low" : "volume";
  const audible = snap.muted ? 0 : Math.round(snap.volume * 100);

  function showTip(bar: HTMLDivElement, clientX: number) {
    const ratio = ratioFromClient(bar, clientX);
    const duration = videoRef.current && Number.isFinite(videoRef.current.duration) ? videoRef.current.duration : 0;
    setTip({ ratio, label: formatClock(ratio * duration) });
    return ratio;
  }

  return (
    <div className="video-wrap">
    <div
      className={`video-shell${snap.fullscreen ? " is-fullscreen" : ""}`}
      ref={shellRef}
      onMouseMove={wake}
      onMouseLeave={() => {
        if (menuOpenRef.current || volOpenRef.current || boostRef.current || scrubRef.current) return;
        const el = videoRef.current;
        if (!el || el.paused) return;
        if (hideTimer.current != null) window.clearTimeout(hideTimer.current);
        hideTimer.current = window.setTimeout(() => {
          hideTimer.current = null;
          const video = videoRef.current;
          if (!video || video.paused || menuOpenRef.current || volOpenRef.current || boostRef.current) return;
          awakeRef.current = false;
          setAwake(false);
        }, 500);
      }}
    >
      <div className="video-tech" ref={hostRef} />
      <div className={`vp-stage${awake || snap.paused ? " is-awake" : ""}${snap.paused ? " is-paused" : ""}`}>
        <button
          type="button"
          className="vp-hit"
          tabIndex={-1}
          aria-label={snap.paused ? "播放" : "暂停"}
          onPointerDown={(event) => {
            if (event.button !== 0) return;
            const el = videoRef.current;
            if (!el || el.paused) return;
            event.currentTarget.setPointerCapture(event.pointerId);
            restoreRate.current = el.playbackRate || 1;
            if (holdTimer.current != null) window.clearTimeout(holdTimer.current);
            holdTimer.current = window.setTimeout(() => {
              holdTimer.current = null;
              const video = videoRef.current;
              if (!video || video.paused) return;
              suppressClick.current = true;
              boostRef.current = true;
              setBoostFrom(restoreRate.current || 1);
              setBoost(true);
              video.playbackRate = 2;
              awakeRef.current = true;
              setAwake(true);
            }, HOLD_MS);
          }}
          onPointerUp={endHold}
          onPointerCancel={endHold}
          onClick={(event) => {
            if (suppressClick.current) {
              suppressClick.current = false;
              event.preventDefault();
              return;
            }
            togglePlay();
          }}
        />
        {snap.paused && ready && !stepping ? (
          <span className="vp-center" aria-hidden="true">
            <Glyph name="play" size={28} />
          </span>
        ) : null}
        {toast ? (
          <span className="vp-toast" role="status">
            {toast}
          </span>
        ) : null}
        {boost ? (
          <span className="vp-boost">
            <Glyph name="forward" size={16} />
            2.0x 快进中
          </span>
        ) : null}
        {snap.paused && ready && !stepping ? (
          <span className="vp-hint">空格 播放暂停 · 左右 0.01 秒 · 上下 音量 · H 全屏 · 长按 2 倍</span>
        ) : null}
        <div
          className={`vp-progress${scrubbing ? " is-scrubbing" : ""}`}
          role="slider"
          aria-label="播放进度"
          aria-valuemin={0}
          aria-valuemax={Math.max(0, Math.round(snap.duration))}
          aria-valuenow={Math.round(snap.current)}
          aria-valuetext={formatClock(snap.current)}
          onPointerDown={(event) => {
            event.stopPropagation();
            event.preventDefault();
            scrubRef.current = true;
            setScrubbing(true);
            event.currentTarget.setPointerCapture(event.pointerId);
            seekRatio(showTip(event.currentTarget, event.clientX));
            wake();
          }}
          onPointerMove={(event) => {
            if (!event.currentTarget.hasPointerCapture(event.pointerId)) {
              showTip(event.currentTarget, event.clientX);
              return;
            }
            seekRatio(showTip(event.currentTarget, event.clientX));
          }}
          onPointerUp={(event) => {
            if (event.currentTarget.hasPointerCapture(event.pointerId)) event.currentTarget.releasePointerCapture(event.pointerId);
            scrubRef.current = false;
            setScrubbing(false);
            setTip(null);
            armHide();
          }}
          onPointerLeave={() => {
            if (!scrubRef.current) setTip(null);
          }}
        >
          <span className="vp-track">
            <span className="vp-buffered" style={{ width: `${snap.buffered * 100}%` }} />
            <span className="vp-played" style={{ width: `${snap.duration > 0 ? (snap.current / snap.duration) * 100 : 0}%` }} />
          </span>
          {tip ? (
            <span className="vp-tip" style={{ left: `${Math.min(92, Math.max(8, tip.ratio * 100))}%` }}>
              {tip.label}
            </span>
          ) : null}
        </div>
        <div className="vp-bar">
          <button type="button" className="vp-btn" aria-label={snap.paused ? "播放" : "暂停"} onClick={togglePlay}>
            <Glyph name={snap.paused ? "play" : "pause"} />
          </button>
          <span className="vp-time">
            {formatClock(snap.current)}
            <span className="vp-dur"> / {formatClock(snap.duration)}</span>
          </span>
          <span className="vp-spacer" />
          <div className="vp-rate" ref={rateRef}>
            <button
              type="button"
              className={`vp-rate-btn${Math.abs(shownRate - 1) > 0.01 ? " is-on" : ""}`}
              aria-haspopup="menu"
              aria-expanded={rateOpen}
              onClick={() => {
                setHoldOpen(false);
                setRateOpen((open) => !open);
                wake();
              }}
            >
              {rateButtonLabel(shownRate)}
            </button>
            {rateOpen ? (
              <div className="vp-menu" role="menu" aria-label="播放倍速">
                {PLAYBACK_RATES.map((rate) => (
                  <button
                    key={rate}
                    type="button"
                    role="menuitemradio"
                    aria-checked={Math.abs(shownRate - rate) < 0.01}
                    onClick={() => setRate(rate)}
                  >
                    {rateText(rate)}x
                  </button>
                ))}
              </div>
            ) : null}
          </div>
          <div className="vp-rate" ref={holdRef}>
            <button
              type="button"
              className={`vp-rate-btn${holdMs !== 10 ? " is-on" : ""}`}
              aria-haspopup="menu"
              aria-expanded={holdOpen}
              aria-label="逐帧速度"
              onClick={() => {
                setRateOpen(false);
                setHoldOpen((open) => !open);
                wake();
              }}
            >
              {holdMs}ms
            </button>
            {holdOpen ? (
              <div className="vp-menu" role="menu" aria-label="按住左右键时每一格的间隔">
                {HOLD_SPEEDS.map((ms) => (
                  <button
                    key={ms}
                    type="button"
                    role="menuitemradio"
                    aria-checked={holdMs === ms}
                    onClick={() => chooseHoldMs(ms)}
                  >
                    {ms} 毫秒
                  </button>
                ))}
              </div>
            ) : null}
          </div>
          <div
            className="vp-vol"
            onMouseEnter={() => {
              volOpenRef.current = true;
              setVolOpen(true);
              wake();
            }}
            onMouseLeave={() => {
              volOpenRef.current = false;
              setVolOpen(false);
              armHide();
            }}
          >
            <button type="button" className="vp-btn" aria-label={snap.muted ? "取消静音" : "静音"} onClick={toggleMute}>
              <Glyph name={volumeIcon} />
            </button>
            {volOpen ? (
              <div className="vp-vol-pop">
                <span>{audible}</span>
                <div
                  className="vp-vslider"
                  role="slider"
                  aria-label="音量"
                  aria-valuemin={0}
                  aria-valuemax={100}
                  aria-valuenow={audible}
                  onPointerDown={(event) => {
                    event.stopPropagation();
                    event.currentTarget.setPointerCapture(event.pointerId);
                    applyVolume(volumeFromClient(event.currentTarget, event.clientY), false);
                  }}
                  onPointerMove={(event) => {
                    if (!event.currentTarget.hasPointerCapture(event.pointerId)) return;
                    applyVolume(volumeFromClient(event.currentTarget, event.clientY), false);
                  }}
                >
                  <span className="vp-vtrack">
                    <span className="vp-vfill" style={{ height: `${audible}%` }} />
                  </span>
                </div>
              </div>
            ) : null}
          </div>
          <button
            type="button"
            className="vp-btn"
            aria-label={pip ? "收起画中画" : "画中画"}
            onClick={(event) => {
              event.stopPropagation();
              onTogglePip?.();
            }}
          >
            <Glyph name={pip ? "pip-exit" : "pip"} />
          </button>
        </div>
      </div>
    </div>
    {overlay}
    </div>
  );
}

function keyContext(event: KeyboardEvent): "ignore" | "cuts" | "button" | "player" {
  if (event.isComposing || event.metaKey || event.ctrlKey || event.altKey) return "ignore";
  const target = event.target;
  if (!(target instanceof HTMLElement)) return "ignore";
  if (target.closest("input, textarea, select, [contenteditable='true'], .ant-select, .ant-picker, .ant-slider, .ant-input-number, .ant-dropdown, .ant-select-dropdown, .ant-picker-dropdown")) {
    return "ignore";
  }
  if (target.closest(".cut-editor")) return "cuts";
  if (target.closest(".vp-stage")) return "player";
  if (target.closest("button, a, [role='button'], [role='tab'], [role='switch'], [role='menuitem']")) return "button";
  return "player";
}

function shellIsFullscreen(shell: HTMLElement | null): boolean {
  if (!shell) return false;
  const doc = document as Document & { webkitFullscreenElement?: Element };
  return document.fullscreenElement === shell || doc.webkitFullscreenElement === shell;
}

function readSnap(el: HTMLVideoElement, shell: HTMLElement | null): Snap {
  return {
    paused: el.paused,
    current: el.currentTime || 0,
    duration: Number.isFinite(el.duration) ? el.duration : 0,
    volume: el.volume,
    muted: el.muted || el.volume <= 0.001,
    rate: el.playbackRate || 1,
    buffered: bufferedRatio(el),
    fullscreen: shellIsFullscreen(shell),
  };
}

function bufferedRatio(el: HTMLVideoElement): number {
  const duration = el.duration;
  if (!Number.isFinite(duration) || duration <= 0 || el.buffered.length === 0) return 0;
  try {
    return Math.min(1, el.buffered.end(el.buffered.length - 1) / duration);
  } catch {
    return 0;
  }
}

function ratioFromClient(bar: HTMLDivElement, clientX: number): number {
  const rect = bar.getBoundingClientRect();
  if (rect.width <= 0) return 0;
  return Math.min(1, Math.max(0, (clientX - rect.left) / rect.width));
}

function volumeFromClient(bar: HTMLDivElement, clientY: number): number {
  const rect = bar.getBoundingClientRect();
  if (rect.height <= 0) return 0;
  return Math.min(1, Math.max(0, 1 - (clientY - rect.top) / rect.height));
}

function formatClock(seconds: number): string {
  if (!Number.isFinite(seconds) || seconds < 0) return "0:00";
  const whole = Math.floor(seconds + 1e-3);
  const hours = Math.floor(whole / 3600);
  const minutes = Math.floor((whole % 3600) / 60);
  const secs = whole % 60;
  const ss = String(secs).padStart(2, "0");
  if (hours > 0) return `${hours}:${String(minutes).padStart(2, "0")}:${ss}`;
  return `${minutes}:${ss}`;
}

function rateText(rate: number): string {
  const fixed = rate.toFixed(2);
  return fixed.endsWith("0") ? rate.toFixed(1) : fixed;
}

function readHoldMs(): number {
  try {
    const raw = Number(sessionStorage.getItem(HOLD_SPEED_KEY));
    if (HOLD_SPEEDS.includes(raw)) return raw;
  } catch {
    // 读不到时用默认的 10 毫秒。
  }
  return 10;
}

function rateButtonLabel(rate: number): string {
  if (Math.abs(rate - 1) < 0.01) return "倍速";
  return `${rateText(rate)}x`;
}

function Glyph({ name, size = 18 }: { name: "play" | "pause" | "volume" | "low" | "muted" | "full" | "exit" | "forward" | "pip" | "pip-exit"; size?: number }) {
  if (name === "play") {
    return (
      <svg width={size} height={size} viewBox="0 0 24 24" aria-hidden="true">
        <path d="M8 5.2v13.6L19 12 8 5.2z" fill="currentColor" />
      </svg>
    );
  }
  if (name === "pause") {
    return (
      <svg width={size} height={size} viewBox="0 0 24 24" aria-hidden="true">
        <path d="M6 5h4.2v14H6zM13.8 5H18v14h-4.2z" fill="currentColor" />
      </svg>
    );
  }
  if (name === "forward") {
    return (
      <svg width={size} height={size} viewBox="0 0 24 24" aria-hidden="true">
        <path d="M4 6.5v11l7-5.5-7-5.5zm9 0v11l7-5.5-7-5.5z" fill="currentColor" />
      </svg>
    );
  }
  if (name === "pip" || name === "pip-exit") {
    return (
      <svg width={size} height={size} viewBox="0 0 24 24" aria-hidden="true">
        <rect x="3.5" y="5" width="17" height="14" rx="2" fill="none" stroke="currentColor" strokeWidth="1.8" />
        <rect x="12" y="12" width="7" height="5.2" rx="1" fill="currentColor" />
        {name === "pip-exit" ? (
          <path d="M8.2 10.2L5 7m0 0h3.2M5 7v3.2" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round" />
        ) : null}
      </svg>
    );
  }
  if (name === "full" || name === "exit") {
    const inset = name === "full";
    return (
      <svg width={size} height={size} viewBox="0 0 24 24" aria-hidden="true">
        {inset ? (
          <path d="M5 9V5h4M15 5h4v4M19 15v4h-4M9 19H5v-4" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round" />
        ) : (
          <path d="M9 5v4H5M15 5v4h4M19 15h-4v4M5 15h4v4" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round" />
        )}
      </svg>
    );
  }
  return (
    <svg width={size} height={size} viewBox="0 0 24 24" aria-hidden="true">
      <path d="M4 9.5h3.2L11 6.2v11.6l-3.8-3.3H4v-5z" fill="currentColor" />
      {name === "muted" ? (
        <path d="M15 9.5l5 5M20 9.5l-5 5" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" />
      ) : (
        <path
          d={name === "low" ? "M15 10.2a2.6 2.6 0 0 1 0 3.6" : "M15 8.2a5 5 0 0 1 0 7.6M17.6 6a8 8 0 0 1 0 12"}
          fill="none"
          stroke="currentColor"
          strokeWidth="1.8"
          strokeLinecap="round"
        />
      )}
    </svg>
  );
}
