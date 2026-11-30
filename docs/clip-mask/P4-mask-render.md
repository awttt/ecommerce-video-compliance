# P4：遮挡接入剪辑方案，和剪辑一次渲染

先读 `README.md`、`P1c`、`P3`。本步把 P3 的轨迹放进剪辑方案，提供遮挡接口和贴纸上传，渲染时先打码再剪。前端在 P5。

## 改动清单

- [ ] `app/paths.py`：新增 `stickers_dir()`
- [ ] `app/schemas.py`：新增 `MaskPieceIn`、`MaskIn`、`MasksUpdate`、`MasksPublic`、`StickerPublic`；`CutRequest` 不改；`JobPublic` 加 `mask_count: int = 0`
- [ ] 新增 `app/core/mask_render.py`（滤镜图里遮挡那一部分）
- [ ] `app/core/ffmpeg.py`：新增 `has_filter`、`filter_script_args`
- [ ] `app/core/editor.py`：`_filter_graph` 接上遮挡链；`render_clean_video` / `_render` 多收 `masks`、`sticker_paths`；滤镜图写文件
- [ ] `app/services/manager.py`：`_load_edit_plan`、`_plan_payload`、`plan_edit`、`save_cuts`、`render_edit`、新增 `get_masks`、`save_masks`、`add_sticker`、`list_stickers`、`sticker_path`
- [ ] `app/api/routes.py`：5 个新接口
- [ ] `app/mcp_server.py`：不改（它调 `manager.cut`，行为跟着变即可）
- [ ] 新增 `tests/test_mask_render.py`；`tests/test_api.py` 剪辑流程按 §7 改

## 1. 剪辑方案 JSON（在 P1c 基础上加两个键）

```json
{
  "padding_sec": 0.2, "rendered": false,
  "cuts": [ ... P1c 的格式 ... ],
  "masks": [
    {"id": "m1", "enabled": true, "manual": false, "style": "mosaic", "sticker": null,
     "text": "¥99", "category": "价格", "method": "tracked",
     "pieces": [{"start_sec": 3.2, "end_sec": 5.467, "x": 0.71, "y": 0.81, "w": 0.24, "h": 0.09}]}
  ],
  "unlocated": [{"text": "¥199", "category": "价格", "start_sec": 8.0, "end_sec": 10.0}]
}
```

- `style ∈ {"mosaic", "blur", "sticker"}`。
- `sticker`：`style == "sticker"` 时必填。取值：`"builtin:gray"`、`"builtin:black"`、`"builtin:white"`（纯色块，不需要文件），或 40 位小写十六进制（用户上传的 PNG 的 sha1）。
- `unlocated`：没有框的画面命中，界面提示手动框选。
- `_load_edit_plan`：读不到 `masks` / `unlocated` 或不是 list 时当 `[]`；每条 mask 用 `MaskIn.model_validate` 校验，失败的丢掉并记 warning。
- `_plan_payload(padding_sec, cuts, *, rendered, masks, unlocated)`：`masks`、`unlocated` 变成必填关键字参数。**所有调用处**（`plan_edit`、`save_cuts`、`render_edit`、`save_masks`）都要传；`save_cuts` 和 `render_edit` 传旧方案里原有的 `masks` / `unlocated`，不能丢。
- `JobPublic` 里**不放** masks（太大，轮询会变慢），只放 `mask_count`（启用的遮挡条数）。遮挡用单独的 GET 接口取。

## 2. `app/schemas.py`

```python
class MaskPieceIn(BaseModel):
    start_sec: float = Field(ge=0)
    end_sec: float = Field(ge=0)
    x: float = Field(ge=0, le=1)
    y: float = Field(ge=0, le=1)
    w: float = Field(gt=0, le=1)
    h: float = Field(gt=0, le=1)


class MaskIn(BaseModel):
    id: str = Field(min_length=1, max_length=32, pattern=r"^[A-Za-z0-9_-]+$")
    enabled: bool = True
    manual: bool = False
    style: Literal["mosaic", "blur", "sticker"] = "mosaic"
    sticker: str | None = Field(default=None, pattern=r"^(builtin:(gray|black|white)|[0-9a-f]{40})$")
    text: str = Field(default="", max_length=80)
    category: str = Field(default="", max_length=20)
    method: str = Field(default="manual", max_length=20)
    pieces: list[MaskPieceIn] = Field(default_factory=list, max_length=300)

    @model_validator(mode="after")
    def _sticker_needs_id(self):
        if self.style == "sticker" and not self.sticker:
            raise ValueError("贴纸样式要选一张贴纸")
        return self


class MasksUpdate(BaseModel):
    masks: list[MaskIn] = Field(default_factory=list, max_length=200)


class MasksPublic(BaseModel):
    masks: list[MaskIn] = Field(default_factory=list)
    unlocated: list[dict] = Field(default_factory=list)


class StickerPublic(BaseModel):
    id: str
```

## 3. manager

### 3.1 `plan_edit` 在 P1c 基础上加

在算完口播删除段之后：

```python
margin = min(max(padding_sec, 0.0), 0.5)
masks, unlocated = [], []
pictures = [f for f in usable if f.source == "画面"]
for number, finding in enumerate(pictures, start=1):
    track = await build_track(source, finding, probe=probe, frame_times=frame_times, sample_fps=state.fps, margin_sec=margin)
    if track is None:
        unlocated.append({"text": finding.text, "category": finding.category, "start_sec": finding.start_sec, "end_sec": finding.end_sec})
        continue
    masks.append({"id": f"m{number}", "enabled": True, "manual": False, "style": "mosaic", "sticker": None,
                  "text": finding.text, "category": finding.category, "method": track.method,
                  "pieces": [asdict(p) for p in track.pieces]})
```

`message` 规则（按顺序取第一条成立的）：
1. 删除段盖住整段视频 → 沿用现有那句。
2. 有删除段或有遮挡 → `f"已生成剪辑方案：删除 {len(cuts)} 段，遮挡 {len(masks)} 处"`，若 `unlocated` 非空再接 `f"，{len(unlocated)} 处画面命中没有位置，需要手动框选"`。
3. 都没有 → `"没有口播命中，画面命中也没有位置。可以在时间轴上手动添加删除段，或在画面上手动框选遮挡。"`

`state.fps` 就是抽帧 FPS（任务字段 `fps`）。

### 3.2 `get_masks(job_id) -> MasksPublic`

任务没完成或没有方案：返回空。

### 3.3 `save_masks(job_id, masks: list[MaskIn]) -> MasksPublic`

1. `_editable` 检查；没有方案时先建一个空方案（`cuts=[]`）。
2. 每条 mask：piece 起止夹到 `[0, duration]`，`end <= start` 或宽高 < 0.002 的 piece 丢掉；`x + w`、`y + h` 夹到 ≤ 1；按 `start_sec` 排序；后一段起点早于前一段终点的，把后一段起点改成前一段终点（再丢掉变空的）。**这样同一条遮挡的分段一定不重叠，渲染依赖这一点。**
3. 一条 piece 都不剩的 mask 丢掉。
4. `sticker` 是 40 位十六进制的，文件 `stickers_dir() / f"{id}.png"` 不存在就 `raise RuntimeError("贴纸文件不存在，请重新上传")`。
5. 存方案（`rendered=False`），`message = f"已保存遮挡，共 {启用条数} 处"`，`touch`、`upsert_job`、`_publish`。

### 3.4 `render_edit`

- `cuts` 为空**且**没有启用的遮挡 → `RuntimeError("没有要删除的区间，也没有要遮挡的位置")`。只有遮挡时照常渲染（`normalize_cuts(duration, [])` 得到整段保留）。
- 收集启用遮挡用到的贴纸文件路径，传给 `render_clean_video(..., masks=enabled_masks, sticker_paths={id: path})`。
- `message = f"已生成剪辑视频，保留 {len(keeps)} 段，遮挡 {len(enabled_masks)} 处"`。

### 3.5 贴纸

- `stickers_dir()` = `data_dir() / "stickers"`（创建目录）。
- `add_sticker(data: bytes) -> str`：> 2 MB → `RuntimeError("贴纸不能超过 2MB")`；不是以 `b"\x89PNG\r\n\x1a\n"` 开头 → `RuntimeError("贴纸只支持 PNG")`；装了 cv2 时 `cv2.imdecode(..., IMREAD_UNCHANGED)` 解不出或宽高 > 4096 → `RuntimeError("贴纸图片无法读取")`。id = `hashlib.sha1(data).hexdigest()`，写入 `{id}.png`（已存在就不重写）。
- `list_stickers() -> list[str]`：目录里 `*.png` 的文件名主干，只收 40 位十六进制的，按修改时间倒序。
- `sticker_path(id) -> Path`：id 不匹配 `^[0-9a-f]{40}$` 或文件不存在 → `FileNotFoundError`。**必须先校验 id 再拼路径**，防路径穿越。

## 4. 接口（`app/api/routes.py`，全部 `dependencies=[Depends(require_login)]`，`_check_id(job_id)`）

| 方法 | 路径 | 正文 | 返回 |
| --- | --- | --- | --- |
| GET | `/jobs/{job_id}/masks` | — | `MasksPublic` |
| PUT | `/jobs/{job_id}/masks` | `MasksUpdate` | `MasksPublic` |
| POST | `/stickers` | multipart 字段 `file` | `StickerPublic` |
| GET | `/stickers` | — | `list[StickerPublic]` |
| GET | `/stickers/{sticker_id}` | — | `FileResponse`，`media_type="image/png"` |

错误映射照 `_edit_public`：`JobNotFound` 404，`RuntimeError`/`EditorError` 400，`FileNotFoundError` 404。上传读取时最多读 2 MB + 1 字节，超了直接 400，不要整个读进内存。

## 5. `app/core/mask_render.py` 参考实现

```python
"""把遮挡写成 ffmpeg 滤镜。分段时间在原片时间轴上，先打码再剪。"""

from __future__ import annotations

import math
from dataclasses import dataclass

_BUILTIN_Y = {"gray": 128, "black": 16, "white": 235}


def _floor_even(value: float) -> int:
    return int(math.floor(value / 2.0)) * 2


def _ceil_even(value: float) -> int:
    return int(math.ceil(value / 2.0)) * 2


@dataclass
class MaskLayout:
    width: int
    height: int
    xs: list[int]
    ys: list[int]
    gates: list[tuple[float, float]]


def layout_mask(mask: dict, display_w: int, display_h: int, start_time: float, half: float) -> MaskLayout | None:
    """一条遮挡用一个固定大小的块，按分段移动位置。块取所有分段里最大的宽高再加 4 像素，居中盖住每段的框。"""
    pieces = sorted(mask.get("pieces") or [], key=lambda p: p["start_sec"])
    if not pieces or display_w < 4 or display_h < 4:
        return None
    boxes = []
    for p in pieces:
        x0 = max(0, math.floor(p["x"] * display_w))
        y0 = max(0, math.floor(p["y"] * display_h))
        x1 = min(display_w, math.ceil((p["x"] + p["w"]) * display_w))
        y1 = min(display_h, math.ceil((p["y"] + p["h"]) * display_h))
        boxes.append((x0, y0, x1, y1))
    max_w, max_h = _floor_even(display_w), _floor_even(display_h)
    width = min(_ceil_even(max(b[2] - b[0] for b in boxes) + 4), max_w)
    height = min(_ceil_even(max(b[3] - b[1] for b in boxes) + 4), max_h)
    xs, ys, gates = [], [], []
    for p, (x0, y0, x1, y1) in zip(pieces, boxes):
        left = _floor_even((x0 + x1) / 2 - width / 2)
        top = _floor_even((y0 + y1) / 2 - height / 2)
        xs.append(max(0, min(left, _floor_even(display_w - width))))
        ys.append(max(0, min(top, _floor_even(display_h - height))))
        gates.append((p["start_sec"] + start_time - half, p["end_sec"] + start_time - half))
    return MaskLayout(width, height, xs, ys, gates)


def _gate(start: float, end: float) -> str:
    return f"gte(t,{start:.6f})*lt(t,{end:.6f})"


def position_expr(values: list[int], gates: list[tuple[float, float]]) -> str:
    return "+".join(f"{_gate(s, e)}*{v}" for v, (s, e) in zip(values, gates)) or "0"


def enable_expr(gates: list[tuple[float, float]]) -> str:
    return "+".join(_gate(s, e) for s, e in gates) or "0"


def effect_filter(style: str, sticker: str | None, width: int, height: int, has_gblur: bool) -> str:
    block = max(8, min(width, height) // 6)
    mosaic = f"scale={max(1, width // block)}:{max(1, height // block)}:flags=area,scale={width}:{height}:flags=neighbor"
    if style == "blur":
        sigma = max(8.0, min(width, height) / 4)
        if has_gblur:
            return f"gblur=sigma={sigma:.1f}:steps=3"
        radius = max(1, min(int(sigma), min(width, height) // 2 - 1))
        return f"boxblur={radius}:3"
    if style == "sticker" and sticker and sticker.startswith("builtin:"):
        luma = _BUILTIN_Y[sticker.split(":", 1)[1]]
        return f"format=yuv420p,lutyuv=y={luma}:u=128:v=128"
    return mosaic   # mosaic，以及用户贴纸的垫底（贴纸透明的地方也不能露出原字）


def build_mask_chain(
    masks: list[dict],
    *,
    display_w: int,
    display_h: int,
    start_time: float,
    half: float,
    has_gblur: bool,
    sticker_inputs: dict[str, int],
) -> tuple[list[str], str]:
    """返回 (滤镜片段, 输出标签)。没有启用的遮挡时返回 ([], "0:v")。
    sticker_inputs：用户贴纸遮挡的 mask id → ffmpeg 输入序号。"""
    laid = []
    for mask in masks:
        if not mask.get("enabled", True):
            continue
        layout = layout_mask(mask, display_w, display_h, start_time, half)
        if layout is not None:
            laid.append((mask, layout))
    if not laid:
        return [], "0:v"
    parts = ["[0:v]split=" + str(len(laid) + 1) + "[mbase]" + "".join(f"[msrc{i}]" for i in range(len(laid)))]
    current = "mbase"
    for i, (mask, layout) in enumerate(laid):
        x_expr = position_expr(layout.xs, layout.gates)
        y_expr = position_expr(layout.ys, layout.gates)
        effect = effect_filter(mask.get("style", "mosaic"), mask.get("sticker"), layout.width, layout.height, has_gblur)
        parts.append(f"[msrc{i}]crop={layout.width}:{layout.height}:x='{x_expr}':y='{y_expr}',{effect}[meff{i}]")
        top = f"meff{i}"
        if mask.get("id") in sticker_inputs:
            k = sticker_inputs[mask["id"]]
            parts.append(
                f"[{k}:v]scale={layout.width}:{layout.height}:force_original_aspect_ratio=increase,"
                f"crop={layout.width}:{layout.height},format=rgba[mst{i}]"
            )
            parts.append(f"[meff{i}][mst{i}]overlay=0:0:shortest=1[mstk{i}]")
            top = f"mstk{i}"
        parts.append(f"[{current}][{top}]overlay=x='{x_expr}':y='{y_expr}':enable='{enable_expr(layout.gates)}'[mout{i}]")
        current = f"mout{i}"
    return parts, current
```

表达式里的逗号放在单引号内，ffmpeg 滤镜图不会把它当成分隔符（已在 ffmpeg 9 上验证可解析）。

## 6. `app/core/editor.py` 和 `app/core/ffmpeg.py`

`ffmpeg.py` 新增：

```python
async def has_filter(name: str) -> bool:
    """本机 ffmpeg 有没有这个滤镜。结果缓存。"""          # ffmpeg -hide_banner -filters，按行第二列匹配

async def filter_script_args(path: Path) -> list[str]:
    """滤镜图从文件读。老版本用 -filter_complex_script，7.0 以后用 -/filter_complex。结果缓存。"""
    # ffmpeg -hide_banner -h full 输出里有 "filter_complex_script" 就返回 ["-filter_complex_script", str(path)]，
    # 否则返回 ["-/filter_complex", str(path)]
```

`editor.py`：
- `render_clean_video(source, output, keeps, probe, frame_times, *, masks=(), sticker_paths=None)`，`_render` 同样透传。
- `_render`：输入顺序固定为 `-i source`，然后每条「启用、style 为 sticker、sticker 不是 builtin」的遮挡按出现顺序加 `-loop 1 -i <png>`，序号从 1 起，记进 `sticker_inputs`。
- `_filter_graph`：先 `build_mask_chain(...)`（`display_w/h` 用 `probe.display_width/height`，`half` 同 P1c，`has_gblur = await has_filter("gblur")` 在 `_render` 里算好传进来）。拿到输出标签 `label`：
  - `label == "0:v"`：保留段照 P1c 用 `[0:v]trim=...`。
  - 否则：保留段只有 1 个时直接 `[label]trim=...`；多个时先 `[label]split=n[vk0][vk1]...`，再各自 `trim`。
  - 音频部分和 P1c 完全一样（仍从 `[0:a]` 取）。
- 滤镜图写到 `output.with_suffix(".filter.txt")`，用 `filter_script_args` 传给 ffmpeg，渲染结束（成功或失败）都删掉这个文件。命令行里不再出现 `-filter_complex <字符串>`。

## 7. `tests/test_api.py` 剪辑流程再改一次

P2 之后模拟识别的画面命中带框；测试视频是纯黑的，模板太平，P3 会退回 `model_only`。所以：
- `planned`：`cuts == []`，`mask_count >= 1`，`"遮挡" in message`。
- 新增：`GET /api/jobs/{id}/masks` 返回至少 1 条，`method == "model_only"`。
- 新增：`PUT /api/jobs/{id}/masks` 传一条两段重叠的遮挡，读回后两段不重叠；传 `style="sticker"` 不带 `sticker` 返回 422。
- 最后 `POST .../cut`：改回断言 200、`output_ready is True`，输出时长与原片相差 < 0.1 秒（只遮挡不剪）。
- 新增贴纸：上传非 PNG → 400；上传 > 2MB → 400；上传合法 PNG → 返回 40 位 id，`GET /api/stickers/{id}` 是 `image/png`；`GET /api/stickers/..%2F..%2Fapp.db` → 404。

## 8. 新测试 `tests/test_mask_render.py`

纯函数（不需要 ffmpeg）：

| 测试名 | 断言 |
| --- | --- |
| `test_layout_block_covers_every_piece` | 随机 50 条分段（seed 固定）：每段框的像素范围都在 `[x, x + width) × [y, y + height)` 内 |
| `test_layout_numbers_are_even` | `width`、`height`、所有 `xs`、`ys` 都是偶数 |
| `test_gates_are_shifted_by_half_a_frame` | 分段 2.0–5.0，`half = 1/60`，`start_time = 0.5`：gate == (2.5 − 1/60, 5.5 − 1/60) |
| `test_disabled_and_empty_masks_pass_through` | 全部 `enabled=False` 或 `pieces=[]`：返回 `([], "0:v")` |
| `test_effect_filters` | mosaic 含 `flags=neighbor`；blur 在 `has_gblur=False` 时用 `boxblur`；`builtin:black` 含 `lutyuv=y=16` |

渲染（需要 libx264 和 cv2；素材用 P3 的 `make_text_video(..., "static")`；遮挡直接用真值：一条分段 `start_sec=60/30, end_sec=150/30`，框为真值框）。比较原片和输出解码后的灰度帧，「变了」= 真值框内平均绝对差 > 10，「没变」= < 4：

| 测试名 | 断言 |
| --- | --- |
| `test_mosaic_hides_the_text_on_every_frame` | 第 60–149 帧都「变了」；第 59、150 帧「没变」 |
| `test_pixels_outside_the_block_are_untouched` | 每一帧，块外区域平均绝对差 < 4 |
| `test_blur_and_builtin_sticker_hide_the_text` | 参数化 `blur`、`sticker + builtin:gray`：同第一条 |
| `test_user_sticker_has_a_mosaic_underneath` | 左半不透明红、右半全透明的 PNG：块左半接近红色；块右半「变了」 |
| `test_masks_follow_the_cut_timeline` | 再加删除段 1.0–2.0 秒（30 帧）：输出第 29 帧「没变」、第 30 帧「变了」、第 119 帧「变了」、第 120 帧「没变」（对照原片第 29、60、149、150 帧） |
| `test_three_hundred_pieces_render` | 一条遮挡 300 个单帧分段、每段右移 1 像素：能出片，且命令行参数里没有超过 2000 字符的单个参数 |
