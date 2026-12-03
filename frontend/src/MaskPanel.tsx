import { DeleteOutlined } from "@ant-design/icons";
import { Alert, App as AntApp, Button, InputNumber, Modal, Select, Switch, Tag, Upload } from "antd";

import { stickerUrl } from "./api";
import type { Mask, MaskStyle, Unlocated } from "./types";

const STYLES: { value: MaskStyle; label: string }[] = [
  { value: "mosaic", label: "马赛克" },
  { value: "blur", label: "模糊" },
  { value: "sticker", label: "贴纸" },
];

const BUILTIN = [
  { value: "builtin:gray", label: "灰色块" },
  { value: "builtin:black", label: "黑色块" },
  { value: "builtin:white", label: "白色块" },
];

function formatSec(value: number): string {
  const sec = Math.max(0, value);
  const minutes = Math.floor(sec / 60);
  const rest = sec - minutes * 60;
  return `${minutes}:${rest.toFixed(2).padStart(5, "0")}`;
}

function clamp(value: number, min: number, max: number): number {
  return Math.min(max, Math.max(min, value));
}

export function MaskPanel(props: {
  masks: Mask[];
  unlocated: Unlocated[];
  stickers: string[];
  duration: number;
  selectedId: string | null;
  style: MaskStyle;
  sticker: string | null;
  applyWhole: boolean;
  onApplyWhole: (value: boolean) => void;
  onStyle: (style: MaskStyle, sticker: string | null) => void;
  onSelect: (id: string) => void;
  onChange: (masks: Mask[]) => void;
  onAddManual: () => void;
  onUpload: (file: File) => Promise<void>;
  onSeek: (sec: number) => void;
}): JSX.Element {
  const { message } = AntApp.useApp();
  const {
    masks,
    unlocated,
    stickers,
    duration,
    selectedId,
    style,
    sticker,
    applyWhole,
    onApplyWhole,
    onStyle,
    onSelect,
    onChange,
    onAddManual,
    onUpload,
    onSeek,
  } = props;
  const selected = masks.find((item) => item.id === selectedId) ?? null;
  const stickerValue = sticker || "builtin:gray";

  function paintAll(nextStyle: MaskStyle, nextSticker: string | null) {
    onStyle(nextStyle, nextSticker);
    onChange(
      masks.map((item) => ({
        ...item,
        style: nextStyle,
        sticker: nextStyle === "sticker" ? nextSticker : item.sticker,
      })),
    );
  }

  function replace(mask: Mask) {
    onChange(masks.map((item) => (item.id === mask.id ? mask : item)));
  }

  function setEdge(mask: Mask, edge: "start" | "end", value: number | null) {
    if (typeof value !== "number" || mask.pieces.length === 0) return;
    const pieces = mask.pieces.map((item) => ({ ...item }));
    const first = pieces[0];
    const last = pieces[pieces.length - 1];
    if (edge === "start") {
      let start = clamp(value, 0, duration);
      if (start >= last.end_sec) start = Math.max(0, last.end_sec - 0.033);
      if (start >= last.end_sec) return;
      first.start_sec = start;
    } else {
      let end = clamp(value, 0, duration);
      if (end <= first.start_sec) end = Math.min(duration, first.start_sec + 0.033);
      if (end <= first.start_sec) return;
      last.end_sec = end;
    }
    replace({ ...mask, pieces });
  }

  return (
    <div className="mask-panel">
      <div className="mask-panel-bar">
        <Select
          size="small"
          value={style}
          style={{ width: 96 }}
          options={STYLES}
          onChange={(value: MaskStyle) => onStyle(value, value === "sticker" ? stickerValue : sticker)}
        />
        <Button
          size="small"
          onClick={() => {
            Modal.confirm({
              title: "把所有遮挡都改成这个样式？",
              okText: "全部改",
              cancelText: "取消",
              onOk: () => paintAll(style, style === "sticker" ? stickerValue : sticker),
            });
          }}
        >
          应用到全部
        </Button>
        {style === "sticker" ? (
          <Select
            size="small"
            value={stickerValue}
            style={{ width: 148 }}
            onChange={(value: string) => paintAll("sticker", value)}
            options={[
              ...BUILTIN,
              ...stickers.map((id) => ({
                value: id,
                label: (
                  <span className="mask-sticker-option">
                    <img src={stickerUrl(id)} alt="" />
                    {id.slice(0, 6)}
                  </span>
                ),
              })),
            ]}
          />
        ) : null}
        {style === "sticker" ? (
          <Upload
            accept="image/png"
            showUploadList={false}
            beforeUpload={(file) => {
              if (file.size > 2 * 1024 * 1024) {
                message.error("贴纸不能超过 2MB");
                return Upload.LIST_IGNORE;
              }
              void onUpload(file).catch((error: Error) => message.error(error.message));
              return false;
            }}
          >
            <Button size="small">上传 PNG</Button>
          </Upload>
        ) : null}
        <Button size="small" onClick={onAddManual}>
          新建遮挡
        </Button>
        <span className="mask-apply">
          调整时作用于整条
          <Switch size="small" checked={applyWhole} onChange={onApplyWhole} />
        </span>
      </div>
      {unlocated.length > 0 ? (
        <Alert
          type="info"
          showIcon
          message={
            <span>
              有 {unlocated.length} 处画面命中没有位置：
              {unlocated.map((item, index) => (
                <button
                  key={`${item.text}-${item.start_sec}-${index}`}
                  type="button"
                  className="mask-link"
                  onClick={() => onSeek(item.start_sec)}
                >
                  {item.text}
                  {index < unlocated.length - 1 ? "、" : ""}
                </button>
              ))}
              。暂停到对应时间后点「新建遮挡」手动框选。
            </span>
          }
        />
      ) : null}
      <div className="mask-list">
        {masks.map((mask) => {
          const first = mask.pieces[0];
          const last = mask.pieces[mask.pieces.length - 1];
          return (
            <div
              key={mask.id}
              className={`mask-row${mask.id === selectedId ? " is-selected" : ""}`}
              onClick={() => onSelect(mask.id)}
            >
              <Switch
                size="small"
                checked={mask.enabled}
                onClick={(_, event) => event.stopPropagation()}
                onChange={(enabled) => replace({ ...mask, enabled })}
              />
              <span className="mask-row-text">{mask.text || "未命名遮挡"}</span>
              <span>{mask.category}</span>
              {first && last ? (
                <span>
                  {formatSec(first.start_sec)} – {formatSec(last.end_sec)}
                </span>
              ) : null}
              <span onClick={(event) => event.stopPropagation()}>
                <Select
                  size="small"
                  value={mask.style}
                  style={{ width: 88 }}
                  options={STYLES}
                  onChange={(value: MaskStyle) =>
                    replace({
                      ...mask,
                      style: value,
                      sticker: value === "sticker" ? mask.sticker || stickerValue : mask.sticker,
                    })
                  }
                />
              </span>
              {mask.method === "model_only" || mask.calibrated === false ? <Tag>位置未校准</Tag> : null}
              {mask.method === "ocr" ? <Tag color="blue">文字锚点</Tag> : null}
              {mask.manual ? <Tag>手动</Tag> : null}
              {mask.manual ? (
                <Button
                  type="text"
                  size="small"
                  icon={<DeleteOutlined />}
                  onClick={(event) => {
                    event.stopPropagation();
                    onChange(masks.filter((item) => item.id !== mask.id));
                  }}
                />
              ) : null}
            </div>
          );
        })}
      </div>
      {selected && selected.pieces.length > 0 ? (
        <div className="mask-panel-bar">
          <InputNumber
            size="small"
            addonBefore="起点"
            step={0.033}
            min={0}
            max={duration}
            value={selected.pieces[0].start_sec}
            onChange={(value) => setEdge(selected, "start", value)}
          />
          <InputNumber
            size="small"
            addonBefore="终点"
            step={0.033}
            min={0}
            max={duration}
            value={selected.pieces[selected.pieces.length - 1].end_sec}
            onChange={(value) => setEdge(selected, "end", value)}
          />
        </div>
      ) : null}
    </div>
  );
}
