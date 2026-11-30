# P3：遮挡轨迹（收紧框、逐帧跟踪、压成分段）

先读 `README.md`、`P2-picture-box.md`。本步新增一个模块，输入一条带 `boxes` 的画面命中，输出逐帧准确的遮挡分段。**不接入 manager、不渲染、不改前端**（P4 接）。

## 改动清单

- [ ] `app/core/ffmpeg.py`：`VideoProbe` 加 `rotation`、`display_width`、`display_height`
- [ ] 新增 `app/core/mask_track.py`
- [ ] 新增 `tests/mask_video.py`（测试素材生成，不是测试文件）
- [ ] 新增 `tests/test_mask_track.py`

## 1. 为什么要这一步

- 模型框会偏几十像素 → 在原帧上找文字笔画，把框收紧到笔画上，再外扩一点。
- 抽帧只有 0.5–2 FPS → 用模板匹配逐帧看文字在不在，找到出现帧和消失帧。
- 文字会移动 → 逐帧跟踪位置。
- 渲染要的是「几段时间、每段一个框」→ 把逐帧框压成位置基本不变的分段，段内取所有帧框的并集，保证每一帧都盖住。

## 2. `app/core/ffmpeg.py`

`VideoProbe.__init__` 末尾加 `rotation: int = 0`。`probe_video` 从视频流读旋转角：先看 `side_data_list` 里带 `rotation` 的项，再看 `tags.rotate`；取整后归一到 `{0, 90, 180, 270}`（`-90` 记 270）。加两个属性：

```python
@property
def display_width(self) -> int:
    return self.height if self.rotation in (90, 270) else self.width

@property
def display_height(self) -> int:
    return self.width if self.rotation in (90, 270) else self.height
```

ffmpeg 解码默认会按旋转元数据转正，抽帧送给模型的图也是转正后的，所以本功能所有坐标都按 `display_*`。

## 3. 数据结构和常量（不许改）

```python
TRACK_SCORE = 0.45          # 模板匹配得分达标线。故意偏低，淡入淡出时也认
EDGE_FRAMES = 2             # 出现帧前、消失帧后各多盖几帧
LOST_BREAK_SEC = 0.5        # 中间连续看不到超过这么久、且这段里没有样本，才断开
REFINE_EXPAND = 0.5         # 收紧时搜索区向四周扩模型框尺寸的多少
REFINE_MIN_EXPAND_PX = 40
PAD_RATIO = 0.06            # 收紧成功后的外扩
PAD_MIN_PX = 4
LOOSE_PAD_RATIO = 0.15      # 收紧失败、只用模型框时的外扩
SEARCH_RATIO = 0.3          # 逐帧跟踪时，在上一帧位置周围找多远
MIN_SEARCH_PX = 8
PIECE_TOLERANCE_PX = (3, 6, 12, 24)
MAX_PIECES = 300
REGION_MAX_W = 640          # 跟踪时裁出的区域太大就缩小到这个尺寸以内
REGION_MAX_H = 360
MIN_TEMPLATE_STD = 5.0      # 模板太平（纯色）就不跟踪
MAX_SCAN_SEC = 120.0        # 单条命中最多扫这么长，超过就用 model_only


@dataclass
class MaskPiece:
    start_sec: float        # 第一帧的开始时间
    end_sec: float          # 最后一帧之后那一帧的开始时间（最后一帧就是片尾）
    x: float                # 0–1，相对显示后的整帧
    y: float
    w: float
    h: float


@dataclass
class MaskTrack:
    pieces: list[MaskPiece]
    method: str             # "tracked" 或 "model_only"
```

同一条轨迹里的分段**时间不重叠、按时间排序**（P4 的渲染依赖这一点）。

## 4. 对外函数

```python
async def build_track(
    video: Path,
    finding: Finding,
    *,
    probe: VideoProbe,
    frame_times: list[float],
    sample_fps: float,
    margin_sec: float = 0.0,
) -> MaskTrack | None:
    """finding.boxes 为空返回 None。其余情况一定返回轨迹，失败就退回 model_only。"""
```

流程：

1. `boxes = sorted(finding.boxes or [], key=t)`；空 → `None`。
2. `interval = min(2.0, 1.0 / sample_fps)`（`sample_fps <= 0` 时用 2.0）。
3. 下列任一成立 → `return model_only_track(...)`：cv2/numpy 导入失败；`frame_times` 为空；`display_width/height` 为 0；`boxes[-1].t - boxes[0].t > MAX_SCAN_SEC`。
4. 扫描时间 `[t0, t1] = [boxes[0].t - interval, boxes[-1].t + interval]`，夹到 `[0, duration]`。
5. 扫描区域 `R`（显示像素）：所有样本框的并集，四边各扩 `max(REFINE_EXPAND × 该边方向的框尺寸, REFINE_MIN_EXPAND_PX)`，夹到画面内，宽高取偶数。缩放系数 `f = min(1, REGION_MAX_W / Rw, REGION_MAX_H / Rh)`。
6. `times, frames = await read_region_frames(video, t0, t1, R, f, probe.start_time)`（见 §5）。失败或帧数为 0 → `model_only_track`。
7. `await asyncio.to_thread(_track_sync, ...)` 做 §6 的全部计算，返回轨迹。异常一律记 warning 后 `model_only_track`。

```python
def model_only_track(boxes, *, interval, frame_times, duration, display_size, margin_sec) -> MaskTrack:
```

- 每个样本一个分段。第 i 段时间：起点 = 前一样本和本样本 `t` 的中点（第一段用 `t_0 - interval`），终点 = 本样本和后一样本的中点（最后一段用 `t_n + interval`）；首段起点再减 `margin_sec`，末段终点再加 `margin_sec`；夹到 `[0, duration]`。
- 起点向下吸附到不晚于它的帧起点，终点向上吸附到不早于它的帧起点（`frame_times` 为空就不吸附）。
- 框 = 前一个、本个、后一个样本框的并集，再每边外扩 `LOOSE_PAD_RATIO × 框尺寸`（至少 `PAD_MIN_PX` 像素），夹到画面内。
- `method = "model_only"`。

## 5. 读区域帧

```python
async def read_region_frames(
    video: Path,
    start: float,
    end: float,
    region: tuple[int, int, int, int],   # 显示像素 (x, y, w, h)，宽高为偶数
    scale: float,
    start_time: float,
) -> tuple[list[float], object] | None:
    """解出 [start, end] 内每一帧的这块区域，灰度、按 scale 缩小。返回 (每帧时间, N×h×w 的 uint8 数组)。"""
```

命令（照抄顺序）：

```
ffmpeg -hide_banner -loglevel info -nostdin <thread_args>
       -copyts -ss {start + start_time:.6f} -t {end - start:.6f} -i <video>
       -map 0:v:0 -an
       -vf crop={rw}:{rh}:{rx}:{ry},scale={ow}:{oh}:flags=area,format=gray,showinfo
       <await vfr_args()> -f rawvideo <thread_args> -
```

- `ow = max(2, int(rw * scale) // 2 * 2)`，`oh` 同理。
- 用 `ffmpeg_slot()` + `spawn_process(..., stdout=PIPE, stderr=PIPE)` + `communicate()`。
- 每帧时间：stderr 里 `pts_time:` 后面的数减去 `start_time`。
- `frames = np.frombuffer(stdout, np.uint8).reshape(-1, oh, ow)`。
- 时间个数和帧数相差 ≤ 2：都截到较短的那个；相差更多，或返回码非 0：返回 `None`。

## 6. 核心计算 `_track_sync`（同步函数，在线程里跑）

坐标约定：`to_region(box)` 把样本框（0–1）换成扫描区域内的像素 `(x, y, w, h)`：`((bx·W − rx)·f, (by·H − ry)·f, bw·W·f, bh·H·f)`，取整。`W, H = display_width, display_height`。

### 6.1 收紧（每个样本一次）

`k_s` = 扫描帧里时间离样本 `t` 最近的那一帧。`refined_s, ok_s = refine_box(frames[k_s], to_region(sample))`。

```python
def refine_box(gray, box: tuple[int, int, int, int]) -> tuple[tuple[int, int, int, int], bool]:
    """在模型框附近找文字笔画，返回收紧后的框和是否可信。不可信时原样返回模型框。"""
    import cv2

    height_px, width_px = gray.shape[:2]
    x, y, w, h = box
    if w < 2 or h < 2:
        return box, False
    ex = max(int(w * REFINE_EXPAND), REFINE_MIN_EXPAND_PX)
    ey = max(int(h * REFINE_EXPAND), REFINE_MIN_EXPAND_PX)
    x0, y0 = max(0, x - ex), max(0, y - ey)
    x1, y1 = min(width_px, x + w + ex), min(height_px, y + h + ey)
    roi = gray[y0:y1, x0:x1]
    if roi.size == 0:
        return box, False
    k = max(3, int(round(h * 0.5)) | 1)
    kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (k, k))
    strokes = cv2.max(cv2.morphologyEx(roi, cv2.MORPH_TOPHAT, kernel), cv2.morphologyEx(roi, cv2.MORPH_BLACKHAT, kernel))
    _, mask = cv2.threshold(strokes, 0, 255, cv2.THRESH_BINARY | cv2.THRESH_OTSU)
    join = cv2.getStructuringElement(cv2.MORPH_RECT, (max(3, int(round(h * 0.6))), 3))
    mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, join)
    count, _labels, stats, _ = cv2.connectedComponentsWithStats(mask, connectivity=8)
    parts = []
    for index in range(1, count):
        cx, cy, cw, ch, area = (int(v) for v in stats[index])
        if area >= 6 and 0.25 * h <= ch <= 2.5 * h:
            parts.append((cx, cy, cx + cw, cy + ch))
    mx0, my0, mx1, my1 = x - x0, y - y0, x - x0 + w, y - y0 + h
    picked = [p for p in parts if not (p[2] < mx0 or p[0] > mx1 or p[3] < my0 or p[1] > my1)]
    if not picked:
        return box, False
    # 沿同一行往两边长：竖直方向和已选部分重叠一半以上、水平间隔不超过一个字高的，也收进来
    grown = True
    while grown:
        grown = False
        ux0, uy0 = min(p[0] for p in picked), min(p[1] for p in picked)
        ux1, uy1 = max(p[2] for p in picked), max(p[3] for p in picked)
        for p in parts:
            if p in picked:
                continue
            overlap = min(p[3], uy1) - max(p[1], uy0)
            gap = max(p[0] - ux1, ux0 - p[2], 0)
            if overlap >= 0.5 * (p[3] - p[1]) and gap <= h:
                picked.append(p)
                grown = True
    ux0, uy0 = min(p[0] for p in picked), min(p[1] for p in picked)
    ux1, uy1 = max(p[2] for p in picked), max(p[3] for p in picked)
    refined = (x0 + ux0, y0 + uy0, ux1 - ux0, uy1 - uy0)
    ratio = (refined[2] * refined[3]) / float(w * h)
    shift = ((refined[0] + refined[2] / 2 - x - w / 2) ** 2 + (refined[1] + refined[3] / 2 - y - h / 2) ** 2) ** 0.5
    if not (0.3 <= ratio <= 3.0) or shift > 0.5 * (w * w + h * h) ** 0.5:
        return box, False
    return refined, True
```

### 6.2 逐帧跟踪（单趟从前往后）

- 模板：`frames[k_s]` 里裁出 `refined_s`。`std < MIN_TEMPLATE_STD` 的样本不能当模板；所有样本都不能 → `model_only_track`。
- 每一帧 k：模板用帧号离 k 最近的可用样本。预测位置：上一帧得分 ≥ `TRACK_SCORE` 就用上一帧位置，否则用该样本的 `refined_s` 位置。在预测位置四周各扩 `max(MIN_SEARCH_PX, SEARCH_RATIO × 模板宽/高)` 的窗口里做 `cv2.matchTemplate(..., cv2.TM_CCOEFF_NORMED)`，取 `minMaxLoc` 的最大值和位置。窗口比模板小、或得分是 NaN：得分记 0，位置记预测位置。
- 记下每帧的 `(位置, 模板宽高, 得分, 用的是哪个样本)`。

### 6.3 定起止

- `first`、`last` = 所有 `k_s` 的最小、最大值。从 `first` 往前，只要前一帧得分 ≥ `TRACK_SCORE` 就继续往前；从 `last` 往后同理。得到 `[start, end]`。
- `[start, end]` 内得分 < `TRACK_SCORE` 的连续段：如果段里没有任何 `k_s`，且时长（段后一帧时间 − 段首帧时间）> `LOST_BREAK_SEC`，就从轨迹里去掉，轨迹在这里断成两截。其余低分帧沿用前一个达标帧的位置（前面没有就用后面最近的达标帧）。

### 6.4 换回整帧像素、加余量

- 每帧框：`x = rx + pos_x / f`，`w = tpl_w / f`，y、h 同理。外扩：该帧所用样本 `ok_s` 为真用 `PAD_RATIO`，否则 `LOOSE_PAD_RATIO`；每边 `max(ratio × 尺寸, PAD_MIN_PX)`。左上取 `floor`，右下取 `ceil`，夹到画面内。
- 扫描帧时间 → 全片帧号：`frame_times` 里最近的那个。
- 每一截轨迹：前面再补 `EDGE_FRAMES` 帧，并继续补到时间 ≥ `首帧时间 − margin_sec`；后面同理。补出来的帧用该截首/末帧的框。不超出片头片尾。

### 6.5 压成分段

```python
def compress(frames: list[tuple[int, tuple[int, int, int, int]]], tolerance: int) -> list[tuple[int, int, tuple[int, int, int, int]]]:
    """frames 是 [(全片帧号, (x0, y0, x1, y1))]，帧号升序。返回 [(首帧号, 末帧号, 并集框)]。
    帧号不连续，或四条边任一条离本段第一帧超过 tolerance，就开新段。"""
```

- 依次用 `PIECE_TOLERANCE_PX` 的 3、6、12、24 压，第一个使总段数 ≤ `MAX_PIECES` 的结果就用。24 还超：把帧平均分成 `MAX_PIECES` 份，每份取并集（帧号不连续处仍然要断开）。
- 每段转 `MaskPiece`：`start_sec = frame_times[首帧号]`，`end_sec = frame_times[末帧号 + 1]`（末帧是最后一帧时用 `duration`），框除以 `W/H` 后 `round(..., 4)`。
- `method = "tracked"`。

## 7. 测试素材 `tests/mask_video.py`

用 numpy + cv2 画帧，经管道交给 ffmpeg 编码。不用 drawtext（不同平台字体路径不同）。没有 cv2 或 libx264 时调用方 skip。

```python
FPS = 30
SIZE = (640, 360)

def render_frame(index: int, kind: str) -> tuple["np.ndarray", tuple[int, int, int, int] | None, float]:
    """返回 (BGR 帧, 真值框 (x0, y0, x1, y1) 或 None, 文字不透明度)。"""

def make_text_video(path: Path, kind: str, seconds: float = 6.0) -> list[tuple[tuple[int, int, int, int] | None, float]]:
    """写出 mp4，返回每帧的 (真值框, 不透明度)。"""

def model_samples(truth, *, fps: float = 1.0, seed: int = 0, shifted: int | None = 1) -> list[dict]:
    """模拟模型：每 1/fps 秒取一次，只在不透明度 ≥ 0.6 的帧给框。框 = 真值框（0–1）加 ±0.03 的随机偏移；
    下标为 shifted 的样本（从 0 数）额外向右偏 0.08。返回 P2 格式的 boxes 列表。"""
```

实现要求：
- 背景：`np.random.default_rng(0)` 的噪声，`GaussianBlur((0,0), 6)` 后叠一个左暗右亮的渐变，固定不变；每帧再加 ±3 的随机噪声（模拟压缩噪点）。
- 文字：`"99.9"`，`cv2.FONT_HERSHEY_SIMPLEX`，字号 1.6。先画黑色描边（粗 8），再画白字（粗 4）。真值框 = 在全零图上用粗 8 画同样文字后非零像素的外接框。
- 编码：`ffmpeg -f rawvideo -pix_fmt bgr24 -s 640x360 -r 30 -i - -c:v libx264 -pix_fmt yuv420p -g 30 -an <path>`。
- `kind`：
  - `static`：第 60–149 帧可见，位置固定，原点 (220, 200)。
  - `fade`：同上，60–68 帧不透明度从 0.1 线性升到 0.9，141–149 帧从 0.9 降到 0.1，中间为 1。
  - `move`：60–149 帧，原点 x 从 100 匀速到 400。
  - `flash`：只有第 90、91 帧。
  - `gap`：30–60 帧和 105–150 帧可见，中间不可见。
- 「真值可见」= 不透明度 ≥ 0.25。

## 8. 测试 `tests/test_mask_track.py`

`pytest.importorskip("cv2")`；需要编码的测试在 `has_encoder("libx264")` 为 False 时 skip。

覆盖检查帮助函数（写在测试文件里）：对每个真值可见的帧 k，找 `start_sec ≤ frame_times[k] < end_sec` 的分段，断言存在，且分段框（换成像素，左上 floor、右下 ceil）完全包含真值框。

| 测试名 | 断言 |
| --- | --- |
| `test_refine_box_tightens_a_shifted_model_box` | `render_frame(90, "static")` 灰度图，模型框 = 真值框右移 0.08 × 640：返回 `ok=True`；收紧框按 §6.4 的规则外扩（每边 `max(PAD_RATIO × 尺寸, PAD_MIN_PX)`）后包含真值框；未外扩的收紧框面积在真值框的 0.8–2 倍之间。另外对右移 0.08、左移 0.08、斜移 (20, 12) px 三种偏移各测一次 |
| `test_refine_box_gives_up_on_a_flat_image` | 纯灰图：`ok=False`，原样返回 |
| `test_compress_keeps_still_frames_in_one_piece` | 10 帧同一框 → 1 段 |
| `test_compress_splits_on_a_jump` | 第 5 帧起框右移 10 px，tolerance 3 → 2 段 |
| `test_compress_union_covers_jitter` | 每帧 ±2 px 抖动，tolerance 3 → 1 段，并集包含每一帧 |
| `test_compress_stays_under_the_piece_limit` | 1000 帧每帧右移 1 px → 最终段数 ≤ 300，每一帧都被所在段包含 |
| `test_track_covers_static_text_on_every_frame` | `static`，样本 1 FPS 且第 1 个样本偏 0.08：`method == "tracked"`，覆盖检查通过 |
| `test_track_is_tight_in_time` | `static`：第一段起点对应帧号 ≥ 60 − EDGE_FRAMES − 1，最后一段终点对应帧号 ≤ 150 + EDGE_FRAMES + 1 |
| `test_track_covers_fading_text` | `fade`：覆盖检查通过 |
| `test_track_follows_moving_text` | `move`：覆盖检查通过；所有分段框面积的最大值 ≤ 真值框面积 4 倍（说明是跟着走，而不是一个大框盖全程） |
| `test_track_covers_a_two_frame_flash` | `flash`，样本只有 t = 3.0 一个：覆盖第 90、91 帧，且总时长 ≤ (2 + 2×EDGE_FRAMES + 1) / 30 秒 |
| `test_track_breaks_when_the_text_is_gone_for_a_while` | `gap`，样本 t = 1, 2, 4, 5：覆盖检查通过，且没有分段覆盖 t = 2.6–3.3 |
| `test_margin_extends_both_ends` | `static`，`margin_sec=0.2`：起点比 margin 0 时早约 6 帧，终点晚约 6 帧（±1 帧） |
| `test_track_falls_back_without_opencv` | monkeypatch `mask_track._cv_available` 返回 False：`method == "model_only"`，覆盖 `[第一个样本 t − 1, 最后一个样本 t + 1]` |
| `test_model_only_pieces_do_not_overlap` | 直接调 `model_only_track`，3 个样本：分段按时间排序且不重叠 |
| `test_no_boxes_gives_no_track` | `finding.boxes = None` → `None` |
| `test_rotation_swaps_the_display_size` | monkeypatch `ffmpeg._run` 返回带 `side_data_list: [{"rotation": -90}]` 的 1920×1080 流：`rotation == 270`，`display_width == 1080` |

`_cv_available()` 是模块里的一个小函数（`try import cv2, numpy`），`build_track` 第 3 步用它判断，方便测试替换。
