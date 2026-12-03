# 给 Agent 的项目说明

本地电商视频合规检测。用户上传视频后，程序抽帧并用选中的画面模型看画面，同时用腾讯云录音文件识别看口播，标出价格、规格、品牌、口播夸大宣传和时间区间，可导出。口播命中按整句剪掉后重新拼接，画面命中只打码遮挡。只跑在本机，不部署云端。界面、提示词和导出字段用中文；代码标识符用英文。

先读本文件，再按下面的地图改代码。用户向的说明在 `README.md`。不要另起一个项目。

## 不能破坏的约定

- 只报告画面里看得见的文字，或口播里连续说出来的原话。禁止根据外观、常识或上下文推测。解析器会丢掉判定理由里带「推测 / 猜测 / 常识 / 应该是 / 看起来像 / 估计是 / 可能是」的命中。自定义规则的补充说明不能放宽这条。
- 类别有「价格」「规格」「品牌」，口播另有「夸大宣传」。来源只有「画面」「口播」。两者即使原文相同也不合并。夸大宣传只看口播转写里的连续原话，边界在 `app/core/exaggeration.py`：绝对化用语和疗效承诺。不判断真假。「最后」「最近」「最终」「最开始」以及「最大号」「最小号」不算。画面不报这一类。解析器会丢掉对不上这些说法的夸大宣传命中。
- 导出固定 8 列，顺序不要改：时间点、类别、来源、原文、位置、置信度、判定理由、备注。JSON 在 `结果` 数组里。口播位置固定为「口播内容」。
- 画面命中带 `boxes`（抽帧时刻和相对整帧的框），不进 8 列导出；剪辑方案的 `coverage` 里带定位框和成片时间，供审核列表和遮挡一一对应。每条命中另有稳定 `id` 和 `box_source`（`model` / `ocr` / `retry` / `manual`），接口返回但不进导出。
- 口播原文必须是某一句转写里的连续子串，对不上就丢掉。画面命中的时间是抽帧区间，不是模型自己编的时间。
- 画面模型有三个：`glm-5.3-flash`（GLM 5.3 Flash，`PICTURE_MODEL`，默认）、`deepseek-flash`（DeepSeek 4.1 Flash，`DEEPSEEK_FLASH_MODEL`）和 `qwen3.8-flash`（Qwen 3.8 Flash，`QWEN_FLASH_MODEL`）。登录后的请求用设置里选中的那个，基地址固定为 `https://token4u.cc/v1`。`chat_url()` 只在基地址后面补 `/chat/completions`；基地址已经以该路径结尾就原样使用，不要自己再插入 `/v1`。加载设置时，空的模型名和其他名字改成 `glm-5.3-flash`；`deepseek*`（例如 `deepseek-v4.1-flash`、`deepseek-v4.1-flash-1017`）改成 `deepseek-flash`；只有完整的 `qwen3.8-flash` 保留为 Qwen，其他 qwen 名字仍改回 GLM。`gpt-6-luna` 写进画面模型字段也会被收成 GLM。不要改用户已保存的基地址。默认超时仍是 120 秒。
- 画面模型是 `glm-5.3-flash` 时，画面帧和口播批次都只请求这个模型，不要再把请求分到 `gpt-6-luna`。`split_percent` 固定返回 0。旧任务 options 里的 `luna_request_percent` 和 `model_assignments`（含闪帧）如果记着 Luna，执行、失败帧重试和口播重判都改回当前模型，不能再发出 `gpt-6-luna`。DeepSeek / Qwen 仍请求各自的模型名。设置和界面没有比例字段，不要把比例滑块加回去。加载设置时若数据库里还有 `luna_request_percent`，删掉并写回。闪帧帧号不连续，第一次按抽出顺序写入 `model_assignments`。没有记录的旧闪帧退回当前模型。重新转写会清掉口播分配；只重判文字不会。
- Luna 请求不带 GLM 的 `thinking` / `reasoning_effort`，只留 `max_tokens`（思考开关仍决定 2048 或 4096）和原来的 `response_format`。这只在 mock 里核对过请求形状，不能当成线上识图、计费或稳定性已经通过。并发仍是原来的一个池（默认 10，最多 20），超时仍走现在的 `timeout_sec`（默认 120，口播和画面共用 `speech_request_timeout` 的 120 到 180）。不按模型各开一份并发或超时，避免在途请求翻倍或改掉现有超时。
- 一次逻辑请求的 HTTP 硬停止是 12 次：每段最多 1 轮传输加 2 轮 400 剥字段，每轮最多 2 次 POST，解析失败最多再来 1 段（`2 × (1 + 2) × 2`）。400 会立刻结束当前这一轮，所以实际打不到 12。现在走得到的最坏次数是 GLM / Luna 5 次、Qwen 7 次。纯 503 或纯超时、且没有 200 的坏 JSON、也没有可剥字段的 400，同一轮 2 次后停止。这些 POST 都可能被上游计费；客户端看不出 503 或超时有没有已经扣费。不新增跨模型回退，所以失败不会再自动打到另一个模型上。用户再点「重试失败的帧」或「重试文字判定」会另开一组，上限同样是这一次逻辑请求的硬停止。
- 任务上的 `model_stats` 是本机计数，界面不展示。`logical` 按帧号或口播批次去重，用户重试同一帧或重判同一批不加；重新转写会把新批次再计一次。`runs` 是判定结束的次数，含这些显式重跑。`http_attempts` 是真实 POST，模拟识别不加。`timeout` 只在这次判定最终失败且终端错误是超时时加 1，并且同时计入 `failed`。取消时已经发出的 POST 计入 `http_attempts`，但没有结果就不计入 `runs`。
- 视觉请求只在 user 消息里放 `image_url.url` 的 data URL，不要带 `detail`。`glm-5.3-flash` 的 `thinking.type` 只能是 `enabled`，传 `disabled` 会 400。思考开关关闭时带 `reasoning_effort: low` 和 `max_tokens: 2048`；打开时用 `high` 和 `4096`。不要省略 `reasoning_effort`，上游默认是 `max`。`qwen3.8-flash` 用同一组思考字段，但 `max_tokens` 是 4096 / 8192，因为思考 token 会计入 completion，实测大约是 glm 的 2 倍。它的思考过程在 `reasoning_content`，解析只读 `message.content`，不要把思考文本拼进结果。若 400 且错误提到 `response_format`，去掉该字段重试；qwen 若 400 点名 `thinking` 或 `reasoning_effort`，去掉这两个字段再试。408/409/429/500/502/503/504 和网络超时可重试。401/403 表示密钥无效。请求里不要带 temperature。发往 token4u 的 httpx 客户端带 `User-Agent: ecommerce-video-compliance/<版本>`，不要用 Python-urllib 的默认 UA。低细节只把抽帧长边压到不超过 640，不传给模型。画面和口播的系统提示会写入本机当天日期，避免模型把已经过去的日期说成未来日期。
- 服务只监听 `127.0.0.1` 或 `localhost`。不要改成对外网卡。
- 密钥只放在 gitignore 的 `.env` 和 `data/app.db`。不要写进任务记录、日志、测试、提交或聊天回复。`GET /api/settings` 只返回打码后的密钥。PUT 时空的密钥字段表示「不修改」。`clear_api_key` / `clear_tencent_secret` 只清本机保存的值。
- 有效密钥的优先级：画面识别用数据库里的 `api_key`，否则用 `DEEPSEEK_API_KEY`（环境变量名保持不变）。登录后的口播不读本机保存的腾讯云密钥。程序向 token4u 的 `POST /api/v1/asr/credentials` 取临时凭证，和抽音频同时进行，签名多带 `X-TC-Token`，凭证不落盘。取不到就跳过口播，任务仍然成功。已登录时口播只用中转站下发的临时凭证，不读本机 `.env` 里的腾讯云密钥。未登录时，`TENCENTCLOUD_SECRET_ID` 和 `TENCENTCLOUD_SECRET_KEY` 成对存在才直接调用腾讯云。地域优先用临时凭证返回的值，否则固定为 `ap-shanghai`（`FIXED_TENCENT_REGION`）。界面不提供地域表单，设置里的旧地域加载时改回这个值，PUT 也不能改。未登录且用环境变量调试时，`TENCENTCLOUD_REGION` 仍可覆盖。基地址没有环境变量，只在数据库设置里。登录后的请求改用账号密钥和 `https://token4u.cc/v1`。这把自动密钥绑定分组「电商审核专属-bot创建」（`EVC_RELAY_GROUP_NAME`，编号用 `GET /api/v1/groups/available` 按名称解析，对不上再用仍在该列表中的 `EVC_RELAY_GROUP_ID`）。它是专属分组，未分配给账号时要明确报错，不能改绑或删除已有密钥，也不能改用其他分组。
- `.env.example` 保持空值。`load_dotenv()` 用 `setdefault`，已经存在的环境变量优先。

## 改哪里

| 用户要改的行为 | 先看 |
| --- | --- |
| 画面或口播提示词、禁止推测 | `app/core/prompts.py` |
| 丢掉不合法命中、口播原文必须命中原句、词级时间 | `app/core/parsing.py` |
| 自定义类别开关、额外命中词、忽略词 | `app/core/rules.py`，结构在 `app/schemas.py` 的 `DetectionRules`，界面在 `frontend/src/App.tsx` 的审核规则抽屉 |
| 画面模型请求体、重试、模拟识别、GLM/Luna 分流 | `app/core/deepseek.py`，分配和计数在 `app/core/model_route.py` |
| 腾讯云录音文件识别、分片、时间戳 | `app/core/tencent_asr.py`，句子结构在 `app/core/transcript.py` |
| 抽音频、口播进度、和画面并行 | `app/core/speech.py`，调度在 `app/services/manager.py` |
| 抽帧、画面进度 | `app/core/pipeline.py`，`app/core/ffmpeg.py` |
| 底在动时的单帧贴字 | `app/core/motion.py`。没装 numpy / opencv 时跳过，只用 `app/core/flash.py` 的亮度比较 |
| 相邻命中收成一条 | `app/core/aggregate.py`。合并键是类别 + 来源 + 原文。画面价格会把同一处的不同读法收成一档，例如「5.55元」和「5.55元3把」。画面间隙不超过 `PICTURE_GAP`（2 秒）就接上；口播间隙超过 `MERGE_EPSILON`（0.08 秒）就断开 |
| 自动剪辑 | `app/core/editor.py` 的 `plan_speech_cuts`；句子单元 `app/core/sentences.py`；音频切点 `app/core/speech_bounds.py`；调用在 `manager.plan_edit` |
| 画面遮挡 | 坐标 `app/core/bbox.py`，本地 OCR `app/core/ocr.py`，整片文字索引 `app/core/text_index.py`，轨迹 `app/core/mask_track.py`，滤镜 `app/core/mask_render.py`，界面 `frontend/src/MaskOverlay.tsx`、`MaskPanel.tsx` |
| 任务队列、设置、取消、导出 | `app/services/manager.py` |
| HTTP 接口 | `app/api/routes.py`。字段定义在 `app/schemas.py` |
| 历史和迁移 | `app/db.py`。加列走 `_ensure_columns`，不要靠删库 |
| 导出列 | `app/exporting.py` 和 `Finding.export_dict` |
| 上传、时间轴、设置、批量队列 | `frontend/src/App.tsx`，`frontend/src/api.ts`，`frontend/src/types.ts` |
| 预览播放器 | `frontend/src/VideoPane.tsx` |

界面构建产物由 `app/factory.py` 用 StaticFiles 托管 `frontend/dist`。改 Python 要重启进程。改前端要在 `frontend/` 执行 `npm run build`（`tsc --noEmit && vite build`），不必为纯静态资源重启。开发时 Vite 在 5173，把 `/api` 代理到 `127.0.0.1:8765`。

## 一条视频怎么走

1. `POST /api/jobs` 或 `POST /api/jobs/batch` 把文件放到 `data/videos/{job_id}/`。
2. 同一时间只跑一个任务。其余保持 `queued`，最多 20 个。`EVC_INLINE_JOBS=1` 时在请求里同步跑完，测试靠这个。
3. 画面：FFmpeg 按 FPS（0.5–2）抽 JPEG，边抽边发给当前选中的画面模型。同时扫完全部源帧：底不动时用小块亮度找一两帧的贴字；底在动时用光流把前后帧对齐到当前帧，再找只在这一帧里的笔画。两路都由设置里的「闪帧检测」控制，默认关闭，创建任务时抄进该任务的 options。关掉就不扫全部源帧。打开后两路一起送去识别，按源帧号去重，最多 40 帧，其中运动这一路最多 10 帧，送出前把笔画峰值周围一块放大，淡字才读得见；放大失败就用整帧。没装 numpy / opencv 时打开开关也只有亮度这一路。口播：抽出 16 kHz 单声道，用临时凭证走腾讯云「录音文件识别」（`CreateRecTask` / `DescribeTaskStatus`，SourceType 1）。未登录、凭证失败或本机没有调试密钥时跳过口播，任务仍然成功，`asr_error` 写明已跳过。
4. 两边并行。总进度大约是画面 70% + 口播 30%，完成前不超过 99。画面先结束时提示「画面已完成，正在等待口播结果」。
5. `aggregate()` 收成 `Finding`。口播命中额外带 `sentence_start`、`sentence_end`、`next_start`，只给剪辑用，不进导出。画面命中带 `boxes`（抽帧时刻和相对整帧的框），不进导出，也不进 API 响应。
6. 临时帧在 `data/frames/{job_id}`，临时音频在 `data/audio/{job_id}`。任务结束就删，除非 `EVC_KEEP_FRAMES=1`。
7. `POST /api/jobs/{id}/cut` 生成 `clean.mp4`。渲染先按遮挡打码，再按保留段剪接。预览在原片和剪辑结果之间切换。

进度用约 700 ms 轮询 `GET /api/jobs/{id}`，也有 SSE `/events`。取消要停掉抽帧进程、音频进程，并关掉画面模型和 ASR 客户端。画面识别失败的帧号记在任务的 `failed_frames_json`。全部帧都失败时任务失败；只有一部分失败时任务完成，并写明失败帧数和最后一次错误。`POST /api/jobs/{id}/retry-frames` 只重试失败的画面帧，并和已有画面命中合在一起；没记下帧号就重跑全部画面。口播结果和转写文本都保留，不会为了补画面再调腾讯云或重判文字。`POST /api/jobs/{id}/retry-speech` 正文 `{part}`：`transcribe` 只在转写失败、还没有转写文本时重跑抽音频和腾讯云，然后再判定文字，不重跑画面；`judge` 只在已经有转写文本、文字判定失败或只按词表保住命中时重判文字，不再调用腾讯云，也不重跑画面。视频没有音轨，或未登录而跳过口播的，不提供这两个按钮。前面还有任务时排到队尾。重试种类记在 `retry_part`，程序重新打开后排队中的重试仍按这一档跑，不会改成整段重来。

程序重新打开时，正在跑或暂停的任务记为失败；还在排队的任务会留在队列里。如果退出前队列是暂停的（存在暂停中的任务），重新打开后仍然暂停。

## 审核规则

保存在设置 JSON 的 `rules` 里，创建任务时抄进该任务的 options，中途改设置不影响已经排队的任务。

- `categories`：启用的预设类别。至少要有一个类别，或一条额外命中词。
- `extra_phrases`：`{text, category, source}`。`source` 是「口播」或「画面」，缺省为口播。口播词在原句里连续出现就在本地补一条命中；词里的 `X` 表示数字（`X折` 命中「5折」「五折」，`X.X贵` 命中「3.5贵」「三点五贵」），原文记实际说出的那一段。画面词只写进画面提示，仍要模型在这一帧里看见，不在本地给口播补命中。同一条按来源、类别、原文去重。最多 300 条，单条 1 到 40 字。
- `ignore_phrases`：命中原文与忽略词完全一致，或原文只是忽略词里的一段时丢掉。更长的句子里夹着忽略词，不因此整句丢掉。
- `note`：最多 400 字，追加在系统提示末尾。提示词最后仍写明禁止推测优先。

默认价格、规格、品牌、夸大宣传全开，并带一套内置词：口播的价格、规格、品牌，以及画面品牌（logo、商标等）。夸大宣传没有词表，转写后由语言模型按 `exaggeration.py` 的边界判断。忽略词和补充说明默认是空的。已经保存过的额外词不会被盖掉。额外词还是空、且没有 `rules_initialized` 时，加载设置会补上这套词并写下这个标记；之后再把词清空，就会保持清空。没有 `exaggeration_initialized` 时，会把「夸大宣传」补进启用类别并写下这个标记；用户后来关掉就保持关掉。

## 自动剪辑

`plan_speech_cuts` 只为口播命中生成删除段。画面命中不产生删除段。

- 口播按整句删，但只认模型判定的命中（`Finding.origin == "model"`）。词表命中（`origin == "rule"`，内置和自定义都算）照常出现在结果表、导出和画面遮挡里，不产生删除段。
- 句子按 `。！？!?；;…` 切，没有终止标点且间隔小于 0.6 秒的腾讯云分段接成一句，单句最长 20 秒。超过 10 秒或 30 字的长连读再按 `，、：` 切，每段仍是一个完整的逗号分句。
- 只有索引相邻、且间隔不超过 0.15 秒的两句才并成一段；更长的停顿就分段，界面可以逐段确认和恢复。每段带 `triggers`（触发它的命中原文，最多 5 条），只给界面看，不进导出。
- 切点在音频上找：16 kHz、200–3800 Hz、5 ms 一帧的能量，门限按全片 10/90 分位自适应。优先切在句间停顿里（给两边各留约 80 ms），没有停顿取能量谷，没有包络才用时间戳。方法记在每段的 `method_start` / `method_end`。
- 切点吸附到视频帧起点。音频 `atrim` 用吸附后的秒数，保留段两端各 8 ms 淡入淡出。视频 `trim` 用保留段原来的起止（`_video_start` / `_video_end`），避免毫秒取整后再减半帧把仍在段内的边界帧丢掉。
- 画面命中不剪，只遮挡。界面上的「遮挡余量」0–0.5 秒只影响遮挡起止。
- 手改的删除段是绝对时间，只做帧吸附。
- 保留段短于 0.12 秒就丢掉。全部被切掉则报错，不生成空视频。删除段超过 200 条也报错。
- 编码是 libx264 veryfast、crf 22、yuv420p、aac，并加 `+faststart`。音轨编码失败就退回只有画面。静音探测失败不能把整个剪辑打挂。

## 画面遮挡

- 画面模型在每条命中返回 `框`（0–1000 千分比）。`bbox.py` 统一成相对显示后整帧的 0–1 小数。闪帧放大图按 `Frame.crop` 映射回整帧。面积在贴回整帧之后再检查。
- 轨迹：默认只在每条画面命中附近取最多 6 个裁剪 OCR 锚点，锚点缓存到 `data/ocr_anchors/{job_id}.json.gz`。首尾取样覆盖画面最后的模型采样时刻，或在长命中尾部约 1 秒取样，防止命中结束时文字已消失。OCR 框作为模板跟踪种子，`method = "ocr"`；整片文字索引通过 `ocr_full_scan` 设置显式开启，默认关闭。OCR 不可用或锚点没有匹配时使用模型框模板跟踪（`method = "tracked"`），跟踪位置偏离模型框时回退并标 `calibrated = false`；没有可用模板时使用 `model_only`。跟踪框不按原文长度横向扩大。出现和消失各多盖 2 帧，然后压成位置不变的分段（最多 300 段）。OCR 只在本机读字，是否违规仍由画面模型判断。
- 覆盖率：时间覆盖和命中框空间覆盖都通过才显示已遮盖。位置不符时记录「遮挡位置不对」并阻止导出。没有命中坐标时保持原来的时间覆盖判断。
- 渲染：按分段尺寸分最多 3 簇，每簇独立生成遮挡块，再用 `crop` 加效果及 `overlay`。位置和 `enable` 用分段表达式。分段很多时把相加折成平衡树，因为求值栈大约只有 100 层，平铺超过约 99 段会报无法分配内存。先遮挡，再按保留段 `trim` / `concat`。滤镜图写文件传给 ffmpeg（老版本 `-filter_complex_script`，7.0 以后 `-/filter_complex`）。同一条遮挡的分段不能重叠。滤镜坐标取偶数。
- 贴纸：内置灰、黑、白三种纯色块。上传 PNG 不超过 2 MB，存 `data/stickers/{sha1}.png`。贴纸下面垫马赛克。
- 接口：`GET/PUT /jobs/{id}/masks`、`POST/GET /stickers`、`GET /stickers/{id}`。`boxes`、`method_start`、`unit_text` 和遮挡都不进 8 列导出。遮挡保存的防抖计时器和删除段保存的计时器分开，不要共用。

## 预览

媒体地址是 `/api/jobs/{id}/media` 和 `/api/jobs/{id}/output`，路径里没有扩展名。video.js 在没有 `type` 时会用扩展名拼 `video/`，然后报「无法找到此视频兼容的源」。`VideoPane` 必须收到 MIME。`App.tsx` 的 `previewMime()` 按文件名给 webm/ogg，其余按 `video/mp4`；剪辑结果永远是 mp4。

`GET` 这些地址返回 200 和 `Accept-Ranges`。不要用 `HEAD` 判断文件是否存在：HEAD 没有单独注册，可能落到静态托管并返回 404。输出接口的 Content-Type 固定 `video/mp4`。

## 接口

路由前缀 `/api`。任务 id 是 32 位小写十六进制。

- `GET /health`。有桌面窗口时带 `desktop: true`
- `GET /settings`，`PUT /settings`
- `POST /jobs` 单文件字段名 `file`。`POST /jobs/batch` 字段名 `files`，一次最多 20 个。非法文件记在 `errors` 里，不要因此丢掉同批里的合法文件。
- `GET /jobs`，`GET /jobs/{id}`，`GET /jobs/{id}/events`
- `POST /jobs/{id}/cancel`，`DELETE /jobs/{id}`
- `POST /jobs/{id}/retry-frames` 重试这个任务里识别失败的画面帧，不重跑口播。任务还在排队、运行或暂停时返回 409。原视频不在了返回 404。
- `POST /jobs/{id}/retry-speech` 正文 `{part: "transcribe" | "judge"}`。转写重试要原视频还在；文字判定重试用已经落下的转写，不再请求腾讯云。条件不符返回 409，任务不存在返回 404。
- `GET /jobs/{id}/media`，`GET /jobs/{id}/output`，`GET /jobs/{id}/strip/{index}`（时间轴缩略图 JPEG）
- `GET /jobs/{id}/export?fmt=json|xlsx`
- `POST /jobs/export`，正文 `{ids}`，至少 2 个、最多 20 个。已完成的视频合成一个 Excel：结果表在原来的 8 列前加「视频」，未完成的只记在「任务信息」里。单视频导出的 8 列不变
- `POST /jobs/{id}/cut`，正文 `{padding_sec}`
- `GET /jobs/{id}/masks`，`PUT /jobs/{id}/masks`。保存时把同一条遮挡里重叠的分段收成不重叠
- `POST /stickers`，multipart 字段 `file`，只收不超过 2 MB 的 PNG
- `GET /stickers`，`GET /stickers/{id}` 返回 `image/png`
- `POST /jobs/{id}/reveal` 在系统文件管理器里打开导入时的原视频并选中它，不是 `data/videos` 里的副本。桌面拖放和选择窗口会把原路径记在任务的 `origin_path`。审核页在控制台 iframe 里看不到 `pywebview`，拖放路径用 `POST /system/dropped-paths` 取走，点击选择用 `POST /system/choose-import`。没有桌面窗口时选择接口返回空列表，不弹对话框。命令行和文件夹扫描直接用原文件，也走这条。没记下位置返回 404「没有记下导入时的位置。重新导入后才能打开原来的文件夹」；原文件后来不见了返回「原来的视频已经不在导入时的位置」。macOS 用 `open -R`，Windows 用资源管理器的选择，Linux 打开所在目录。不接受客户端临时传入的路径
- `POST /jobs/import` 正文 `{paths, fps?, concurrency?}`。`paths` 是本机文件或文件夹，展开后复制进任务目录，并记下原路径。一次最多 20 个视频
- `POST /system/dropped-paths` 取走并清空这次拖放记下的原路径。`POST /system/choose-import` 打开本机选择窗口，返回 `{files: [{path, label}], error}`
- `POST /system/open-dir`，打开 `exports` 或 `data`

允许的上传扩展名：mp4、mov、mkv、avi、webm、m4v、flv、wmv、mpeg、mpg、ts。单文件最大 2GB。队列满返回 409。

命中在 API 里用中文别名（`时间点`、`类别`、`来源` 等），同时带 `start_sec` / `end_sec` 供定位。`Finding` 和 `RawHit` 用关键字构造，不要改成位置参数。

## 数据与配置

SQLite 在 `data/app.db`，WAL 模式。设置是 `settings` 表里 key 为 `config` 的一行 JSON。打包后的数据目录在系统用户目录（Windows 为 `%APPDATA%\EcommerceVideoCompliance`），开发时是项目下的 `data/`。`EVC_DATA_DIR` 可覆盖。

其他环境变量：`EVC_FFMPEG`、`EVC_FFPROBE`、`EVC_MOCK=1`、`EVC_INLINE_JOBS=1`、`EVC_KEEP_FRAMES=1`、`EVC_LOG_LEVEL`、`TENCENT_ASR_HOST`。日志在 `data/logs/app.log`，写入前会打码 sk-、Bearer、AKID、Credential、Signature。

`data/`、`.env`、`.deps/`、`frontend/node_modules/`、`frontend/dist/` 都在 `.gitignore`。不要提交它们。

## 本机怎么跑

项目路径：`/home/awt/Documents/workspace/ecommerce-video-compliance`。这台 Linux 没有 `python3-venv` / ensurepip，依赖装在项目内的 `.deps`（已 gitignore）。

```bash
cd /home/awt/Documents/workspace/ecommerce-video-compliance
PYTHONPATH=".deps:$PYTHONPATH" python3 -m pytest -q
PYTHONPATH=".deps:$PYTHONPATH" python3 run.py --no-window --browser
```

默认端口 8765。`--no-window` 会一直占着进程。改后端后先停掉旧进程再启动，避免端口冲突。pytest 会自己改 `EVC_DATA_DIR`，并挡住 `.env`，不要在测试里读真实密钥。`asyncio_default_fixture_loop_scope` 是 `function`。需要真实短视频的测试在没有 libx264 时会跳过。

命令行走同一条流水线：`python3 -m app.cli 视频.mp4 --mock --no-asr`。Windows 桌面窗口用 pywebview；这台机器没有桌面 WebView，用浏览器即可。打包入口是 `packaging/evc.spec`。Windows 用 `scripts/build_windows.ps1`，macOS 用 `scripts/build_mac.sh`，两边都不能交叉编译。

## 改完要核对

- 后端行为：`PYTHONPATH=".deps:$PYTHONPATH" python3 -m pytest -q`。现有覆盖包括提示词禁推测、口播原文必须在句中、画面和口播不合并、剪辑边界、设置不泄漏密钥、模拟流水线、批量上传。
- 改了界面：`cd frontend && npm run build`。预览相关改动要确认 `sources[].type` 仍在。这台机器没有 Chrome / Firefox，无法做点击级浏览器验收时，要在回复里说明只做了构建和接口检查。
- 不要回到按引用字数加固定句尾的做法；边界问题先看 `method` 是不是 `valley` / `timestamp`，再调 `speech_bounds.py` 的门限，不放宽搜索窗。
- 不要把模拟识别、缺密钥跳过口播、或单任务队列改成静默失败。缺密钥和坏视频都要在任务的 `message` / `error` 里用中文写清楚。
