# P1c：剪辑规划、帧对齐渲染、接入 manager

先读 `README.md`、`P1a`、`P1b`。本步把整句剪辑接进现有的「生成剪辑方案 → 改 → 渲染」流程。画面命中从这一步起**不再产生删除段**（遮挡在 P2–P4 做）。

## 改动清单

- [ ] `app/core/ffmpeg.py`：`VideoProbe` 加 `start_time`；新增 `probe_frame_times`
- [ ] `app/core/editor.py`：新增 `PlannedCut`、`plan_speech_cuts`、`snap_seconds`；重写 `_filter_graph`、`render_clean_video`、`_render`；删除旧口播/画面规划代码（见下）
- [ ] `app/schemas.py`：`CutSpan` 加 3 个可选字段
- [ ] `app/services/manager.py`：`_load_edit_plan`、`_plan_payload`、`JobState.to_public` 里的 cuts、`plan_edit`、`save_cuts`、`render_edit`
- [ ] `tests/speech_audio.py`：加 `make_sentence`（从 `tests/test_sentences.py` 挪过来，两边共用）和 `write_wav`、`make_speech_video`
- [ ] 新增 `tests/test_speech_cut.py`
- [ ] `tests/test_core.py`、`tests/test_api.py`：按「旧测试怎么改」修改

## 1. `app/core/ffmpeg.py`

1. `VideoProbe.__init__` 末尾加参数 `start_time: float = 0.0` 并保存。`probe_video` 里从 `payload["format"]["start_time"]` 读，读不到或不是数字就 0.0。**不要改其他字段的解析。**
2. 新增：

```python
async def probe_frame_times(path: Path) -> list[float]:
    """视频每一帧的开始时间，相对片头（已减去 start_time），升序去重。失败返回空列表。"""
```

实现：`ffprobe -v error -select_streams v:0 -show_entries packet=pts_time -of csv=p=0 <path>`，走 `_run(cmd)`。逐行 `float()`，跳过 `N/A` 和空行；减去 `probe_video(path).start_time`（调用方已有 probe 时可以传进来：签名改成 `probe_frame_times(path, start_time: float = 0.0)`，由调用方传）；排序；相邻差 < 1e-4 的去重；全部 `round(x, 6)`。返回码非 0 或一个数都没有时返回 `[]`，记一条 warning。

## 2. `app/core/editor.py`

### 2.1 删除

删掉这些（连同只被它们用到的 import）：`_SPEECH_TAIL`、`_SPEECH_LEAD`、`_ONSET_GUARD`、`_GAP_TRUST`、`_SILENCE_LOOKAHEAD`、`_SHORT_SILENCE`、`_SILENCE_START`、`_SILENCE_END`、`plan_cuts`、`draft_cuts`、`_planned_cuts`、`_picture_window`、`_speech_window`、`_speech_end`、`_pause_after`、`_parse_silences`、`detect_silences`。

保留不动：`EditorError`、`_MIN_CUT`、`_MAX_CUTS`、`merge_intervals`、`keeps_for`、`normalize_cuts`、`cuttable_findings`。

### 2.2 新增规划

```python
@dataclass
class PlannedCut:
    start_sec: float
    end_sec: float
    method_start: str
    method_end: str
    unit_text: str


def plan_speech_cuts(
    duration: float,
    findings: list[Finding],
    units: list[SpeechUnit],
    envelope: Envelope | None,
    frame_times: list[float],
) -> list[PlannedCut]:
```

算法（照做）：

1. `speech = [f for f in cuttable_findings(findings) if f.source == "口播"]`。画面命中、解析失败行一律忽略。
2. 对每条 `speech`：`hit = units_for_finding(f, units) if units else []`。有结果就把这些单元按 `unit.index` 放进 `chosen: dict[int, SpeechUnit]`；没有结果就把 `fallback_unit(f)` 放进 `extra` 列表。
3. `chosen` 按 index 升序分组：index 连续的放一组（相邻两句都要删，就连中间的停顿一起删）。`extra` 每个单独一组。
4. 每组：`a = start_boundary(envelope, first.start_sec, first.prev_end)`，`b = end_boundary(envelope, last.end_sec, last.next_start, duration)`；`start = snap_to_frame(a, frame_times)`，`end = snap_to_frame(b, frame_times)`；夹到 `[0, duration]`。
5. 若 `end - start < _MIN_CUT`：`start, end = first.start_sec, last.end_sec`，两个 method 都记 `"timestamp"`。
6. `unit_text = "".join(u.text for u in group)`，截到 200 字。
7. 全部按 start 排序，重叠（`start <= prev.end_sec + 1e-3`）的合并：`end_sec = max`，`method_end` 取后一个，`unit_text` 拼接。秒数 `round(x, 3)`。
8. 删除段数超过 `_MAX_CUTS` 时 `raise EditorError("删除段不能超过 200 条")`。

```python
def snap_seconds(sec: float, frame_times: list[float], duration: float) -> float:
    """手改的秒数吸附到最近的帧起点。0 和片尾保持原样。frame_times 为空时原样返回。"""
```

### 2.3 渲染

`render_clean_video(source, output, keeps, probe, frame_times)`：签名多一个 `frame_times: list[float]`，`_render` 同样透传。降级逻辑（音轨失败退回只有画面）不变。

`_filter_graph(keeps, has_audio, *, start_time, frame_times, duration)` 改成：

- 先把每个保留段的两端过一遍 `snap_seconds`（0 和 duration 不动）。
- `half = 0.5 * 中位帧间隔`（`frame_times` 少于 2 个时用 `0.5 / 30`）。
- 视频：`trim=start={S + start_time - half:.6f}:end={E + start_time - half:.6f}`。S 为 0 时省略 `start=`；E 为 duration 时省略 `end=`。用半帧偏移是为了让浮点误差不会把边界帧多取或少取一帧。
- 音频：`atrim=start={S + start_time:.6f}:end={E + start_time:.6f},asetpts=PTS-STARTPTS`；S > 0 时再接 `afade=t=in:st=0:d=0.008`；E < duration 时接 `afade=t=out:st={E - S - 0.008:.6f}:d=0.008`。
- concat 部分和现在一样。

## 3. `app/schemas.py`

```python
class CutSpan(BaseModel):
    start_sec: float = Field(ge=0)
    end_sec: float = Field(ge=0)
    method_start: str = ""
    method_end: str = ""
    unit_text: str = Field(default="", max_length=400)
```

## 4. `app/services/manager.py`

### 4.1 剪辑方案 JSON

```json
{"padding_sec": 0.2, "rendered": false,
 "cuts": [{"start_sec": 12.367, "end_sec": 15.033, "method_start": "silence", "method_end": "valley", "unit_text": "今天到手价九十九元。"}]}
```

- `_load_edit_plan`：每条 cut 额外读 `method_start`、`method_end`、`unit_text`（不是字符串就当 `""`）。其余逻辑不变。P4 会再加 `masks`，这一步不要加。
- `_plan_payload(padding_sec, cuts: list[dict], *, rendered)`：`cuts` 改成直接收 dict 列表（字段同上）。新增帮助函数：

```python
def _cut_dict(start: float, end: float, method_start: str = "manual", method_end: str = "manual", unit_text: str = "") -> dict:
```

- `JobState.to_public` 里构造 `CutSpan` 时带上这 3 个字段（缺就 `""`）。

### 4.2 `plan_edit(job_id, padding_sec)`

替换函数体为：

```python
state, source = await self._editable(job_id)
usable = cuttable_findings(state.findings)
if not usable:
    raise RuntimeError("没有命中区间，无需剪辑")
probe = await probe_video(source)
duration = probe.duration or state.duration_sec or 0
frame_times = await probe_frame_times(source, probe.start_time)
units = build_units(load_sentences(state.speech_transcript))
has_speech = any(item.source == "口播" for item in usable)
envelope = await load_envelope(source) if (has_speech and probe.has_audio) else None
planned = plan_speech_cuts(duration, usable, units, envelope, frame_times)
await self.ensure_strip(job_id, source)
cuts = [_cut_dict(c.start_sec, c.end_sec, c.method_start, c.method_end, c.unit_text) for c in planned]
state.edit_plan = _plan_payload(padding_sec, cuts, rendered=False)
```

`message`：
- `planned` 为空：`"没有口播命中。画面命中不再剪掉，可以在时间轴上手动添加删除段。"`
- `keeps_for(duration, [(c.start_sec, c.end_sec) for c in planned])` 为空：沿用现在那句「删除段盖住了整段视频……」。
- 否则：`f"已生成剪辑方案，共 {len(planned)} 段待删除"`。**不要**在这条里写「整句」两个字（现有测试会检查）。

其余（`touch`、`upsert_job`、`_publish`、返回）照旧。

### 4.3 `save_cuts`

`normalize_cuts` 之后，对每段在旧方案 `state.edit_plan["cuts"]` 里找起止都相差 ≤ 0.001 秒的那条：找到就沿用它的 `method_start`/`method_end`/`unit_text`；找不到就是用户改过的，用 `_cut_dict(start, end)`（`manual`）。

### 4.4 `render_edit`

在 `normalize_cuts` 之后：`frame_times = await probe_frame_times(source, probe.start_time)`，传给 `render_clean_video(source, output, keeps, probe, frame_times)`。保存方案时保留每段的 method 字段（同 4.3 的匹配方式）。

### 4.5 import

`from app.core.editor import cuttable_findings, keeps_for, normalize_cuts, plan_speech_cuts, render_clean_video`，再加 `build_units`、`load_envelope`、`probe_frame_times`、`load_sentences`（如果已经 import 就不要重复）。

## 5. 旧测试怎么改

`tests/test_core.py`：
- 删除这 8 个测试：`test_plan_cuts_removes_hit_range_with_padding`、`test_speech_cut_follows_the_quoted_words_and_one_character_of_tail`、`test_picture_padding_does_not_stretch_the_spoken_quote`、`test_speech_cut_follows_the_pause_when_timestamps_overlap_one_character`、`test_speech_cut_crosses_a_touching_timestamp_by_about_one_character`、`test_speech_plan_uses_the_quoted_span_when_the_sentence_covers_the_video`、`test_draft_cuts_returns_a_plan_when_the_quote_covers_the_video`、`test_parse_silences_pairs_start_and_end`。
- `test_failed_frames_stay_in_the_export_and_out_of_the_cut`：把 `plan_cuts(...)` 那 3 行换成 `assert plan_speech_cuts(10, findings, [], None, []) == []`。
- 第 16 行 import 改成 `from app.core.editor import EditorError, normalize_cuts, plan_speech_cuts`。
- 3 个 `test_normalize_cuts_*` 和 `test_normalize_cuts_rejects_*` 不动。

`tests/test_api.py`（约 247–290 行那段剪辑流程）：
- `planned` 仍断言 200 和 `has_edit_plan is True`；把 `assert planned.json()["cuts"]` 改成 `assert planned.json()["cuts"] == []` 和 `assert "没有口播命中" in planned.json()["message"]`。（模拟识别只有画面命中。）
- 两处 `== [{"start_sec": 0.4, "end_sec": 1.0}]` 改为只比较起止：`[(c["start_sec"], c["end_sec"]) for c in ...] == [(0.4, 1.0)]`，并断言 `method_start == "manual"`。
- 最后的 `client.post(".../cut", ...)` 改为断言 400，且 `"没有要删除的区间"` 在返回里。

## 6. 新测试 `tests/test_speech_cut.py`

纯函数部分（不需要 ffmpeg）：用 `make_sentence` 造 3 句：`"大家好欢迎来到直播间。"`（0 起）、`"今天到手价九十九元。"`（3.0 起）、`"喜欢的点个关注。"`（6.0 起）。纯函数测试一律 `duration=10`。

| 测试名 | 断言 |
| --- | --- |
| `test_plan_removes_the_whole_sentence` | 命中「九十九元」（时间取那 4 个字的词时间），`env=None`、`frame_times=[]`：1 段；起点 = 第 1 句终点和第 2 句起点的中点，终点 = 第 2 句终点和第 3 句起点的中点；两个 method 都是 `timestamp`；`unit_text == "今天到手价九十九元。"` |
| `test_picture_findings_are_not_cut` | 只有 `来源=画面` 的命中：返回 `[]` |
| `test_manual_review_rows_are_not_cut` | 只有解析失败行：返回 `[]` |
| `test_adjacent_sentences_become_one_cut` | 第 2、3 句都有命中：`duration=10`：1 段，起点 2.5，终点 = 第 3 句终点 + 0.05（没有下一句、`env=None` 时的规则） |
| `test_two_findings_in_one_sentence_give_one_cut` | 第 2 句里两条命中：1 段 |
| `test_quote_across_a_full_stop_cuts_both_sentences` | 命中时间跨第 1 句末字和第 2 句首字：1 段，覆盖第 1、2 句 |
| `test_old_jobs_without_transcript_use_the_saved_sentence` | `units=[]`，命中带 `sentence_start=3.0, sentence_end=5.0, next_start=6.0`：1 段覆盖 3.0–5.0 |
| `test_manual_seconds_snap_to_the_nearest_frame` | `snap_seconds(1.01, [i/30 for i in range(90)], 3.0) == 1.0`；0 和 3.0 原样 |

渲染部分（`has_encoder("libx264")` 为 False 时 skip）。`make_speech_video(path, layout, music=True)`：用 `synth_speech` 写 wav，再用 ffmpeg 和 `color=c=gray:s=320x240:r=30` 合成 mp4（libx264 + aac）。转写由测试按真值造：每句文字 `"啊" * 音节数 + "。"`，每个音节一个词，时间按 0.18 秒排。

| 测试名 | 断言 |
| --- | --- |
| `test_rendered_audio_keeps_the_neighbours_whole` | layout `[gap 1, say 6, gap 0.15, say 5, gap 0.15, say 6, gap 1]`，删第 2 句。渲染后把输出音轨解成 16 kHz PCM，用 `envelope_from_pcm` + 该包络的 threshold 找高于门限的连续段：恰好 2 段，时长分别等于第 1、3 句真值时长 ±0.03 秒 |
| `test_rendered_frame_count_matches_the_plan` | 同上视频，ffprobe `-count_frames` 输出帧数 == 原片 `frame_times` 里落在保留段内的帧数（完全相等） |
| `test_rendered_audio_and_video_stay_in_sync` | layout 有 5 句可删的句子全删（中间穿插保留句），输出音轨和视频轨时长相差 < 0.05 秒 |

## 7. 完成后自查

- `grep -n "_SPEECH_TAIL\|detect_silences\|plan_cuts\|draft_cuts" -r app tests` 没有结果。
- `python3 -m pytest -q` 全绿。
- 本步**不碰前端**。
