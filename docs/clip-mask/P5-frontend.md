# P5：前端（遮挡预览、手动调框、样式、口播整句提示）

先读 `README.md`、`P4-mask-render.md` 的 §1、§2、§4。后端接口已经就绪。本步**只改前端**。

## 改动清单

- [ ] `frontend/src/types.ts`：`CutSpan` 加字段；新增 `MaskPiece`、`Mask`、`MasksPayload`、`Unlocated`；`Job` 加 `mask_count`
- [ ] `frontend/src/api.ts`：`getMasks`、`saveMasks`、`uploadSticker`、`listStickers`、`stickerUrl`
- [ ] 新增 `frontend/src/maskGeometry.ts`（纯函数，可测）
- [ ] 新增 `frontend/maskGeometry.test.ts`（写法照现有 `frontend/*.test.ts`，`node:test` + `node:assert/strict`）
- [ ] `frontend/src/VideoPane.tsx`：`PlayerControls` 加 `element`；组件加 `overlay` 插槽
- [ ] 新增 `frontend/src/MaskOverlay.tsx`
- [ ] 新增 `frontend/src/MaskPanel.tsx`
- [ ] `frontend/src/CutTimeline.tsx`：只改 `sentenceCaption`
- [ ] `frontend/src/App.tsx`：只改下面 §6 列出的几处
- [ ] `frontend/src/styles.css`：只追加新类名，不改已有规则

## 1. 类型

```ts
export interface CutSpan {
  start_sec: number;
  end_sec: number;
  method_start?: string;
  method_end?: string;
  unit_text?: string;
}

export interface MaskPiece { start_sec: number; end_sec: number; x: number; y: number; w: number; h: number; }
export type MaskStyle = "mosaic" | "blur" | "sticker";
export interface Mask {
  id: string; enabled: boolean; manual: boolean; style: MaskStyle; sticker: string | null;
  text: string; category: string; method: string; pieces: MaskPiece[];
}
export interface Unlocated { text: string; category: string; start_sec: number; end_sec: number; }
export interface MasksPayload { masks: Mask[]; unlocated: Unlocated[]; }
```

`Job` 加 `mask_count: number;`。

## 2. api.ts

```ts
export function getMasks(id: string): Promise<MasksPayload>          // GET  /api/jobs/{id}/masks
export function saveMasks(id: string, masks: Mask[]): Promise<MasksPayload>   // PUT /api/jobs/{id}/masks  body {masks}
export function uploadSticker(file: File): Promise<{ id: string }>   // POST /api/stickers  FormData 字段 file
export function listStickers(): Promise<{ id: string }[]>            // GET  /api/stickers
export function stickerUrl(id: string): string                       // `/api/stickers/${id}`
```

都用文件里现有的 `request<T>()`。上传不要手动设 `Content-Type`。

## 3. `maskGeometry.ts`（全部是纯函数，签名照抄）

```ts
export interface Rect { left: number; top: number; width: number; height: number; }

/** video 元素里实际画面的位置（object-fit: contain 的黑边去掉）。视频尺寸未知时返回 null。 */
export function contentRect(elementW: number, elementH: number, videoW: number, videoH: number): Rect | null;

/** 当前时刻要显示的分段：start_sec <= t < end_sec。返回 [mask, pieceIndex] 列表，只含 enabled 的。 */
export function piecesAt(masks: Mask[], t: number): Array<[Mask, number]>;

/** 分段框（0–1）换成覆盖层里的像素矩形。 */
export function pieceToRect(piece: MaskPiece, content: Rect): Rect;

/** 覆盖层像素矩形换回 0–1，并夹在 [0, 1] 内，宽高至少 0.005。 */
export function rectToPiece(rect: Rect, content: Rect, base: MaskPiece): MaskPiece;

/** 拖动或缩放。handle 为 "move" | "nw" | "ne" | "sw" | "se"。dx/dy 是 0–1 的增量。结果夹在画面内。 */
export function dragPiece(piece: MaskPiece, handle: string, dx: number, dy: number): MaskPiece;

/** 把一个分段的改动按同样的位移和缩放比例套到整条遮挡的所有分段上。 */
export function applyToWholeMask(mask: Mask, index: number, edited: MaskPiece): Mask;

/** 新建手动遮挡：一个分段，时间 [t - 1, t + 1] 夹到 [0, duration]，框在画面中央 20% × 10%。id 用 "u" + Date.now().toString(36)。 */
export function newManualMask(t: number, duration: number, style: MaskStyle, sticker: string | null): Mask;
```

`maskGeometry.test.ts` 至少覆盖：16:9 视频放进 4:3 容器的上下黑边；9:16 视频的左右黑边；`piecesAt` 的左闭右开边界；`rectToPiece(pieceToRect(p))` 往返误差 < 1e-6；`dragPiece` 拖出画面会被夹回；`applyToWholeMask` 平移所有分段；`newManualMask` 在片头片尾被夹住。

## 4. VideoPane

- `PlayerControls` 加 `element: HTMLVideoElement | null`。`onReady` 传入当前 `element`；卸载时传 `null`。
- 组件新增可选 prop `overlay?: React.ReactNode`。渲染改成：

```tsx
return (
  <div className="video-wrap">
    <div className="video-shell" ref={hostRef} />
    {overlay}
  </div>
);
```

`.video-wrap { position: relative; flex: 1 1 auto; min-height: 112px; display: flex; }`。确认 `sources[].type` 仍在（agent.md 要求）。

## 5. 新组件

### 5.1 `MaskOverlay.tsx`

```tsx
export function MaskOverlay(props: {
  element: HTMLVideoElement | null;   // 来自 PlayerControls.element
  masks: Mask[];
  currentTime: number;
  selectedId: string | null;
  editable: boolean;                  // 视频暂停时才为 true
  onSelect: (id: string | null) => void;
  onChange: (mask: Mask) => void;     // 拖完（pointerup）才调用一次，不要每个 pointermove 都调
  applyWhole: boolean;                // true 时用 applyToWholeMask
}): JSX.Element | null;
```

- 绝对定位铺满 `.video-wrap`（`inset: 0; pointer-events: none`），框本身 `pointer-events: auto`。**底部留出 video.js 控制条的高度（40px）不覆盖**，否则点不到播放按钮。
- 用 `ResizeObserver` 监听 `element` 尺寸，并在 `loadedmetadata` 时重算 `contentRect(element.clientWidth, element.clientHeight, element.videoWidth, element.videoHeight)`。
- 只画 `piecesAt(masks, currentTime)`。框样式：半透明填充 + 2px 边框；马赛克用斜线背景、模糊用浅灰、贴纸用贴纸缩略图（`stickerUrl`，内置的用对应纯色）。`method === "model_only"` 的框用虚线边框。选中的框显示 4 个角柄。
- 拖动：pointerdown 记起点并 `setPointerCapture`；pointermove 只更新本地 state；pointerup 时用 `dragPiece` 算出新分段，`applyWhole` 为真则 `applyToWholeMask`，否则只替换这一段，再 `onChange`。
- `editable` 为 false 时不响应拖动，只能点击选中。

### 5.2 `MaskPanel.tsx`

```tsx
export function MaskPanel(props: {
  masks: Mask[];
  unlocated: Unlocated[];
  duration: number;                         // 已上传贴纸 id
  applyWhole: boolean;
  onApplyWhole: (value: boolean) => void;
  onSelect: (id: string) => void;             // 同时把播放头跳到该遮挡第一段的 start_sec
  onChange: (masks: Mask[]) => void;          // 任何修改都传整份新列表
  onAddManual: () => void;
  onUpload: (file: File) => Promise<void>;
  onSeek: (sec: number) => void;
}): JSX.Element;
```

内容（用 antd，和现有界面一致）：
- 顶部一行：「全部样式」下拉（马赛克 / 模糊 / 贴纸），改了就把所有遮挡的 `style` 改掉；选贴纸时再出一个贴纸选择（内置「灰色块」「黑色块」「白色块」+ 已上传的缩略图 + 「上传 PNG」按钮，`accept="image/png"`，> 2MB 前端先拦）。
- 「新建遮挡」按钮 → `onAddManual`。「调整时作用于整条」开关 → `onApplyWhole`。
- 列表每行：开关（`enabled`）、原文、类别、`起止秒`（第一段起点到最后一段终点，`formatSec` 风格）、单条样式下拉、`model_only` 时显示 Tag「位置未校准」、`manual` 时 Tag「手动」、删除按钮（只对 `manual` 显示）。点行 → `onSelect`。
- 选中的遮挡下方显示「起点」「终点」两个 InputNumber（step 0.033），改的是第一段的 `start_sec` 和最后一段的 `end_sec`，并夹在 `[0, duration]`、保证 `start < end`。
- `unlocated` 非空时，列表上方一个 `Alert type="info"`：「有 N 处画面命中没有位置：原文 1、原文 2…。暂停到对应时间后点『新建遮挡』手动框选。」每个原文可点，点了 `onSeek(start_sec)`。

## 6. App.tsx 改动（只改这些）

1. 新 state：`masks: Mask[]`、`unlocated: Unlocated[]`、`selectedMask: string | null`、`applyWhole: boolean`（默认 false）、`stickers: string[]`、`playerElement: HTMLVideoElement | null`、`playing: boolean`（`handleTime` 第二个参数已经有）。
2. `enterEditor`、「重置为自动方案」的 `onOk`：拿到 `next` 之后 `const payload = await getMasks(next.id); setMasks(payload.masks); setUnlocated(payload.unlocated);`。进入编辑器时再 `listStickers()` 一次。
3. 遮挡自动保存：仿照 `rememberCuts` 写 `rememberMasks(next: Mask[])`：先 `setMasks(next)`，600 ms 防抖后 `saveMasks`；用**单独的** `maskSaveToken` / `maskSaveTimer`，不要和 cuts 的共用。保存失败 `message.error`。
4. `generateEdit`：在 `saveCuts` 之前先清掉遮挡防抖，`await saveMasks(job.id, masksRef.current)`（`masksRef` 仿 `cutsRef`）。
5. 「生成成片」按钮的 `disabled`：`editBusy || (cuts.length === 0 && !masks.some((m) => m.enabled))`。
6. `<VideoPane>`：`onReady` 里 `setPlayerElement(player.element)`；`overlay={editorOn && source === "media" ? <MaskOverlay ... editable={!playing} /> : null}`。只在看原视频时画覆盖层。
7. `<CutTimeline>` 下方加 `{editorOn ? <MaskPanel ... /> : null}`。`onAddManual` 用 `newManualMask(currentTime, job.duration_sec, 当前全局样式, 当前贴纸)`。
8. 第 1434 行左右的 `InputNumber`：`max={0.5}`、`step={0.05}`、`addonAfter="遮挡余量"`。
9. 重置确认框的 `content` 改为：`` `会覆盖时间轴上改过的删除段和遮挡。口播按整句删除；画面命中只遮挡，起止各多盖 ${padding} 秒。` ``
10. 其他地方（批量队列、设置、导出、识别流程）一律不动。

## 7. CutTimeline.tsx

只改 `sentenceCaption(cut, findings)`：优先用 `cut.unit_text`。有 `unit_text` 时返回 `` `删除整句：${unit_text}` ``（超过 40 字截断加「…」）；`method_start` 或 `method_end` 是 `valley` / `timestamp` 时末尾追加 `（边界需确认，建议播放听一下）`。没有 `unit_text` 时保留原来的逻辑。

## 8. 完成标准

- `cd frontend && npm run build` 通过。
- 现有 `frontend/*.test.ts` 和新的 `maskGeometry.test.ts` 都通过。
- 这台机器若不能做点击级验收，PR 描述里写明「只做了构建和单元测试」，并附手动验收步骤：进入剪辑 → 看到遮挡框跟着播放移动 → 暂停拖动一个框 → 刷新页面后位置还在 → 生成成片 → 切到「剪辑结果」确认打码生效。
