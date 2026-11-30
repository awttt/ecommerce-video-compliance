# P2：画面模型返回坐标框

先读 `README.md`。本步只让每条画面命中带上「在哪几个抽帧时刻、框在哪里」，存进数据库。不做遮挡、不改前端。

## 改动清单

- [ ] `app/core/prompts.py`：只改 `SYSTEM_PROMPT` 文本
- [ ] 新增 `app/core/bbox.py`
- [ ] `app/schemas.py`：`Frame` 加 `crop`；`RawHit`、`Finding` 加 `boxes`
- [ ] `app/core/ffmpeg.py`：`extract_source_frames` 构造 `Frame` 时带上 `crop`
- [ ] `app/core/parsing.py`：`parse_frame_result` 解析 `框`、改去重
- [ ] `app/core/deepseek.py`：`DeepSeekRecognizer.recognize` 两处 `parse_frame_result` 调用多传参数；`MockRecognizer.recognize` 带一个框
- [ ] `app/core/aggregate.py`：按位置分簇、合并框、`refold_findings` 带框
- [ ] `app/db.py`：`findings.boxes_json` 列
- [ ] 新增 `tests/test_picture_box.py`

## 1. 提示词

`SYSTEM_PROMPT` 里，在 `- 位置用简短中文描述文字在画面中的位置。` 下一行**插入**：

```
- 框：这段原文在图中的外接矩形 [左, 上, 右, 下]，按整张图的宽和高换算成 0 到 1000 的整数。只框住这段原文的笔画，不要框住整张贴纸、整个商品或同一行的其他文字。同一段原文在图中出现在两处，就分成两条。
```

示例 JSON 改为（只多了 `"框"`）：

```
{"items":[{"类别":"价格","原文":"¥199","位置":"画面右下角价格贴纸","框":[712,815,948,902],"置信度":"确定","判定理由":"带货币符号且位于商品旁价格标签","备注":""}]}
```

其余字一个都不要改。`user_prompt` 不改。

## 2. `app/core/bbox.py` 参考实现

```python
"""画面命中的坐标框：统一成相对整帧的 0–1 小数。"""

from __future__ import annotations

import math
from pathlib import Path

# 标定脚本（calibrate.md）跑完后按结果改这里。提示词要求 0–1000，先都按这个。
BBOX_CONVENTION: dict[str, str] = {
    "glm-5.3-flash": "norm1000",
    "deepseek-flash": "norm1000",
    "qwen3.8-flash": "norm1000",
}
MIN_AREA = 0.0001
MAX_AREA = 0.6
_SOF = {0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF}


def jpeg_size(path: str | Path) -> tuple[int, int] | None:
    """读 JPEG 头里的宽高，不解码。"""
    try:
        data = Path(path).read_bytes()
    except OSError:
        return None
    if data[:2] != b"\xff\xd8":
        return None
    index = 2
    while index + 9 < len(data):
        if data[index] != 0xFF:
            index += 1
            continue
        marker = data[index + 1]
        if marker == 0xFF or marker == 0x01 or 0xD0 <= marker <= 0xD8:
            index += 1 if marker == 0xFF else 2
            continue
        length = int.from_bytes(data[index + 2 : index + 4], "big")
        if marker in _SOF:
            height = int.from_bytes(data[index + 5 : index + 7], "big")
            width = int.from_bytes(data[index + 7 : index + 9], "big")
            return (width, height) if width > 0 and height > 0 else None
        index += 2 + length
    return None


def normalize_box(
    raw: object,
    *,
    model: str = "",
    image_size: tuple[int, int] | None = None,
    crop: tuple[float, float, float, float] | None = None,
) -> tuple[float, float, float, float] | None:
    """模型的 [左, 上, 右, 下] 转成相对整帧的 (x, y, w, h)。不合理就返回 None。"""
    if not isinstance(raw, (list, tuple)) or len(raw) != 4:
        return None
    try:
        values = [float(item) for item in raw]
    except (TypeError, ValueError):
        return None
    if any(math.isnan(item) or math.isinf(item) or item < -1 for item in values):
        return None
    convention = BBOX_CONVENTION.get(model, "")
    if not convention:
        peak = max(values)
        convention = "unit" if peak <= 1.0 else "norm1000" if peak <= 1000 else "pixel"
    if convention == "unit":
        scale_x = scale_y = 1.0
    elif convention == "norm1000":
        scale_x = scale_y = 1000.0
    else:
        if not image_size:
            return None
        scale_x, scale_y = float(image_size[0]), float(image_size[1])
    left, top, right, bottom = values[0] / scale_x, values[1] / scale_y, values[2] / scale_x, values[3] / scale_y
    left, right = sorted((left, right))
    top, bottom = sorted((top, bottom))
    left, top = max(0.0, left), max(0.0, top)
    right, bottom = min(1.0, right), min(1.0, bottom)
    width, height = right - left, bottom - top
    if width <= 0 or height <= 0 or not (MIN_AREA <= width * height <= MAX_AREA):
        return None
    if crop is not None:
        cx, cy, cw, ch = crop
        left, top, width, height = cx + left * cw, cy + top * ch, width * cw, height * ch
    return (round(left, 4), round(top, 4), round(width, 4), round(height, 4))


def iou(a: dict, b: dict) -> float:
    """两个 {"x","y","w","h"} 的交并比。"""
    left, top = max(a["x"], b["x"]), max(a["y"], b["y"])
    right, bottom = min(a["x"] + a["w"], b["x"] + b["w"]), min(a["y"] + a["h"], b["y"] + b["h"])
    inter = max(0.0, right - left) * max(0.0, bottom - top)
    union = a["w"] * a["h"] + b["w"] * b["h"] - inter
    return inter / union if union > 0 else 0.0


def center_distance(a: dict, b: dict) -> float:
    return math.hypot((a["x"] + a["w"] / 2) - (b["x"] + b["w"] / 2), (a["y"] + a["h"] / 2) - (b["y"] + b["h"] / 2))
```

## 3. `app/schemas.py`

```python
class Frame(BaseModel):
    index: int
    start_sec: float
    end_sec: float
    path: str
    crop: tuple[float, float, float, float] | None = None   # 新增：闪帧放大时的裁切（相对整帧）
```

`RawHit` 末尾加：`boxes: list[dict] = Field(default_factory=list)`。

`Finding` 末尾加：`boxes: list[dict] | None = Field(default=None, exclude=True)`。
`exclude=True` 是故意的：框只给遮挡用，不进 API 响应（界面每 700 ms 轮询一次，带上会很大），不进导出。`export_dict` 不改。

每个框 dict 固定 5 个键：`{"t": 抽帧时刻秒, "x": , "y": , "w": , "h": }`，都是 float，`round(..., 4)`（`t` 用 3 位）。

## 4. `app/core/ffmpeg.py`

`extract_source_frames` 末尾构造 `Frame` 处：`magnify_flash` 成功才传 `crop=span.crop`；`span.crop is None` 或放大失败（进了 except）传 `crop=None`。用一个局部变量记住是否成功。别的地方不改。

## 5. `app/core/parsing.py`

`parse_frame_result(content, frame, *, model: str = "", image_size: tuple[int, int] | None = None)`：

1. 每个 item 照旧走 `_one(...)` 得到 `hit`。然后 `box = normalize_box(item.get("框") or item.get("box") or item.get("bbox"), model=model, image_size=image_size, crop=frame.crop)`；有 box 就 `hit.boxes = [{"t": round(frame.start_sec, 3), "x": .., "y": .., "w": .., "h": ..}]`。**没有框不丢命中。**
2. 去重改成：同类别 + 同 `_norm(text)` 的两条，只有在「其中一条没框」或「两个框 `iou >= 0.5`」时才算重复。两个框不重叠的就是画面上两处，都留下。
3. `_one` 不改。`parse_speech_result` 不改。

## 6. `app/core/deepseek.py`

- `DeepSeekRecognizer.recognize`：在 `encoded = ...` 之后加 `image_size = await asyncio.to_thread(jpeg_size, frame.path)`；两处 `parse_frame_result(content, frame)` 都改成 `parse_frame_result(content, frame, model=model, image_size=image_size)`。**请求体不改。**
- `MockRecognizer.recognize`：那条 RawHit 加 `boxes=[{"t": round(frame.start_sec, 3), "x": 0.7, "y": 0.8, "w": 0.25, "h": 0.1}]`。
- 核对 `apply_rules`（`app/core/rules.py`）返回的命中仍带 `boxes`。如果它新建了 RawHit 而没抄 `boxes`，在 PR 描述里写出来，**并且只在那一处补上 `boxes=hit.boxes`**。

## 7. `app/core/aggregate.py`

在 `aggregate` 里，`groups` 分好之后、按时间串之前，对**来源是画面且不是解析失败**的组先做位置分簇：

```python
_SAME_PLACE_IOU = 0.2
_SAME_PLACE_DISTANCE = 0.25


def _last_box(items: list[RawHit]) -> dict | None:
    for item in reversed(items):
        if item.boxes:
            return item.boxes[-1]
    return None


def _split_by_place(grouped: list[RawHit]) -> list[list[RawHit]]:
    """同一段文字在画面不同位置时分开。同一帧里的两条一定分开。没有框的跟时间最近的一簇。"""
    clusters: list[list[RawHit]] = []
    loose: list[RawHit] = []
    for hit in sorted(grouped, key=lambda item: (item.start_sec, item.end_sec)):
        if not hit.boxes:
            loose.append(hit)
            continue
        box = hit.boxes[0]
        best: list[RawHit] | None = None
        best_score = -1.0
        for cluster in clusters:
            if any(abs(item.start_sec - hit.start_sec) < 1e-3 and item.boxes for item in cluster):
                continue
            ref = _last_box(cluster)
            if ref is None:
                continue
            overlap = iou(box, ref)
            if overlap < _SAME_PLACE_IOU and center_distance(box, ref) > _SAME_PLACE_DISTANCE:
                continue
            score = overlap - center_distance(box, ref)
            if score > best_score:
                best, best_score = cluster, score
        if best is None:
            clusters.append([hit])
        else:
            best.append(hit)
    if not clusters:
        return [loose] if loose else []
    for hit in loose:
        nearest = min(clusters, key=lambda cluster: min(abs(item.start_sec - hit.start_sec) for item in cluster))
        nearest.append(hit)
    return clusters
```

- 每簇再各自走现在的「按时间间隔串起来」逻辑。口播组、解析失败组不分簇。
- `_merge`：`boxes` = 所有 item 的 `boxes` 拼起来按 `t` 排序，最多保留 2000 个；一个都没有就 `None`。解析失败行 `boxes=None`。
- `refold_findings` 构造 RawHit 时加 `boxes=list(item.boxes or [])`。
- 现有聚合测试必须原样通过（它们都没有框，行为不能变）。

## 8. `app/db.py`

- `_ensure_columns` 里加 `await self._add_column("findings", "boxes_json", "TEXT")`。
- `replace_findings`：多写一列 `json.dumps(item.boxes, ensure_ascii=False) if item.boxes else None`。
- `get_findings`：读 `boxes_json`，`json.loads` 失败或不是 list 就 `None`。用 `"boxes_json" in row.keys()` 判断，兼容旧库。

## 9. 测试 `tests/test_picture_box.py`

| 测试名 | 断言 |
| --- | --- |
| `test_prompt_asks_for_a_box_in_thousandths` | `"框" in SYSTEM_PROMPT` 且 `"0 到 1000" in SYSTEM_PROMPT`；原来的禁推测断言仍成立 |
| `test_normalize_box_reads_thousandths` | `normalize_box([100, 200, 300, 400], model="glm-5.3-flash") == (0.1, 0.2, 0.2, 0.2)` |
| `test_normalize_box_guesses_unknown_models` | 未知 model：`[0.1,0.2,0.3,0.4]` 当小数；`[100,200,300,400]` 当千分；`[1200, 100, 1600, 300]` 配 `image_size=(1920,1080)` 当像素 |
| `test_normalize_box_swaps_clamps_and_rejects` | 左右颠倒能换回；`[-0.5, ...]` 夹到 0；面积 < 0.0001 或 > 0.6 返回 None；不是 4 个数返回 None；字符串返回 None |
| `test_flash_crop_maps_back_to_the_full_frame` | `crop=(0.5, 0.5, 0.25, 0.25)`，`[0,0,1000,1000]` → `(0.5, 0.5, 0.25, 0.25)` |
| `test_jpeg_size_reads_the_header` | 手写最小 JPEG 字节（SOI + APP0 + SOF0 写宽 640 高 360）存文件，返回 `(640, 360)`；非 JPEG 返回 None |
| `test_parse_frame_result_keeps_the_box` | `Frame(start_sec=3.0, ...)` + 带 `框` 的 JSON：`hits[0].boxes == [{"t": 3.0, "x": 0.712, "y": 0.815, "w": 0.236, "h": 0.087}]` |
| `test_parse_frame_result_keeps_hits_without_a_box` | 不带 `框`：命中还在，`boxes == []` |
| `test_parse_frame_result_keeps_the_same_text_at_two_places` | 同一帧两个「¥99」，框不重叠：2 条；框重叠（IoU ≥ 0.5）：1 条 |
| `test_aggregate_splits_two_price_tags_with_the_same_text` | 0、1、2 秒三帧，每帧左上和右下各一个「¥99」：聚合后 2 条 Finding，各带 3 个框 |
| `test_aggregate_keeps_a_moving_text_together` | 「¥99」每秒右移 0.1，3 帧：1 条 Finding，3 个框 |
| `test_aggregate_without_boxes_is_unchanged` | 无框命中聚合结果的起止、条数和改动前一致（挑 test_core.py 里一组现有输入复用） |
| `test_refold_keeps_boxes` | `refold_findings` 前后 `boxes` 相同 |
| `test_boxes_survive_the_database` | `replace_findings` 后 `get_findings` 读回的 `boxes` 相同；没有框的读回 `None` |
| `test_boxes_stay_out_of_export_and_api` | `export_dict()` 还是 8 个键；`Finding.model_dump(by_alias=True)` 里没有 `boxes` |
| `test_mock_recognizer_returns_a_box` | `MockRecognizer` 奇数帧命中带 1 个框 |
| `test_rules_keep_the_box` | 带框的 RawHit 经过 `apply_rules` 后框还在 |
