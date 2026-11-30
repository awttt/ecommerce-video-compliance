import { useEffect, useRef, useState, type PointerEvent as ReactPointerEvent } from "react";

import { stickerUrl } from "./api";
import {
  applyToWholeMask,
  contentRect,
  dragPiece,
  pieceToRect,
  piecesAt,
  type Rect,
} from "./maskGeometry";
import type { Mask } from "./types";

const HANDLES = ["nw", "ne", "sw", "se"] as const;

export function MaskOverlay(props: {
  element: HTMLVideoElement | null;
  masks: Mask[];
  currentTime: number;
  selectedId: string | null;
  editable: boolean;
  onSelect: (id: string | null) => void;
  onChange: (mask: Mask) => void;
  applyWhole: boolean;
}): JSX.Element | null {
  const { element, masks, currentTime, selectedId, editable, onSelect, onChange, applyWhole } = props;
  const [content, setContent] = useState<Rect | null>(null);
  const [stage, setStage] = useState({ left: 0, top: 0, width: 0, height: 0 });
  const [draft, setDraft] = useState<Mask | null>(null);
  const dragRef = useRef<{
    mask: Mask;
    index: number;
    handle: string;
    origin: Mask["pieces"][number];
    startX: number;
    startY: number;
    moved: boolean;
  } | null>(null);

  useEffect(() => {
    if (!element) {
      setContent(null);
      return undefined;
    }
    const measure = () => {
      const wrap = element.closest(".video-wrap");
      const wrapRect = wrap?.getBoundingClientRect();
      const box = element.getBoundingClientRect();
      setStage({
        left: wrapRect ? box.left - wrapRect.left : 0,
        top: wrapRect ? box.top - wrapRect.top : 0,
        width: element.clientWidth,
        height: element.clientHeight,
      });
      setContent(contentRect(element.clientWidth, element.clientHeight, element.videoWidth, element.videoHeight));
    };
    measure();
    const observer = new ResizeObserver(measure);
    observer.observe(element);
    element.addEventListener("loadedmetadata", measure);
    return () => {
      observer.disconnect();
      element.removeEventListener("loadedmetadata", measure);
    };
  }, [element]);

  if (!content || stage.width <= 0 || stage.height <= 0) return null;
  const frame = content;
  const shown = piecesAt(
    draft ? masks.map((item) => (item.id === draft.id ? draft : item)) : masks,
    currentTime,
  );

  function movedMask(clientX: number, clientY: number): Mask | null {
    const drag = dragRef.current;
    if (!drag) return null;
    const dx = (clientX - drag.startX) / frame.width;
    const dy = (clientY - drag.startY) / frame.height;
    const edited = dragPiece(drag.origin, drag.handle, dx, dy);
    return applyWhole ? applyToWholeMask(drag.mask, drag.index, edited) : {
      ...drag.mask,
      pieces: drag.mask.pieces.map((item, index) => (index === drag.index ? edited : item)),
    };
  }

  function onPointerDown(event: ReactPointerEvent<HTMLElement>, mask: Mask, index: number, handle: string) {
    event.stopPropagation();
    event.preventDefault();
    onSelect(mask.id);
    if (!editable) return;
    event.currentTarget.setPointerCapture(event.pointerId);
    dragRef.current = {
      mask,
      index,
      handle,
      origin: mask.pieces[index],
      startX: event.clientX,
      startY: event.clientY,
      moved: false,
    };
  }

  function onPointerMove(event: ReactPointerEvent<HTMLElement>) {
    if (!dragRef.current) return;
    dragRef.current.moved = true;
    const next = movedMask(event.clientX, event.clientY);
    if (next) setDraft(next);
  }

  function onPointerUp(event: ReactPointerEvent<HTMLElement>) {
    const drag = dragRef.current;
    if (!drag) return;
    const next = drag.moved ? movedMask(event.clientX, event.clientY) : null;
    dragRef.current = null;
    setDraft(null);
    if (next) onChange(next);
  }

  return (
    <div className="mask-overlay">
      <div className="mask-stage" style={{ left: stage.left, top: stage.top, width: stage.width, height: stage.height }}>
        {shown.map(([mask, index]) => {
          const rect = pieceToRect(mask.pieces[index], frame);
          const selected = mask.id === selectedId;
          const sticker = mask.sticker || "";
          const fill = sticker.startsWith("builtin:")
            ? sticker === "builtin:black"
              ? "#101010"
              : sticker === "builtin:white"
                ? "#ebebeb"
                : "#808080"
            : undefined;
          return (
            <div
              key={`${mask.id}-${index}`}
              className={`mask-box is-${mask.style}${mask.method === "model_only" ? " is-model-only" : ""}${selected ? " is-selected" : ""}`}
              style={{
                left: rect.left,
                top: rect.top,
                width: rect.width,
                height: rect.height,
                background: fill,
                backgroundImage: mask.style === "sticker" && sticker && !sticker.startsWith("builtin:") ? `url(${stickerUrl(sticker)})` : undefined,
              }}
              onPointerDown={(event) => onPointerDown(event, mask, index, "move")}
              onPointerMove={onPointerMove}
              onPointerUp={onPointerUp}
            >
              {selected
                ? HANDLES.map((handle) => (
                    <i
                      key={handle}
                      className={`mask-handle mask-handle-${handle}`}
                      onPointerDown={(event) => onPointerDown(event, mask, index, handle)}
                      onPointerMove={onPointerMove}
                      onPointerUp={onPointerUp}
                    />
                  ))
                : null}
            </div>
          );
        })}
      </div>
    </div>
  );
}
