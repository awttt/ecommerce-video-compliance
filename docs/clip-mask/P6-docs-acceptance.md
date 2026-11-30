# P6：文档与验收

## 改动清单

- [ ] `agent.md`
- [ ] `README.md`

## 1. agent.md

1. 「改哪里」表格：
   - 「自动剪辑」一行改成：`app/core/editor.py` 的 `plan_speech_cuts`；句子单元 `app/core/sentences.py`；音频切点 `app/core/speech_bounds.py`；调用在 `manager.plan_edit`。
   - 新增一行「画面遮挡」：坐标 `app/core/bbox.py`，轨迹 `app/core/mask_track.py`，滤镜 `app/core/mask_render.py`，界面 `frontend/src/MaskOverlay.tsx`、`MaskPanel.tsx`。
2. 「一条视频怎么走」第 5、7 步：补一句画面命中带 `boxes`（不进导出、不进 API）；`clean.mp4` 是先遮挡再剪。
3. 「自动剪辑」一节**整段替换**为：
   - 口播按整句删。句子按 `。！？!?；;…` 切，没有终止标点且间隔 < 0.6 秒的腾讯云分段接成一句，单句最长 20 秒。
   - 切点在音频上找：16 kHz、200–3800 Hz、5 ms 一帧的能量，门限按全片 10/90 分位自适应。优先切在句间停顿里（给两边各留约 80 ms），没有停顿取能量谷，没有包络才用时间戳。方法记在每段的 `method_start` / `method_end`。
   - 切点吸附到视频帧起点，音画用同一组秒数，保留段两端各 8 ms 淡入淡出。
   - 画面命中不剪，只遮挡。界面上的「遮挡余量」0–0.5 秒只影响遮挡起止。
   - 手改的删除段是绝对时间，只做帧吸附。
   - 删掉旧的「只切被引用的几个字」「句尾约 0.26 秒」「画面 padding 两侧扩展」「silencedetect」相关描述。
   - 「改完要核对」里那句「不要为了修一个边界把对称边距套回口播……」改成：「不要回到按引用字数加固定句尾的做法；边界问题先看 `method` 是不是 `valley` / `timestamp`，再调 `speech_bounds.py` 的门限，不放宽搜索窗。」
4. 新增「画面遮挡」一节：
   - 画面模型在每条命中返回 `框`（0–1000 千分比），`bbox.py` 统一成相对显示后整帧的 0–1 小数；闪帧放大图按 `Frame.crop` 映射回整帧。
   - 轨迹：模型框附近找笔画收紧 → 模板匹配逐帧跟踪 → 出现/消失帧各多盖 2 帧 → 压成位置不变的分段（段内取并集，最多 300 段）。没有 opencv 或模板太平时退回 `model_only`。
   - 渲染：每条遮挡一个固定大小的块，`crop` + 效果 + `overlay`，位置和 `enable` 用分段表达式；先遮挡、再按保留段 `trim` / `concat`。滤镜图写文件传给 ffmpeg（老版本 `-filter_complex_script`，7.0 以后 `-/filter_complex`）。
   - 贴纸：内置三种纯色块；上传 PNG ≤ 2 MB，存 `data/stickers/{sha1}.png`，贴纸下面垫马赛克。
   - 接口：`GET/PUT /jobs/{id}/masks`、`POST/GET /stickers`、`GET /stickers/{id}`。
5. 「接口」一节补上这 5 个接口。

## 2. README.md

在剪辑说明处补一段用户向说明（中文，5–8 句）：口播命中会删掉整句；画面命中会打码，可选马赛克、模糊、贴纸；暂停后可以拖动遮挡框；没有位置的画面命中要手动框选；时间轴上标「边界需确认」的删除段建议播放听一下再生成。

## 3. 验收（用户和实现方一起）

### 3.1 自动化

`python3 -m pytest -q` 全绿，`cd frontend && npm run build` 通过。

### 3.2 真实视频

用户挑 5–10 条真实带货视频：有背景音乐、语速快、有静止价格贴纸、有移动或闪现的价格。每条跑完整流程后填表：

| 视频 | 删除段数 | silence / valley / timestamp 各几段 | 有没有残音 | 有没有吞掉邻句字 | 遮挡条数 | model_only 几条 | 有没有漏帧露字 | 框偏得明显的几条 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |

检查方法：
- 每个删除点前后各 1 秒反复听。
- 每条遮挡在出现帧、消失帧附近逐帧看（暂停后用方向键或 0.033 秒步进）。

判定：
- 有残音或吞字：记下视频和时间，连同该段的 `method_*` 发给实现方。`valley` / `timestamp` 的问题先调门限系数（`THRESHOLD_RATIO`），不改搜索窗和不变式。
- 漏帧露字：记下帧号。属于 `tracked` 的调 `TRACK_SCORE` 或 `EDGE_FRAMES`；属于 `model_only` 的看为什么没跟踪上。
- 框偏：先跑 `calibrate.md` 的标定，确认坐标约定没搞错。
