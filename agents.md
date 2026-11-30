# AGENTS.md — video-nas-tools 协作指南

> 面向后续参与本项目的 AI Agent / 开发者。记录项目现状、架构、约束与协作约定。
> 最后更新：2026-11-27

## 1. 项目概览

- **目标**：在 Web 浏览器中批量管理 NAS/本地目录的视频文件，参考 LosslessCut 提供预览、截取、旋转、拼接等能力。
- **技术栈**：Python 3.12+ / FastAPI / uvicorn / ffmpeg + ffprobe；前端为原生 HTML + CSS + JavaScript（**无构建工具、无前端框架**）。
- **运行方式**：单端口本机服务，默认 `http://127.0.0.1:8899`，绑定 `127.0.0.1`。
- **Git**：https://github.com/xunanqing/video-nas-tools.git ，分支 `main`。

## 2. 目录结构

| 路径 | 职责 |
| --- | --- |
| `run.py` | 启动入口：`uvicorn.run("app.main:app", host="127.0.0.1", port=8899, reload=False)` |
| `requirements.txt` | Python 依赖：fastapi、uvicorn、send2trash |
| `Dockerfile`、`compose.yaml`、`.env.example` | Docker 构建、数据挂载及飞牛 NAS 部署配置 |
| `app/config.py` | 根目录配置读写、ffmpeg 路径、视频扩展名与 MIME 映射 |
| `app/ffmpeg_service.py` | ffmpeg/ffprobe 封装：探测、截取、旋转、拼接的参数构建与执行 |
| `app/task_queue.py` | 异步任务队列（2 并发）、Task 数据模型、进度与状态 |
| `app/tag_store.py` | 本地标签实例库（文件→标签）：多来源、置信度、扩展 meta |
| `app/vocabulary.py` | 标签本体库：五类标签定义、规则/提示词/阈值/启停、正负样本沉淀与自动阈值校准（阶段 3） |
| `app/tag_rules.py` | 智能标签规则引擎：只读文件名/元数据/检测结果生成建议，含 vision/object/face/action 规则（读 `detection['ai_scores']`，vision 兼容 `vision_scores`） |
| `app/vision.py` | CLIP 零样本视觉识别（阶段 2，可选）：惰性加载 onnxruntime、224×224 抽帧打分、SQLite 向量缓存、缺依赖/模型时优雅降级 |
| `app/detection_store.py` | SQLite 检测结果库，技术检测与各 AI 引擎独立写入，按视频指纹和模型／词表签名复用 |
| `app/detectors.py` | 阶段 4 多引擎框架：CLIP 视觉/动作多帧、YOLOv8n COCO 物体、YOLOv8n-face 人脸；统一 `score_video()` 按 rule 分组调度，缺依赖/模型优雅降级；`_decode_detections()` 保留多框，`_letterbox_box_to_frame()` 还原坐标供预览叠加 |
| `requirements-smart.txt` | AI 识别可选依赖（onnxruntime/numpy/Pillow/tokenizers），核心功能不依赖；模型另放 `.workbuddy/models/` |
| `app/dedup/` | 只读查重 CLI、Web 扫描、自动硬解／CPU 抽帧、灰度匹配与 SQLite 缓存；`extract_rgb_frames()` 供 CLIP 用、`extract_rgb_frames_contain()` 供检测用（letterbox 保留边缘物体）；`probe_video_size()` / `contain_geometry()` 提供检测框坐标还原参数 |
| `dedup.bat` | Windows 查重 CLI 启动入口 |
| `tests/test_dedup.py` | 查重单元测试与合成视频集成测试 |
| `docs/video-dedup.md` | VDF 源码核查、查重路线及验证记录 |
| `app/main.py` | FastAPI 应用：全部 API、静态文件挂载、路径安全校验、缩略图缓存 |
| `static/index.html` | 单页应用结构 |
| `static/style.css` | 样式 |
| `static/app.js` | 前端全部交互逻辑与状态 |
| `settings.json` | 本地配置，包含根目录、工具路径、查重默认值与排除目录、并发设置、输出和缓存位置，以及智能识别默认参数（`smart_page_size` / `smart_ai_enabled` / `preview_boxes` / `box_min_score`），被 `.gitignore` 忽略 |
| `videos/` | 本地测试视频，被忽略 |
| `.thumbnails/` | 缩略图缓存，被忽略 |
| `.workbuddy/memory/` | 迭代工作日志（历史决策与踩坑记录），被忽略 |

## 3. 环境与启动

```bash
pip install -r requirements.txt
ffmpeg -version   # ffmpeg / ffprobe 必须在 PATH
python run.py
```

- Web 顶栏「配置」可保存 FFmpeg 和 FFprobe 所在的本地目录，Web 与查重 CLI 共用。留空时按 `FFMPEG_PATH` / `FFPROBE_PATH`、PATH 的顺序查找。
- 原生目录选择在服务端桌面打开。Windows 用 PowerShell／Windows Forms，macOS 用系统自带的 `osascript`。Linux／NAS 无桌面环境时手填服务端挂载目录，容器内使用容器挂载路径。
- 服务绑定 `127.0.0.1`，**无用户认证**，不要暴露到公网。
- 容器内监听 `0.0.0.0:8899`，Compose 宿主端口默认只绑定回环地址，可改成 NAS 局域网 IP。视频默认只读挂载到 `/media/videos`，持久数据挂载到 `/data`。详见 [飞牛 NAS 部署指南](README.md#飞牛-nasfnosdocker-部署)。

## 4. API 清单

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/` | 单页应用 |
| GET / POST | `/api/settings` | 读取 / 设置视频根目录 |
| POST | `/api/settings/ffmpeg` | 设置 FFmpeg 与 FFprobe 所在目录，空字符串恢复自动查找 |
| POST | `/api/settings/preferences` | 保存查重默认值与排除目录、并发、输出及缓存等设置 |
| POST | `/api/pick-folder` | 在 Windows／macOS 服务端弹出系统文件夹选择框 |
| POST | `/api/dedup/scan` | 只读扫描当前目录及子目录并返回匹配结果 |
| POST | `/api/dedup/trash` | 按查重结果和显式选择批量移入回收站，校验文件状态与保留项 |
| GET | `/api/files?path=` | 列出目录内容（相对根目录路径） |
| GET | `/api/stream?path=` | 视频流，支持 HTTP Range / 206 |
| GET | `/api/probe?path=` | ffprobe 元信息（时长、尺寸、旋转角、音轨等） |
| GET | `/api/thumbnail?path=` | 缩略图（带缓存） |
| POST | `/api/thumbnail/invalidate` | 失效指定文件的缩略图缓存 |
| POST | `/api/cut` | 截取任务 |
| POST | `/api/rotate` | 旋转任务（**替换原文件**） |
| POST | `/api/concat` | 拼接任务（多文件、保留原文件） |
| POST | `/api/batch` | 批量截取 / 旋转 |
| GET / POST | `/api/metadata` | 完整元数据（容器/流标签、章节）/ 编辑元数据（走队列） |
| GET / POST / DELETE | `/api/tags` | 标签读取（含建议）/ 新增（带 label_id 记正反馈）/ 删除（带 label_id 记负反馈） |
| GET | `/api/tags/files?name=` | 反查某标签关联了哪些视频（相对路径列表） |
| GET | `/api/tags/scan?path=&page=&page_size=` | 分页扫描目录生成建议（page 从 1 起、page_size 1~200）；始终 probe 元数据 + 检测缓存，与 `/api/metadata` 共用 `_suggest_for()` 保证命中一致；每页 probe 并发限 4，结果不落库，超大页码夹到末页 |
| GET / POST | `/api/vocabulary` | 本体库列表（可按 category 筛选）/ 新建标签 |
| PUT / DELETE | `/api/vocabulary/{label_id}` | 编辑标签（阈值/启停/提示词等）/ 删除标签 |
| POST | `/api/vocabulary/{label_id}/feedback?accepted=` | 记录采纳/纠正反馈（可选 body: score/path），沉淀正负样本；样本不足时阈值 ±0.01，充足时按分布校准 |
| GET | `/api/vocabulary/{label_id}/samples` | 查看某标签沉淀的正负反馈样本（路径+分数+时间） |
| POST | `/api/vocabulary/{label_id}/calibrate?apply=` | 按样本分布给出/应用建议阈值；正负各 <3 条时不改动 |
| POST | `/api/vocabulary/{label_id}/feedback/reset?clear_samples=` | 重置反馈计数，可选清空样本 |
| GET / POST | `/api/detect` | 检测结果缓存读取 / 提交检测任务（黑帧/静音/场景） |
| GET | `/api/vision/status` | CLIP 视觉引擎状态（阶段 2 兼容入口） |
| POST | `/api/vision/scan` | 阶段 2 视觉识别兼容入口（前端已改用 `/api/ai/scan`） |
| GET | `/api/detectors/status` | 各引擎就绪状态：clip / object / face / action + 缺项原因 |
| POST | `/api/ai/scan` | 任务 2 统一入口（body: path/page/page_size/force）：按启用标签调度各引擎，分数写 `detection['ai_scores']`（vision 兼容 `vision_scores`），已有分数且文件未变则跳过，force 强制重算 |
| POST | `/api/delete` | 批量移入回收站 |
| POST | `/api/rename` | 批量重命名（`基础名_序号.扩展名`） |
| GET / DELETE | `/api/tasks` | 任务列表 / 清除已完成任务 |

## 5. 关键约束与设计决策（踩坑记录）

1. **路径安全**：所有 API 的 `path` 参数都是相对根目录的路径，必须经 `safe_resolve()` 校验，禁止 `../` 越界；删除时禁止删除根目录本身。
2. **删除**：用 `send2trash` 移入回收站，不是永久删除。该依赖曾遗漏于 `requirements.txt`，现已补齐。
3. **Windows 文件占用**：`/api/stream` 采用“读一块关一次句柄”的方式，避免 `FileResponse` 长时间占用导致旋转替换原文件失败（`WinError 5`）。旋转使用临时文件 + `Path.replace()` 原子替换 + 失败重试 6 次。
4. **mtime 保持**：旋转替换后用 `os.utime()` 写回原 atime/mtime，避免文件排序被打乱。
5. **旋转累计**：每次旋转先 probe 当前 `display_rotation` 再累加；同一文件加 `asyncio.Lock`，防止快速连点导致只有第一次生效。
6. **缩略图缓存**：缓存 key 含路径哈希、mtime、ctime、size。旋转与元数据编辑仍显式清除当前目录里的旧缓存。切换缓存目录后在新目录生成缓存。
7. **拼接**：
   - `copy` 模式先用 `concat_signature()` 预检编码/分辨率/帧率/音轨一致性，不一致返回 400 并建议兼容模式；
   - `reencode` 模式统一画布（补黑边）、帧率、音轨后重编码；
   - 无音轨片段用 `anullsrc` 时必须用 `atrim=duration=<片段时长>` 截断，否则 concat 滤镜永久挂起。
8. **目录弹框置顶**：PowerShell `FolderBrowserDialog` + C# 后台线程（`FindWindowEx("#32770")` → `SetWindowPos(HWND_TOPMOST)` → `AttachThreadInput` + `SetForegroundWindow`）。所有 P/Invoke 必须包 try-catch，否则异常会触发 Windows 错误报告（`wermgr.exe`）抢走焦点，导致弹框被浏览器遮挡。
9. **任务队列**：内存态，默认 2 并发，可在配置中即时调整。缩减上限时已有任务继续运行。根目录外的截取和拼接结果可通过已完成的任务 ID 访问。服务重启后任务记录丢失，`clear()` 只清除已完成/失败任务。
10. **前端**：原生 JS；`localStorage` 保存 `lastDir` 与 `showPreview`；静态资源 URL 带 `?v=` 破缓存，**修改前端后必须 bump `index.html` 中的版本号**；点击文件项即勾选并预览；拼接列表仅支持拖拽排序（无上下按钮）。
11. **标签与智能标签**：实例库存于 `.workbuddy/tags.json`（按媒体根目录与相对路径索引，与容器元数据解耦），每条含 `source`（manual/auto/detected/imported）、`confidence`、`meta`。本体库存于 `.workbuddy/vocabulary.json`，按 label id 索引，含 `category`（property/object/person/scene/action）、`rule`、`prompts`、`threshold`、`enabled`、`accepted`/`rejected`。`tag_store.suggest(rel, info, detection)` 委托 `tag_rules.suggest()`：无 info/detection 时只跑轻量规则（文件名/目录），`/api/metadata` 会带上 probe 元数据与检测结果缓存。视觉识别由 `tag_rules.r_vision()` 实现，读 `detection['vision_scores']`（兼容 `ai_scores.vision`）；物体/人脸/动作分别由 `r_object()` / `r_face()` / `r_action()` 读 `detection['ai_scores']`。采纳/删除自动标签时通过 `label_id` 写反馈并**传入分数与相对路径**；本体库 v4 起沉淀正负样本（每类上限 60、同文件正负互斥），样本充足后按分布自动校准阈值。
   - **目录批量扫描**：统一入口 `_suggest_for(p, rel, info=None)` 同时被 `/api/metadata`（传已探测的 detailed info）和 `/api/tags/scan`（无 info 时探测 detailed=False）调用，保证「当前视频建议」与扫描结果命中一致（历史 bug：扫描快速模式不 probe 导致短视频标签缺失，已废除 deep 开关）。`/api/tags/scan?path=&page=&page_size=` 分页，仅 probe 当前页、`asyncio.Semaphore(4)` 限流，超大页码夹到末页；结果不落库，按需采纳。页码下拉 `scanPageSelect` 按 `scanMeta.pages` 动态生成、可直接选任意页，`renderPageSelect()` 在识别完成/清空结果时同步；「每页」框为可手动输入的 `input[type=text]` + 自绘 ▾ 菜单（快捷 20/50/100，`scanPageSizeMenu` / `scanPageSizeMenuBtn`）——**不要改用 `input[type=number]` + `datalist`**，Chrome 下不显示预设项（用户已反馈）；`getPageSize()` 夹取到 1~200 与后端 Query 约束一致；选「当前视频」只在扫描结果中高亮定位（已删除独立的「当前视频建议」区块）。反查用 `tag_store.files_with_tag(name)`，本体库列表附带 `linked_count`；批量更改视频文件名时同步迁移标签、反馈和检测结果。
   - **智能识别 = 两项任务统一到一个按钮**：前端有 `smartScanBtn`（🚀 智能识别）与 `smartForceBtn`（重新识别本页）；`runSmartRecognition(page, force)` 是**唯一入口**（打开面板、按钮、上一页/下一页、页码下拉、每页变更、标签库规则变更后都走它）。任务 1 调 `runDirectoryScan()`（`/api/tags/scan`）立即出规则建议；任务 2 提交 `/api/ai/scan` 后用 `pollVisionTask(taskId, {onDone, onFail})` 轮询单个任务 `/api/tasks/{task_id}`，完成后 `await runDirectoryScan(scanMeta.page)` **重扫当前页把模型建议合并进同一个 `scanItems` 列表**（分数已落盘到 `detections.sqlite3`，按引擎保留结果和失败统计）。`scanTaskProgress` 两个进度行由 `setScanTask('meta'|'vision', state, text)` 驱动；`recognitionRunning` 是唯一的 busy 锁，所有分页控件/按钮由 `syncScanControls()` 统一禁用，不要在各处单独 `disabled`。所有引擎未就绪时任务 2 标 `off`，任务 1 照常产出。关闭面板时若任务在跑，重开会置 `pendingRecognitionPage` 并在 `finishRecognition()` 里补跑第 1 页。建议 pill 上的「视 / 物 / 面 / 动 / 检」小标来自 `s.meta.rule`（vision/object/face/action/detection），由 `SRC_MARKS` 统一配置，用于区分两项任务与各引擎的贡献。
   - **任务默认执行配置**：顶栏「配置」对话框的「智能识别默认参数」字段集写入 `settings.json`，字段为 `smart_page_size`（默认 20，**两项任务共用**）、`smart_ai_enabled`（默认 true，关闭时任务 2 标 `off`）、`preview_boxes`（默认 true）、`box_min_score`（默认 0.25）。`applySmartDefaults()` 在 `loadSettings()` 和配置保存成功后各调用一次；启动时把 `smart_page_size` 写入「每页」输入框。**不要给两个任务设独立每页数量**：那样任务 2 识别的视频与任务 1 的列表页码错位，建议无法回填同一批文件。
   - **配置加载健壮性（已踩坑）**：`applySmartDefaults()` 曾引用合并重构前的旧变量 `scanRunning`（实际已改名 `recognitionRunning`），严格模式下抛 `ReferenceError`，被 `loadSettings()` 的 catch 捕获，现象是**刷新页面提示「读取设置失败」，但 `/api/settings` 本身返回 200**——纯前端运行时错误。修复后：`applySmartDefaults()` 用 `recognitionRunning`；`loadSettings()` 把 `applyDedupDefaults()` / `applySmartDefaults()` 包在独立 try/catch（失败仅 `console.warn`），避免可选 UI 控件问题误报核心配置读取失败；`applyPreviewBoxToggle()` 对 `boxOverlay` 判空。**教训：前端重构改名后要 grep 旧标识符残留（`grep -c "\b旧名\b" static/app.js`），`node --check` 只查语法、查不出未声明变量。**
   - **三个侧栏面板互斥**：工具栏「视频查重 / 智能标签 / 标签库」通过 `closeSidePanels(keep)` 统一互斥（`closeXxx(false)` 不抢焦点）。智能标签只做扫描+打标；本体库管理（标签体系 CRUD / 启停 / 阈值 / 关联文件）独立在「📚 标签库」面板（`tagLibPanel`）。标签库改规则**不**自动重扫（`rescanCurrentPage()` 仅在 `smartTagActive` 时生效），回智能标签重新识别即生效。
   - **CLIP 视觉识别（阶段 2）**：`app/vision.py` 惰性加载 onnxruntime + `vision_model_quantized.onnx` / `text_model_quantized.onnx` / `tokenizer.json`（模型目录 `DATA_DIR/.workbuddy/models/clip/`，可用 `VIDEO_NAS_CLIP_DIR` 覆盖），依赖或模型缺失时 `status()['ready']=False` ，规则扫描继续运行，阶段 1 不受影响。抽帧复用 `dedup.media.extract_rgb_frames()`（224×224 RGB、保持比例中心裁剪、硬解失败回退 CPU），最多 5 帧；图像向量按绝对路径、size、mtime、ctime 和模型文件签名 存 `.workbuddy/vision.sqlite3`，文本向量按 `label_id|prompts_hash` 缓存（改提示词才重算）。关键坑：CLIP cosine 实际匹配约 **0.25~0.30**，预置视觉标签阈值已从 0.32/0.35 迁移到 0.24~0.26（vocabulary v3）；`tokenizers>=0.23` 的 `encode_batch()` **不接受 padding/truncation 参数**，必须手动用 EOS(49407) 填充到固定长度。视觉分数写入 `detection['vision_scores']` 后，`/api/metadata` 与 `/api/tags/scan` 自动带出建议。模型文件约 149MB 已 Git 忽略，不进版本库；完整 `model.onnx` 未使用，勿下载。
   - **阶段 3 反馈闭环**：`vocabulary.feedback(label_id, accepted, score=None, path=None)` 把分数沉淀到本体库标签的 `positive_samples`/`negative_samples`（每类上限 60、同文件正负互斥，字段 v1 已预留）。`_calibrate_entry()` 是**纯计算**函数（避免 `calibrate()` 重复 `_load()` 漏掉刚沉淀的本次样本），`calibrate()` 才负责读写。规则：正负各 ≥3 条；完全分离取 `(neg_max+pos_min)/2`，有重叠取 `(neg90+pos10)/2`；单次调整≤0.05（MAX_CALIBRATION_STEP）。样本不足时阈值保持原值。同一媒体的重复反馈幂等。只有 `SCORE_RULES=(vision/object/face/action)` 参与校准，规则型标签分数固定不校准。`/api/tags` POST/DELETE 把建议 confidence 作为分数传入（删除时从 tag_store 原标签取回）。前端标签库显示「样本 +N/-M」和「校准」按钮，调用 `/api/vocabulary/{id}/calibrate`。
   - **多引擎识别**：`app/detectors.py` 统一框架，`status()` 返回 clip/object/face/action 四引擎状态；`score_video()` 按 rule 分组调度，单引擎异常独立报告，全部失败时任务标为失败。物体=`object.onnx`（YOLOv8n COCO，导出输出 `[1,84,8400]`，解码先统一成 `[C,N]`，标签按类别取最高分，检测框执行同类 NMS）；人脸=`face.onnx`（输出 `[1,5,N]`，`face_only=True` 时分数取 `arr[4]`、标签名固定 `face`）；动作=复用 CLIP 图像向量但要求至少 `ACTION_MIN_FRAMES=2` 帧命中才给分（降低单帧误报）。本体库用 `ZH_TO_COCO` 把中文 prompts 映射到 COCO 类。**坑**：YOLO 必须逐帧推理，整批 `[5,3,640,640]` 会让 3D 张量转置错乱；检测抽帧用 `extract_rgb_frames_contain()`（letterbox 保留边缘物体），CLIP 用中心裁剪，不能混用。模型放 `.workbuddy/models/detectors/`，`VIDEO_NAS_DETECT_DIR` 可覆盖；人脸标签 `face` 默认 `enabled=False`（隐私）。
   - **引擎名到 rule 的映射**：`detectors.status()['engines']` 的键是 `clip`，而本体库 rule 是 `vision`；`/api/ai/scan` 必须用 `engine_rule={"clip":"vision", ...}` 转换，否则 CLIP 标签被漏掉（已踩坑，labels 会从 14 变 8）。`ai_scores` 按 rule 分组存 `{vision:{...}, object:{...}, face:{...}, action:{...}}`，vision 同时写 `vision_scores` 保持兼容；复用条件包含文件指纹、模型签名和启用词条的定义，`force=true` 强制重算打分。
   - **预览检测框叠加**：`detectors._decode_detections()` 返回同类多框（`{name, score, box:[cx,cy,w,h]}` 归一化到 640 letterbox 画布），`score_video()` 按引擎返回结果和错误，boxes 为 `[{t:秒, objects:[{name,label,score,box:[x1,y1,x2,y2]}]}]`，坐标由 `_letterbox_box_to_frame()` 用 `contain_geometry()` 的 scale/pad_x/pad_y 还原到原画面并归一化 0~1，按时间写入 `detection['ai_boxes']`。前端 `loadPreviewBoxes()` 通过 `/api/detect` 读取，`renderPreviewBoxes()` 按 `player.currentTime` 取前后 0.5 秒内的最近采样帧，用 `videoWidth/videoHeight` 与 `clientWidth/clientHeight` 算 contain 区域后定位 `.detect-box`；`previewBoxToggle` 可随时关闭（`preview_boxes` 配置只决定初始值），任务 2 完成后会重刷当前预览视频的框。`box_min_score` 只在前端控制画框显示。
12. **智能检测**：`blackdetect` / `silencedetect` 的输出在 **stderr**，`run_ffmpeg()` 的 `-loglevel error` 会压制，故检测走独立 `_analyze()`（`-loglevel info`）+ 正则解析；正则中的 `_NUM` 必须是**非捕获组**，否则嵌套捕获会导致解包失败。检测结果按绝对路径和文件指纹缓存于 `.workbuddy/detections.sqlite3`。升级时迁移有效的旧技术检测结果，保留旧 JSON 文件，旧 AI 分数在下次识别重算。

## 6. 当前进展

已完成功能：

- 目录浏览、视频预览与 Range 流播放
- 无损（stream copy）/ 精确（重编码）截取
- 快速（`display_rotation`）/ 实际（`transpose` 重编码）旋转，直接替换原文件
- 批量删除、批量重命名、任务队列与进度
- 缩略图 / 列表视图、排序、框选、70:30 可拖拽分栏
- 视频拼接：拖拽排序、`copy` / `reencode` 双模式、保留原文件、输出名自动取首文件名 + `_拼接`
- 智能检测：黑帧 / 静音 / 场景切换，结果可点击定位
- 元数据读取与编辑、本地标签库（智能标签扩展点）
- 路径记忆、预览显隐、文件夹选择弹框置顶
- 顶栏「配置」可筛选文件列表显示的视频扩展名，默认全选，设置保存在当前浏览器
- 功能区 tabs：截取 / 旋转 / 删除 / 重命名 / 拼接 / 检测 / 元数据
- 智能标签阶段 1：左侧工具栏「🏷️ 智能标签」面板，本体库五类标签 CRUD/启停、建议采纳、反馈校准，整目录分页扫描与标签反查
- 智能标签阶段 2：CLIP 零样本视觉识别（可选依赖 + 本地量化模型），抽帧/向量缓存/视觉打分/建议联动已跑通
- 智能识别两任务：按钮合并为「🚀 智能识别」，任务 1 规则扫描 + 任务 2 AI 多引擎识别，结果统一回填同一列表
- 智能标签阶段 3：采纳/纠正沉淀正负样本，正负各 ≥3 时按分数分布自动校准阈值，标签库可查看样本数与手动校准
- 智能标签阶段 4：任务 2 内多引擎识别——YOLOv8n COCO 物体检测、YOLOv8n-face 人脸检测（默认关闭）、CLIP 多帧动作识别；缺模型/依赖优雅降级
- 2026-11-30 智能标签回归：Intel macOS、CPU ONNX Runtime，16 项自动化测试通过。浏览器验证常规识别复用缓存、强制重扫刷新结果、采纳后标签库关联计数。6 段人工标注样片上，YOLO 人物 4/4、狗 1/1、人脸 2/2，CLIP 室外 0/2、行走 0/1。此小样本用于验证链路，场景和动作阈值需用独立素材评估。在 README「维护与验收标签库」查看评估脚本和输入格式。
- 智能标签结果可搜索文件名或标签，并筛选待采纳或已打标签的视频。标签库可搜索名称、ID、提示词，并按分类和启用状态筛选。两页在现有分栏中使用独立的复核预览，包括标签库里的跨目录关联视频，返回文件列表恢复原有勾选和预览。

已验证结论：

- 无损拼接 2s + 2s → 4.04s，编码与音轨保留；不兼容素材 `copy` 模式正确返回 400
- 兼容拼接 2s + 1s（无音轨、不同分辨率）→ 3s / 640×360 / 含音轨
- 旋转后 mtime 保持、缩略图可失效刷新
- 弹框实测 `TOPMOST=True` 且 `FOREGROUND=True`

## 7. 待办与风险

- 已有中文 README 与查重自动化测试。现有 Web 功能仍需手动回归验证。
- 无认证机制，仅限本机使用。
- 任务队列为内存态，重启清空。
- 修改前端后若忘记 bump 版本号，用户浏览器可能加载旧缓存。

## 8. 协作约定

- 修改后端 Python 代码后需**重启服务**；静态文件修改只需刷新浏览器（并 bump 版本号）。
- 本地验证可使用 `videos/testdir/` 中的样片。
- 提交前确认 `settings.json`、`videos/`、`.thumbnails/`、`.workbuddy/` 未被纳入版本控制。
- 用户说「提交」时，完成本地 Git 提交后推送到对应远端分支。用户明确要求仅本地提交时，以该次要求为准。
- 详细迭代历史见 `.workbuddy/memory/2026-11-27.md`。

## 9. 视频查重协作交接

- 第一阶段提供 `python -m app.dedup.cli` 和 `dedup.bat`。支持多目录递归、SHA-256 全文件查重、CPU 32×32 灰度比较与本地 SQLite 特征复用。扫描只读视频并输出 JSON Lines。
- Web 和 CLI 抽帧默认由 FFmpeg 自动选择可用的硬解后端。自动模式无法完成抽帧时，整段视频以软件解码重试。CLI 用 `--decode cpu` 强制软件解码，用 `--refresh` 跳过已有特征。
- 查重结果在左侧，点击缩略图或文件名使用右侧播放器，清理复选框独立操作。推荐保留优先比较分辨率和时长，质量指标相同时优先考虑视频创建时间，缺失时参考文件时间。清理需要人工确认，后端核对最近一次扫描的文件状态和直接匹配的保留项后才调用回收站。
- 「视频查重」在左侧工具栏，与「显示／隐藏预览」同一行。Web 基线扫描当前目录及子目录，显示结果和读取失败数量。大型目录、多根目录界面和持久化任务仍按阶段计划推进。无桌面 NAS 上通过「输入路径」设置挂载目录。
- 在 [视频查重源码调研与实施计划](docs/video-dedup.md) 查看固定提交的 VDF 源码定位、各阶段范围、验收方法和结果。后续每阶段更新此文档，写明实现、测试环境、复现命令、结果与待验证项，供各 Agent 和 PC 测试同步。
- 当前开发机是 Intel macOS。用户的 Windows 10 PC 配有双 RTX 2080 Ti，通过 SMB 读取飞牛 NAS。第一阶段合成测试在 macOS 已通过。Windows BAT、实际共享目录及真实素材准确率待在 PC 验收，再进入 pHash、旋转和镜像阶段。
- Web 扫描延续相对路径边界校验。旋转和元数据编辑在替换文件后保留 mtime，并失效查重缓存。扫描和相似度结果本身不触发任何视频写入或删除。验证使用合成文件或可丢弃测试副本。

## 2026-11-30 交互更新（优先于上文旧调度约定）

- 智能识别拆为任务 1 规则、2 CLIP、3 物体、4 人脸、5 动作，各自显示进度；`/api/ai/scan` 可选 engine=clip/object/face/action，按引擎合并缓存和检测框。
- 打开面板、改每页、翻页、改规则只选择待执行范围，点击智能识别才提交任务。浏览选择根目录只填输入框，保存才生效。
- 文件名 #话题作为建议，不自动落库；点击建议「＋」同时保存名称匹配规则到标签库，不进行人脸身份识别。
- 本机应使用 WorkBuddy Python：`C:\Users\Administrator\.workbuddy\binaries\python\versions\3.13.12\python.exe`。Codex 沙箱内加载 onnxruntime DLL 会拒绝访问，启动需沙箱外执行；不要误用 PATH 的系统 Python。
- 验证：`python -m unittest discover -s tests -p test_smart_tasks.py -v`；前端资源版本 20261130n。

## 2026-11-30 DINOv2 素材相似

- `app/dinov2.py`：Xenova/dinov2-small FP32 ONNX（88.5MB，底模 facebook/dinov2-small），现有 onnxruntime CPU 推理；224 中心裁剪、CLS 384 维归一化向量。模型放 `.workbuddy/models/dinov2/model.onnx`，可用 `VIDEO_NAS_DINOV2_DIR` 覆盖；帧向量 SQLite 缓存包含绝对路径、文件状态、时间和模型版本。
- 标签规则 `dinov2`、`references=[{path,time,root}]`；参考路径和时间经 API 校验并绑定根目录，最多 20 张，仅场景/物体/属性分类。标签库「＋ 素材标签」可添加当前播放器画面；采纳建议不自动扩充参考集。
- `/api/ai/scan` 增加 engine=dinov2，独立任务 6。每个视频均匀抽最多 12 帧，参考画面余弦最大值写 ai_scores.dinov2；命中时间和参考证据写 dinov2_matches，建议可定位播放。此分数不是概率，不保证同源素材，也可能漏短片段。
- 参考集/根目录/文件状态/模型变化时签名失效，tag_rules 不再使用旧分数。每次任务 6 重做匹配但复用帧向量，保留其他引擎的分数与检测框。保持点击智能识别才执行。
- 新测试 `tests/test_dinov2.py` 覆盖参考越界、根目录和时间、签名失效、最佳帧证据、独立缓存合并。合成视频真实 ONNX 冒烟：原 0.974 / 转码缩小 0.953 / 不同画面 0.725。前端版本 20261130r。

## 2026-11-30 标签流程与结果管理（优先于上述入口约定）

- 标签库统一为「＋ 新建标签」，移除 vocabMaterialBtn。默认 dinov2/scene/0.8，ID 自动生成，已有预览自动注册当前画面；其他规则仍可选择。已启用标签随智能识别自动调度，参考只需登记一次。
- scanItems 累积已扫描页，按路径合并；selectRecognitionPage 不再清结果。ensureScanResultsRoot/persistScanResults 按根目录用 localStorage 保存结果与 dismissedSuggestions；翻页、关面板、刷新均保留，清空不删除实例标签。跨目录旧结果用 previewScanFile 直接预览。
- scanAcceptAllBtn 只采纳保留结果中未添加的建议，串行提交以保留成功项并支持部分失败重试。removeScanLabel 区分已添加（DELETE /api/tags）与候选（负反馈），均从候选移除并记排除状态，清空后重置；不删除本体库标签定义。
- tagMutationBusy 负责标签写入互斥，syncScanControls 与 recognitionRunning 统一控制按钮；finishRecognition 必须 renderScanResults，避免列表按钮残留 disabled。
- detectors.suppress_duplicate_boxes 类别内 NMS IoU=0.5；本机 object ONNX 输出归一化坐标，face ONNX 输出像素坐标，解码后统一归一化。MODEL_VERSION=v2-nms，ai_box_versions 按 object/face 分开存，避免一个引擎更新误让另一个引擎命中过期缓存。clean_preview_frames 清理旧缓存重复框和错误旧人脸框。
- 验证 tests/test_detector_boxes.py、tests/test_smart_ui.js；浏览器隔离测试自动登记、跨页复用、全部采纳、删除、刷新恢复、手动清空均通过。正式服务需重启，静态版本 20261130v。

- 2026-11-30 补充：候选与已添加标签的删除按钮统一定位到 `.scan-tag-chip` 右上角，素材命中时间按钮留在标签外侧。任务 6 缺少配置时明确提示新建并保存参考画面，避免误报模型未就绪。静态版本 20261130w。

## 2026-11-30 统一非属性标签扫描（最新约定）

- 新增 app/smart_labels.py：engine_labels 自动按 category 分发已启用非属性标签，旧 rule 不再限制默认扫描。scene/object/action 走 CLIP，object 同时走 YOLO，action 同时走多帧；person 中姓名只匹配文件名，通用“有人/行人/人群”等可做存在检测。property 不走统一视觉。
- 新建非属性标签规则 semantic、默认视觉阈值 0.25，描述可选，不要求任何 references。前端 syncVocabFields 隐藏非属性的规则和阈值设置，移除参考图表单和自动登记。属性沿用原规则编辑。
- 常规 UI 移除任务 6；AI_TASKS 仅 clip/object/face/action，前端状态不把未使用的 DINOv2 算成可运行引擎。/api/ai/scan 默认不选 dinov2，显式 legacy engine=dinov2 API 仍可兼容。
- tag_rules 对已启用非属性标签统一做名称文件名匹配与模型分数匹配；禁用词条不会又从同名 #话题生成建议。ai_score_signatures 按引擎/标签保存名称、类别、提示词签名，修改后重算。
- finishRecognition 更新结束摘要并重新渲染控件，避免最后一个引擎跳过时残留“识别中”。结果保留/批量采纳/右上角删除保持。
- 验证 tests/test_unified_labels.py（5 项）、tests/test_smart_ui.js；隔离页面真实 CLIP 无参考识别三段合成素材通过。静态版本 20261130z。

## 2026-11-30 查重刷新恢复

- /api/dedup/scan 支持 background=true，后台任务由 dedup_job 持有；GET /api/dedup/status 可重新获取状态和完整结果，按当前根目录隔离。同步兼容接口 await shield，刷新/断开不取消后台任务。
- 前端 restoreDedup/applyDedupStatus 轮询并恢复结果；localStorage.dedupOpenRoot 记录查重面板，刷新自动打开。任务进行中重复提交接回现有任务；清理同步裁剪服务端结果。服务重启仍清空内存状态。
- 验证：tests/test_dedup_recovery.py（4 项）、tests/test_dedup_recovery_ui.js、既有智能标签 UI；隔离真实 HTTP 两副本查重与结果恢复通过。详见 docs/video-dedup.md；静态版本 20261130aa。

## 2026-11-30 查重进度

- 查重进度回调贯通 cli.scan → web.scan_folder → main.dedup_state.progress，线程安全回主事件循环，按 0.2s 节流。discover/hash/frames/compare/review 五阶段，已完成数量来自实际处理；compare 不枚举完整候选列表来估算总数。
- renderDedupProgress 显示当前阶段进度条（有总量才显示百分比）、计数、相对文件名和已用时；通过原状态轮询恢复。CLI JSONL 不新增进度记录，保持兼容。测试见 test_dedup_progress.py、test_dedup_recovery.py 与 test_dedup_recovery_ui.js；静态版本 20261130ab。

## 2026-11-30 查重清理凭据持久化（优先于旧的重启清空结果约定）

- app/dedup/session.py 原子保存完成结果与完整 Review 身份快照到 .workbuddy/dedup-review.json，启动按当前根目录恢复原 review_id；保留原 stat 身份，清理前仍核验文件和直接保留项。清理后保存剩余关系，避免重启复现已删除项。运行中的查重仍为内存任务。
- dedupFeedback 位于操作按钮上方，失败红字 + toast + 滚动定位，部分失败也明显反馈。
- tests/test_dedup_session.py、tests/test_dedup_trash_ui.js；隔离服务跨真实进程重启后 POST 清理临时文件成功移入 Windows 回收站，保留项仍在，再次重启无已清理项。静态版本 20261130ac。

## 2026-11-30 合并与运行复核

- 合并 main 的智能标签可靠性和复核 UI 更新，保留手动触发、五项进度、统一非属性标签、结果累积/批量采纳/删除和查重进度/持久化清理。
- 修复 engine 参数被忽略、强制识别按钮缺少绑定、单任务失败误报成功、提示词变更后旧分数可用、筛选控件缺少事件、预览状态变量缺失和查重清理后结果落盘逻辑丢失。常规扫描不自动执行 DINOv2，显式兼容入口保留。
- 验证 Windows / WorkBuddy Python：44 项 Python 回归通过（1 项默认跳过的真实模型测试另行启用后通过）；4 组 Node UI 行为检查通过。隔离 8900 页面真实 CLIP 识别三段合成视频，刷新恢复、结果搜索、标签库筛选、独立预览已验证。静态版本 20261130ae。
