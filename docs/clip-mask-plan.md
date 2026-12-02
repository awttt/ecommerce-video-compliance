# 口播整句剪辑 + 画面打码遮挡：实现计划

> 给实现方（Grok）的说明。先读仓库根目录的 `agent.md`，里面的约定除本文明确改动的部分外全部保留。
> 分支：`evc-clip`。每个阶段单独一个 PR，阶段内先写测试再改代码。

## 0. 目标与已定的决策

| 项 | 决定 |
| --- | --- |
| 口播命中 | 剪掉包含违规原文的**一整句**。句子按 `。！？!?；;` 切分，可以跨越腾讯云的分段。 |
| 画面命中 | **只遮挡，不剪**。现在画面命中会被整段剪掉，这个行为取消。 |
| 遮挡位置来源 | 画面模型返回坐标框；本地 OCR 建整片文字索引，按文本匹配轨道并用逐帧文字框遮挡。OCR 不可用时退回 OpenCV 收紧和模板跟踪。 |
| 遮挡样式 | 马赛克、高斯模糊、贴纸（内置几张 + 用户上传 PNG）。界面上可全局选，也可逐条改。 |
| 精度要求 | 口播：删掉的部分不留本句的任何一个音节，保留的部分不丢上一句/下一句的任何一个音节。画面：每一帧都盖住违规文字，时间上宁可多盖 1–2 帧，不能少盖 1 帧。 |

### 0.1 现有实现为什么有误差（实现时要逐条消掉）

1. `app/core/editor.py::_speech_window` 只切被引用的几个字，再靠 `_SPEECH_TAIL = 0.26` 秒这种固定常数补句尾。固定常数在语速不同、字时间戳偏移时必然切进邻句或留下尾巴。
2. 腾讯云词级时间戳本身有 50–150 ms 的偏差，现在直接拿时间戳当切点。
3. `detect_silences` 用固定 `-32dB` 门限。电商视频大多带背景音乐，句间根本到不了 -32dB，于是静音探测失效，退回固定常数。
4. `_filter_graph` 里视频 `trim` 实际按帧取整，音频 `atrim` 按采样点切，两者切点不一致。保留段一多，音画会累积错位，听起来像「带了上一句的尾巴」。
5. 画面命中的时间是抽帧区间（0.5–2 FPS），起止误差最大可达 2 秒；也没有任何位置信息，只能整段剪。

---

## 1. 阶段划分

| 阶段 | 内容 | 可独立合并 |
| --- | --- | --- |
| P0 | 测试素材生成器、坐标约定标定脚本 | 是 |
| P1 | 口播整句切分 + 声学边界 + 帧对齐渲染 | 是 |
| P2 | 画面模型返回坐标框，解析、聚合、落库 | 是 |
| P3 | 本地收紧框、补精确起止帧、跟踪移动，生成遮挡轨迹 | 是 |
| P4 | 遮挡 + 剪辑一次渲染 | 是 |
| P5 | 前端：遮挡预览、手动调整框、样式和贴纸 | 是 |
| P6 | 更新 `agent.md`、`README.md` | 跟 P5 一起 |

---

## 2. P0：测试素材和标定

### 2.1 合成测试视频（`tests/media.py` 扩展）

每个素材都带**真值**（ground truth），测试按真值断言，不靠肉眼。

- **口播素材**：在 macOS 开发机上用 `say -v Tingting` 分别生成 4–6 句中文短句 wav（其中一句含「到手价九十九元」），用 numpy 拼接，句间插入已知长度的停顿：0.08 s、0.15 s、0.4 s、0（紧贴）各至少一处。再叠一条 -18 dB 的背景音乐（几段正弦和弦 + 粉噪声即可），模拟带货视频。真值 = 每句在拼接后的起止采样点。生成好的 wav 和真值 JSON 提交到 `tests/fixtures/speech/`，CI（Windows）不依赖 `say`。
- **画面素材**：用 ffmpeg `drawtext` 在 30 FPS 视频上画「¥99」，三种情况：
  1. 静止，硬切出现，第 97 帧到第 164 帧；
  2. 0.3 s 淡入淡出；
  3. 从左向右匀速平移 200 px。
  另加一个 1–2 帧的闪字。真值 = 每帧的文字外接框（用 PIL 按同字体同字号算，或把同一 drawtext 画到纯黑底上再取非零像素外接框）。
- 测试里的「画面模型」用 mock，返回真值框加 ±5% 随机偏移、偶尔整框偏 8%，用来测本地收紧是否把误差收回来。

### 2.2 坐标约定标定脚本 `scripts/calibrate_bbox.py`

三个画面模型（`glm-5.3-flash` / `deepseek-flash` / `qwen3.8-flash`）返回坐标的约定可能不同：0–1000 归一化、0–1 小数、或者送入图片的像素坐标。**不要猜**，写脚本实测：

1. 生成 5 张已知文字位置的图（不同长宽比：16:9、9:16、1:1；文字在四角和中间）。
2. 按真实请求路径（`app/core/deepseek.py`，包括低细节压到 640 的缩放）发给每个模型，提示词用 P2 的新格式。
3. 对比返回值与真值，输出每个模型的约定和平均误差（IoU、像素偏差）。
4. 结论写进 `app/core/bbox.py` 的 `BBOX_CONVENTION = {"glm-5.3-flash": "norm1000", ...}`，并在 PR 描述里贴标定结果。

这个脚本要真实密钥，由用户在本机跑（`! python3 scripts/calibrate_bbox.py`）。脚本不打印密钥，不写日志。标定结果出来之前，P2 先按 0–1000 实现，加一层启发式兜底（见 4.2）。

---

## 3. P1：口播整句剪辑

### 3.1 句子单元（新文件 `app/core/sentences.py`）

剪辑用的「句子」在剪辑规划时从任务已保存的转写 `speech_transcript_json`（`load_sentences`）现算，不改识别流程，旧任务也能用。

```python
@dataclass
class SpeechUnit:
    text: str
    start_sec: float          # 第一个字的起点（词级时间）
    end_sec: float            # 最后一个字的终点
    prev_end: float | None    # 上一单元最后一个字的终点
    next_start: float | None  # 下一单元第一个字的起点
    words: list[SpeechWord]
```

`build_units(sentences) -> list[SpeechUnit]`：

1. **文字和词对齐**：腾讯云 `FinalSentence` 带标点，`Words` 不一定带。按 `parsing.tighten_span` 同样的做法，把句子文本里每个非标点字符映射到所在的 word 下标，标点挂到它前面那个 word 后面。
2. **在腾讯云分段内部按终止标点切**：`。！？!?；;`。`……` 和 `…` 也算终止。逗号、顿号、冒号不切。
3. **跨分段合并**：一个腾讯云分段结尾**没有**终止标点（以逗号结尾或没有标点），并且与下一分段的间隔 < 0.6 s，就把两段接成同一句。合并后的句子超过 20 s，停止合并，退回按腾讯云分段（防止整段视频被当成一句）。
4. 没有词级时间的分段（`_from_brackets` 格式）不能内部再切，整段作为一个单元，起止用分段的 `start_sec`/`end_sec`。
5. 填 `prev_end` / `next_start`。

`units_for_finding(finding, units) -> list[SpeechUnit]`：按时间重叠找出口播命中所在的单元（`finding.start_sec`–`end_sec` 与单元有重叠；再用 `locate_quote` 校验原文在单元文本里）。原文跨了两个单元（例如跨过句号）时，返回两个。找不到转写（旧任务没存转写）时，退回 `finding.sentence_start`–`sentence_end`。

### 3.2 声学边界（新文件 `app/core/speech_bounds.py`）

时间戳只用来圈定搜索范围，**真正的切点在音频上找**。

**能量包络**：用 ffmpeg 把原视频音轨解成 16 kHz 单声道 s16le 走管道（参考 `ffmpeg.py::_iter_gray_frames` 的读管道写法），先过 `highpass=f=200,lowpass=f=3800` 压低背景音乐低频，再用 numpy 算 10 ms 一帧的 RMS（dB）。同一任务在规划时算一次，缓存在 `data/audio/{job_id}/envelope.npy`，渲染完删掉。没有 numpy 时退回现在的 `detect_silences`（改成自适应门限，见下）。

**自适应门限**：`floor = 全片 RMS 的第 10 百分位`，`speech = 第 90 百分位`，静音门限 `thr = floor + 0.35 * (speech - floor)`。不要写死 -32dB。

**找切点**（对每个要删的单元，起点和终点各做一次）：

- 起点搜索窗：`[prev_end - 0.05, start_sec + 0.10]`（没有上一句时 `[start_sec - 0.6, start_sec + 0.10]`）。终点搜索窗：`[end_sec - 0.10, next_start + 0.05]`（没有下一句时 `[end_sec - 0.10, end_sec + 0.6]`）。两边各放宽 50–100 ms，是因为词时间戳会偏。
- 在窗内找**最长的连续低于 `thr` 的段**（长度 ≥ 30 ms）。
  - 找到：起点切在 `min(静音段起点 + 0.08, 静音段中点)`，终点切在 `max(静音段终点 - 0.08, 静音段中点)`。效果是拼接后两句之间留下大约 0.16 s 的自然停顿。
  - 找不到（两句紧贴、或音乐太响）：取窗内平滑后 RMS 的**最低点**，方法记为 `valley`。
  - 包络不可用：退回词时间戳 `prev_end` 与 `start_sec` 的中点，方法记为 `timestamp`。
- 每个切点记下 `method ∈ {silence, valley, timestamp}`，写进剪辑方案，界面对 `valley`/`timestamp` 显示「边界需确认」。
- **不变式**（写成断言和测试）：起点切点 ≥ `prev_end - 0.05`，终点切点 ≤ `next_start + 0.05`；删除段必须覆盖 `[start_sec, end_sec]`。不满足就收回到窗内并记 `timestamp`。

相邻两句都要删时，合并成一个删除段，中间的停顿一起删掉。

### 3.3 帧对齐（`app/core/editor.py`）

音画切点必须是同一个时间，而且是视频帧的边界：

1. 用 `ffprobe -select_streams v:0 -show_entries packet=pts_time -of csv=p=0` 取全部帧的 pts（比 `-show_frames` 快），排序。可变帧率也适用。
2. 每个切点吸附到最近的帧边界，但吸附后仍要满足 3.2 的不变式；不满足就往不变式允许的方向取下一个帧边界。
3. `_filter_graph` 里视频和音频用**同一组已吸附的秒数**，音频 `atrim` 用 `start_sample`/`end_sample`（秒数 × 采样率取整），避免浮点再偏一次。
4. 每个保留段的音频两端加 8 ms `afade`（in/out），消除拼接处的爆音，不改变时长。

### 3.4 改动清单

- `editor.py`：`_planned_cuts` 只处理口播命中；画面命中不再产生删除段。删掉 `_SPEECH_TAIL`、`_SPEECH_LEAD`、`_pause_after` 这套句尾补偿逻辑，换成 3.1–3.3。`plan_cuts` / `draft_cuts` 增加参数 `units`、`envelope`、`frame_pts`，返回的每段带 `method_start` / `method_end`。
- `manager.plan_edit`：读取转写 → `build_units`；算包络；取帧 pts；调用新规划。`_plan_payload` 的 `cuts` 每项增加 `method_start`、`method_end`、`unit_text`（被删的整句文字，界面展示用）。旧方案没有这些字段时按 `timestamp` 处理。
- `normalize_cuts`（用户手改）保持不变：手改的秒数是绝对时间，只做帧吸附，不再做声学调整。
- 画面边距 `padding_sec` 不再影响剪辑。接口字段保留（兼容），P5 里把界面上的「边距」改成遮挡的时间余量。

### 3.5 测试（`tests/test_speech_cut.py`）

用 2.1 的口播素材：

- 每种停顿长度（0.08 / 0.15 / 0.4 / 0）下，删除段起点落在真值的上一句结束和本句开始之间，终点落在本句结束和下一句开始之间。紧贴的情况允许误差 ±15 ms。
- 词时间戳整体偏移 +120 ms、-120 ms 时，结论不变（测试里人为给转写加偏移）。
- 带背景音乐时仍找到 `silence` 或 `valley`，不能退回 `timestamp`。
- 渲染后的音频：被删句子的能量完全不在输出里（在输出对应拼接点 ±50 ms 内做能量比对）；邻句首字、末字的能量完整保留。
- 原文跨句号时两句都删；逗号分句不单独删；句子超过 20 s 时退回腾讯云分段。
- 5 个保留段拼接后，用 ffprobe 比较输出音轨和视频轨时长，差值 < 1 帧。
- 没有转写的旧任务仍能出方案（退回 `sentence_start`/`sentence_end`）。

---

## 4. P2：画面模型返回坐标框

### 4.1 提示词（`app/core/prompts.py`）

`SYSTEM_PROMPT` 的输出格式每条加一个 `框` 字段，例：

```json
{"items":[{"类别":"价格","原文":"¥199","位置":"画面右下角价格贴纸","框":[712,815,948,902],"置信度":"确定","判定理由":"...","备注":""}]}
```

说明写清：`框` 是 `[左, 上, 右, 下]`，按整张图的宽高归一化到 0–1000，框住这段原文的全部笔画，不要框住整张贴纸或整个商品。同一段原文在画面里出现两处，就分成两条。禁推测相关的规则不动。

### 4.2 解析（新文件 `app/core/bbox.py` + `parsing.parse_frame_result`）

- `normalize_box(raw, model, image_w, image_h) -> tuple[float,float,float,float] | None`：输出 0–1 小数的 `(x, y, w, h)`，相对**完整原始帧**。
  - 约定按 `BBOX_CONVENTION[model]`；没有标定时启发式：四个数都 ≤ 1 当小数；都 ≤ 1000 当 0–1000；否则当送入图片的像素坐标。
  - 左右、上下颠倒就交换；夹到 0–1；面积 < 0.01% 或 > 60% 的丢掉框（命中本身保留，只是没有框）。
  - **闪帧放大的帧**（`motion.magnify_flash`，送出的是裁切放大图）要用该帧的 `crop` 分数把坐标映射回整帧。`Frame` 上需要带 `crop`，追一下 `ffmpeg.py` 里 `span.crop` 到识别请求这条路径，把它传下来。
- `RawHit` 加 `box: tuple[float, float, float, float] | None = None` 和 `frame_sec: float | None`（这一帧的抽帧时刻）。缺框不丢命中。

### 4.3 聚合（`app/core/aggregate.py`）

- 画面命中的合并键仍是类别 + 来源 + 原文，但同一时间段里**位置不同**的两处同样文字（例如左右两张「¥99」贴纸）要拆成两条：同一键下按框 IoU < 0.2 分簇，每簇一个 `Finding`。没有框的命中按现在的逻辑合并。
- `Finding` 加 `boxes: list[dict] | None = None`，每项 `{"t": 抽帧时刻, "x","y","w","h"}`。只给遮挡用，**不进导出**，`export_dict` 不动（8 列不变）。
- `app/db.py`：`findings` 表 `_ensure_columns` 加 `boxes_json TEXT`。`replace_findings` 和读取处带上。
- `retry-frames` 和已有画面命中合并时，框一起合并。

### 4.4 测试

- 三种坐标约定、颠倒、越界、闪帧裁切映射回整帧。
- 两处相同价格拆成两条；无框命中合并行为与现在一致（现有 `test_core.py` 聚合测试全部不改仍通过）。
- 导出 JSON/xlsx 不出现框字段。

---

## 5. P3：遮挡轨迹（新文件 `app/core/mask_track.py`）

输入：一条带 `boxes` 的画面 `Finding`、原视频、帧 pts 列表、抽帧 FPS。输出：

```python
@dataclass
class MaskPiece:
    start_sec: float   # 吸附到帧边界
    end_sec: float
    x: float; y: float; w: float; h: float   # 0–1，相对整帧
@dataclass
class MaskTrack:
    finding_key: str
    pieces: list[MaskPiece]
    method: str        # "tracked" | "model_only"
```

### 5.1 空间收紧（每个抽帧样本做一次）

模型框偏差可能有几十像素，本地在原分辨率帧上收紧：

1. 以模型框为中心向四周各扩 50%（至少 40 px）作为搜索区，抽出该时刻的原分辨率帧（`ffmpeg -ss` 精确定位 + 单帧）。
2. 搜索区内找文字笔画：灰度 → `morphologyEx` 黑帽和顶帽各一次取较大者 → Sobel 横向梯度 → Otsu 二值 → 横向闭运算把字连成行 → 连通域。保留与模型框有重叠、高度在模型框高度 0.4–2.5 倍之间的连通域，取并集外接框。
3. 合理性检查：收紧框面积在模型框的 0.3–3 倍之间，且中心距离不超过模型框对角线的 50%，才采用；否则用模型框，并把外扩余量加大到 15%。
4. 最终框每边外扩 `max(6% 框尺寸, 4 px)`，宁可多盖。

### 5.2 时间边界和跟踪（逐帧）

抽帧只告诉我们「第 t1、t2……时刻能看到」，要补成「第几帧到第几帧」：

1. 以收紧后的框在某个正样本帧里裁出模板（灰度，必要时缩到高 ≤ 48 px 加速）。
2. 用 ffmpeg 只解码需要的时间段（命中起点前一个抽帧间隔到终点后一个抽帧间隔），灰度、按搜索区裁切后走管道，逐帧 `cv2.matchTemplate(TM_CCOEFF_NORMED)`，搜索范围是上一帧位置 ±(框宽的 30%)，得到每帧的位置和得分。
3. **出现帧**：从第一个正样本往前找，得分持续 ≥ 0.45 的最早一帧。**消失帧**：往后找得分持续 ≥ 0.45 的最晚一帧。淡入淡出时得分会慢慢变低，门限故意放低，再各外扩 2 帧。
4. 中间某一帧得分掉到 0.45 以下（被手或商品挡住），沿用上一帧位置继续盖，不断开。连续 > 0.5 s 低于门限且之后的抽帧样本也没再看到，才断成两段。
5. **压缩成分段**：位置变化 ≤ 3 px 的连续帧合成一段，段内的框取所有帧框的并集，保证移动中每一帧都被盖住。分段数上限 300，超了就把容差放大到 6 px、12 px 重新压缩。
6. 闪帧（只有 1–2 帧）：直接用该帧和前后各 1 帧。
7. 没有 numpy/opencv，或框缺失：`method = "model_only"`，时间用抽帧区间前后各扩一个抽帧间隔，框用模型框 + 15% 余量。界面标「位置未校准」。

### 5.3 测试（用 2.1 画面素材 + mock 偏移框）

- 静止、淡入淡出、平移、闪字四种：**每一帧**真值框都被遮挡框完全包含（逐帧断言）。
- 时间：遮挡起点 ≤ 真值第一帧，且多盖不超过 3 帧；终点同理。
- 模型框偏 8% 时，收紧后仍完全覆盖，且面积不超过真值框 2 倍。
- 两处同样文字生成两条独立轨迹。

---

## 6. P4：遮挡 + 剪辑一次渲染（`app/core/editor.py`）

### 6.1 剪辑方案结构（`edit_plan`，向后兼容）

```json
{
  "padding_sec": 0.2,
  "rendered": false,
  "cuts":  [{"start_sec": 12.367, "end_sec": 15.033, "method_start": "silence", "method_end": "valley", "unit_text": "今天到手价九十九元。"}],
  "masks": [{"id": "m1", "enabled": true, "manual": false, "style": "mosaic", "sticker": null,
             "text": "¥99", "method": "tracked",
             "pieces": [{"start_sec": 3.200, "end_sec": 5.467, "x": 0.71, "y": 0.81, "w": 0.24, "h": 0.09}]}]
}
```

旧方案没有 `masks` 时当作空列表。`style ∈ {"mosaic", "blur", "sticker"}`。

### 6.2 滤镜图

先在**原始时间轴**上打码，再按保留段切开拼接，这样遮挡时间不用换算：

```
[0:v] → 遮挡链 → [mv]
[mv] split=n → trim 各保留段 → setpts → concat
[0:a] → atrim(按采样点) + afade → concat
```

每个遮挡分段（像素坐标 = 小数 × 视频显示宽高，取偶数，并夹在画面内）：

- 马赛克：`[base]crop=w:h:x:y,scale=max(2\,w/16):max(2\,h/16),scale=w:h:flags=neighbor[p]; [base][p]overlay=x:y:enable='between(t,S,E)'`。块大小取 `max(8 px, 框短边 / 6)`。
- 模糊：`crop` → `gblur=sigma=max(8, 框短边/4)` → `overlay ... enable=...`。用 `gblur`，不要依赖较新版本才有的滤镜。
- 贴纸：贴纸图作为额外输入 `-loop 1 -i sticker.png`，`scale=w:h:force_original_aspect_ratio=increase` 后居中裁到框大小再 `overlay ... enable=...`。

`enable` 的 S、E 取帧中点（第 k 帧 pts 与第 k+1 帧 pts 的中点），避免浮点把边界帧漏掉。

分段很多时滤镜图会很长：超过 120 个 overlay 时，把滤镜图写到临时文件用 `-filter_complex_script`，不要塞命令行（Windows 命令行长度有限）。

渲染前先探测本机 ffmpeg 有没有 `gblur`（`ffmpeg -filters`，参考 `ffmpeg_encoders()` 的写法），没有就模糊退回 `boxblur`。

### 6.3 其他

- 被口播剪掉的时间段里的遮挡分段不用删，切掉的帧自然不在输出里。
- 只有遮挡没有删除段时也要能渲染（现在 `render_edit` 在没有 cuts 时报错，要改）。
- 编码参数和音轨失败退回只有画面的逻辑保持不变。
- 输出仍是 `clean.mp4`。

### 6.4 测试

- 渲染后逐帧解码输出，在遮挡框内与原片同位置比较：遮挡生效的每一帧差异显著，遮挡外的像素差异只来自重编码（PSNR > 35 dB）。
- 遮挡 + 剪辑同时存在时，遮挡在输出里的时间 = 原时间减去之前被删掉的总时长，误差 0 帧。
- 300 个分段时走 `-filter_complex_script`，能出片。

---

## 7. P5：前端

文件：`frontend/src/CutTimeline.tsx`、`VideoPane.tsx`、`App.tsx`、`api.ts`、`types.ts`。

- **遮挡预览**：`VideoPane` 上叠一层绝对定位的 div，按当前播放时间画出所有启用的遮挡框（半透明 + 样式图标）。坐标用视频实际显示区域换算（注意 letterbox 黑边）。
- **手动调整**：暂停时可拖动、缩放选中的框；改动只作用于当前所在分段，或选择「应用到整条」。可以新建手动遮挡（`manual: true`）：在画面上拉框，设定起止时间（默认当前时间 ±1 s）。旧任务没有框的画面命中，在列表里提示「无位置，请手动框选」。
- **遮挡列表**：在时间轴下面列出每条遮挡：原文、时间、样式（马赛克/模糊/贴纸）、启用开关、`model_only` 时显示「位置未校准」。
- **全局样式**：一个下拉选默认样式，贴纸可以选内置图或上传 PNG（≤ 2 MB，存 `data/stickers/`，接口 `POST /api/stickers`，`GET /api/stickers/{id}`）。内置 3 张放在 `app/assets/stickers/`，打包时要加进 `packaging/evc.spec` 的 datas。
- **口播删除段**：选中时展示被删的整句文字 `unit_text`；`method` 不是 `silence` 时显示「边界需确认」，方便用户播放这一段前后听一下。
- 原来的「边距」输入框改名为「遮挡时间余量」，范围 0–0.5 s，只影响遮挡起止外扩，不影响口播。
- 接口：`PUT /api/jobs/{id}/masks` 保存遮挡（服务端校验：坐标夹到 0–1、起止夹到时长、单任务最多 200 条遮挡、每条最多 300 段）。`POST /jobs/{id}/edit/plan` 一次生成 cuts + masks。
- 改完 `cd frontend && npm run build`，确认预览的 `sources[].type` 仍在。

---

## 8. P6：文档

- `agent.md` 的「自动剪辑」一节整段重写：口播按整句、声学边界、帧对齐；画面只遮挡。删掉「初始删除段只用被引用的几个字」「句尾约 0.26 秒」「画面 padding 向两侧扩展」这些旧约定。新增「遮挡」一节，写清坐标约定、轨迹生成、渲染顺序。
- `agent.md`「改哪里」表格加 `sentences.py`、`speech_bounds.py`、`bbox.py`、`mask_track.py`。
- `README.md` 用户说明里补遮挡用法。

---

## 9. 必须遵守的约定（来自 `agent.md`，容易踩）

- 导出固定 8 列，框、方法、整句文字都不进导出。
- `Finding` / `RawHit` 用关键字构造。
- 加列走 `db._ensure_columns`，不删库。
- 界面、错误信息用中文；所有失败（素材坏、ffmpeg 缺滤镜、全片都被删）在任务 `message` 里写清楚，不静默失败。
- 不改画面模型的请求形状（`thinking`、`reasoning_effort`、`max_tokens`、不带 temperature、不带 `detail`），只改提示词文本和解析。
- 测试：`python3 -m pytest -q` 全绿；需要 libx264 的测试在缺编码器时跳过，不要删掉。
- 不提交 `data/`、`.env`、`frontend/dist/`。

## 10. 验收

1. 2.1 的合成素材全部通过 3.5、5.3、6.4 的测试。
2. 用户提供 5–10 条真实带货视频（有背景音乐、语速快、有移动价格贴纸），在真实登录下跑完整流程，逐条人工检查：
   - 每个删除点前后 1 秒反复听，没有本句残音、没有吞掉邻句首尾字；
   - 逐帧拖动每条遮挡的起止帧，确认没有漏帧、没有露出文字。
   结果填一张表（视频、删除段数、`valley/timestamp` 占比、人工发现的问题），附在 P5 的 PR 里。
3. 真实视频里 `valley`/`timestamp` 占比如果超过 30%，回头调 3.2 的门限系数，不要放宽不变式。
