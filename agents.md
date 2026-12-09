# AGENTS.md — video-nas-tools 协作指南

> 面向后续参与本项目的 AI Agent / 开发者。记录项目现状、架构、约束与协作约定。
> 最后更新：2026-12-09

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

### 本机启动约束（2026-12-09，优先于下文历史环境记录）

- 当前 Windows 工作区必须使用项目虚拟环境：`I:\workspace\video-nas-tools\.venv\Scripts\python.exe`。禁止使用裸 `python run.py`、PATH 中的系统 Python，或旧 WorkBuddy Python 路径替代；除非已单独验证并明确更新本约定。
- 在项目目录运行：

  ```powershell
  .\.venv\Scripts\python.exe -X utf8 run.py
  ```

- 安装或检查依赖也必须通过同一解释器，例如 `.\.venv\Scripts\python.exe -m pip ...`。缺依赖时先核对服务真实启动命令和虚拟环境，不要向系统 Python 盲目重复安装，不要重新下载已有模型。
- Windows 下 ONNX Runtime DLL 在 Codex 沙箱内可能无法加载，正式服务需在沙箱外运行。后台启动使用隐藏窗口，并确认进程持续运行；若后台启动器不能保持服务存活，使用可持续托管的命令会话。不能只凭启动进程返回成功就宣布服务已启动。
- 启动前检查8899端口及已有进程；已有健康服务不重复启动。重启前检查 `/api/images/jobs`、`/api/tasks`，并通过图片写任务忙锁确认原生删除/合并等操作未运行。保留进行中的扫描及写任务，完成后再重启。
- 停止进程前核对端口对应的PID、启动命令及本项目身份，不能按所有Python进程批量停止。若检查期间PID变化，重新核对。
- 启动后必须验证 `http://127.0.0.1:8899/images` 返回200，以及 `/api/images/engine` 返回 `ready=true`、`engine=dinov2`。若引擎未就绪，明确报告缺项；页面能访问不代表AI环境正常。
- 注意：虚拟环境进程在Windows上可能显示为系统Python的可执行路径，不能仅凭进程的 `ExecutablePath` 判定环境；应结合实际启动命令、父进程/虚拟环境入口与引擎接口验证。


```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements.txt -r requirements-smart.txt
ffmpeg -version   # ffmpeg / ffprobe 必须在 PATH
.\.venv\Scripts\python.exe -X utf8 run.py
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
- 历史环境记录（已被第3节2026-12-09启动约束取代）：当时使用WorkBuddy Python；当前必须使用项目 `.venv\Scripts\python.exe`，正式服务仍需在沙箱外运行。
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

## 2026-12-03 IMAGE_TOOL（独立图片工作台）

- 用户暂停 NAS 部署，新增独立图片管理。`/images` → static/images.html + images.css + images.js；视频 `/` 保留。两页左上角 details 菜单切换，前端版本 20261203a。Pillow 加入基础依赖。
- `app/image_api.py` 注册 `/api/images/*`；`app/image_tool.py` 提供索引、EXIF 方向/时间、CLIP 分类及向量缓存、人工分组、方案、任务与增量日志；SQLite `.workbuddy/image_tool/library.sqlite3` 按绝对根目录隔离。`image_root`/`image_rules` 独立设置；不使用 video tag_store/vocabulary。
- 最新用户选择是**原目录内重命名，并修改图片元数据适配 NAS 顺序**，不是复制到分组目录。分组仅作复核和名称前缀，序号固定宽度补零；支持手动顺序和自定义起始序号。EXIF 时间/标题与文件 mtime 分别勾选，方案完整预览后用户显式执行。
- `app/image_metadata.py` 通过官方 ExifTool 无损更新 EXIF / XMP，追加分组保留原关键词，不重新编码图片；GIF/BMP 只写 mtime。工具可由 VIDEO_NAS_EXIFTOOL 指定；官方源码 + Perl 也支持，开发机工具在忽略的 .workbuddy/tools/exiftool/source，不提交。
- 完整原图备份在图片根目录 `_IMAGE_TOOL/backups/<方案id>/`，排除扫描。执行前复核全部指纹与冲突，逐文件增量日志记录 prepared/written/applied；崩溃后标为 interrupted 并恢复可撤销日志，不自动续写。撤销校验输出与备份，恢复原名称/字节/mtime，改名产物移入回收站；不覆盖后续用户编辑。
- 12 项 tests/test_image_tool.py、tests/test_image_ui.js；隔离服务 8 张合成图实际扫描→改名/元数据→HTTP 撤销，像素与原 SHA-256 已验证；另测 PNG/WebP/TIFF。详见 docs/image-tool.md（含 Immich/PhotoPrism/digiKam 参考）。没有修改真实图片或视频。

最终验收：完整 Python 回归 57 项，55 通过、2 项显式集成测试默认跳过；图片 HTTP/ExifTool 跨进程重启集成单独启用后通过，5 组 Node 行为检查通过。正式 8899 已启用 IMAGE_TOOL，视频根目录仍为 H:\wsj，未设置真实图片根目录；由用户在新页面选择。重启服务前应同时检查 /api/images/jobs，避免中断原图修改任务。

## 2026-12-03 IMAGE_TOOL 简化与 HEIC

- 左侧仅文件目录，移除分组/整理记录/统计；右侧画廊与单行工具栏，次要功能及撤销在「更多」，大图信息折叠。静态版本 20261203b。
- `app/image_codecs.py` 按需注册 pillow-heif；支持 HEIC/HEIF 的元数据、识别、缩略图，`/api/images/preview` 提供 2048 边 JPEG 缓存，大图不依赖浏览器解码 HEIC，原始下载不变。requirements.txt 添加 pillow-heif，ExifTool 支持 HEIC 元数据写入。

## 2026-12-03 图片整理流程（20261203e）

- 本工具仅做识别/排序/改名/元数据整理，日常展示交给 NAS App。目录加载及缩略图增加占位；默认拍摄时间排序（无 EXIF 回退 mtime）。
- scan 按拍摄时间排序；sequence_group 对同目录 EXIF 时间差≤120 秒、CLIP 图像相似≥0.92、前图分类已在当前候选且差分≤0.02 的近似平分类延续前图；手工与文件名命中优先。缓存仍复用向量，结果含 sequence_from 证据。
- IntersectionObserver 接近底部自动追加 120 张；galleryKey/galleryPaths 保持已有节点，识别完成仅更新 data-result 文本，显示分类、完成状态和汇总，刷新从 SQLite 恢复。勿再移除结果文字。

- 验证：14 项图片测试、5 组 Node 检查通过；真实 CPU CLIP 9 张识别/刷新恢复通过，209 张目录滚动由 120 自动追加至 209。正式服务更新前确认用户 2099 张扫描已完成，保留其索引与任务结果，未重新提交识别。

- 真实素材发现 libheif 1.23.7 因 ipco 子项超过 100 拒绝部分 HEIC；包括扩展名为 JPG 的 HEIF。image_codecs 按头识别，元数据回退 ExifTool，预览/向量回退 FFmpeg 网格解码并缓存 2048 JPEG，不关闭安全限制。真实两张原图 SHA-256 保持一致，15 项图片测试覆盖兼容缓存与时间。正式索引保留原有 2099 条结果，新增可读文件等待用户点击识别。

- HEIF 元数据索引按 40 张调用 compatible_metadata_batch，避免数百张照片逐个启动 ExifTool 导致长时间等待。16 项图片测试覆盖批量读取、缓存复用。

最终本机复核：2922 张可读、读取错误 0，保留已识别 2099 张；新增 823 张等待点击识别补齐。未自动启动识别，未修改用户图片。

## 2026-12-03 图片相似分组（优先于旧内容分类，20261203g）

- 常规 IMAGE_TOOL 不再执行语义类别识别。image_similarity.py 优先 DINOv2、可回退 CLIP 图片向量，按拍摄时间扫描；同时比较首图/中心，默认阈值 .88 可调，不按名称或文字提示词分类。扫描只读。
- library 返回 similarity.groups；按组展示，单张独立。每组确认生成服务端校验的 first_seq 方案，默认首图 stem_00001、1 秒排序时间间隔，确认后原位改名+元数据写入+完整备份。修改前展示完整方案。
- records kind=similarity 不得混入 jobs；组确认/撤销同步路径和指纹，重新分组保留已确认组，避免重复改名。旧规则分类 API/函数仅兼容，UI 移除规则和标签编辑。
- 测试覆盖时间顺序、只读扫描、链式误合并、持久化、确认改名/EXIF/撤销、确认后重扫保留、冲突和源变化、缺模型失败。真实 DINOv2 6 图分成两个 3 图组，浏览器整组确认/刷新通过，HTTP 撤销 SHA-256 一致。

- 本轮完整回归 66 项（2 项默认跳过）及 5 组 Node 检查通过；追加的多次重扫/撤销记录排序测试、分组 UI 追加和预览检查通过。真实 6 图 DINOv2 分两组，整组执行后刷新状态保留，HTTP 撤销原图 SHA 一致；未对用户素材执行分组或改名。

## 2026-12-03 手动合组、时间条件、200 张测试范围（20261203h）

- 工具栏「合并所选图片」调用 POST /api/images/groups/merge，只移动选中成员至新手动组，原组保留其余；不改原图，随后按组确认才写文件。手动组含 method=manual，刷新/重扫保留；合组 Task 由 active 跟踪防并发修改根目录/扫描。
- scan time_window=0/10/60，time_basis=created/capture；默认 created+10。Windows birthtime 为创建时间；缺失时回退 EXIF/mtime，不拿 Unix ctime 当创建时间。同目录/时间来源、全组跨度<=阈值才按时间合并，与视觉相似度为 OR。组标注时间或手工来源。
- TEST_SCAN_LIMIT=200 服务端硬限制，按时间排序截前 200，job.total同范围；record/results 返回扫描数量/目录数量/上限，UI显示。后续改 None 恢复全量，当前不自动翻批。目录浏览仍可列全。
- applied 在历史组内映射路径，保持手动拆分后成员唯一；撤销从完整备份恢复且哈希一致时刷新更早 action 的输出指纹，支持已确认组再合并后连续撤销。动作目标 JSON 索引避免逐项全表查找。
- 验证10项分组测试及5组 Node；205输入只调用模型200次，真实 DINOv2 六图关闭时间2x3、10秒1x6，跨组各选1张合成新2张组且原组各余2，原图字节未变。

- 最终回归 71 项（69 通过、2 项默认跳过），5 组 Node 检查通过。正式服务启动后 settings.scan_limit=200，用户此前已完成的 2922 张分组结果保留，未自动重扫或写入用户图片。

## 2026-12-04 图片点击选择、框选、组全选与删除（20261204a）

- 图片/文件名点击仅切换选择，不调用 inspect；原拖拽排序交互改为 pointer 框选。5px 阈值、矩形交集、pointer capture、Ctrl/Shift 追加、Esc/pointercancel 恢复，结束后短暂抑制合成点击。选择不参与画廊 DOM key，controls 原位同步卡片、复选框和组按钮，避免框选时重绘。
- 每组 data-select-group 支持全组全选/取消（含未加载成员），已确认组只禁用重复确认，仍允许图片和组选择。
- 顶部 trashButton + HTML trashDialog 核对清单；POST /api/images/trash 跟踪 active，先对整个清单校验路径/指纹/重复/备份保护，send2trash 后核对文件消失。成功清索引/向量/历史组成员，部分失败仅保留失败项勾选，不永久删除。
- Node 检查与后端测试覆盖选择/框选/确认组/部分失败/无效回收站/越界和源变化；隔离 IAB 浏览器验证真实点击、已确认组全选、拖动框选两张及真实回收站清理通过。测试仅使用 .testdata/image-selection 的合成图。

- 最终验证：74 项 Python（72 通过、2 项默认跳过）与 5 组 Node 检查通过；正式服务 API/静态版本已更新，扫描上限仍 200。真实回收站测试仅移走隔离合成图 2 张，用户素材未删除。

## 2026-12-04 仅视觉分组、70%（最新约定，20261204b）

- 删除 image_similarity.time_key/time_group 和 ScanRequest 的 time_window/time_basis，图片 scan 仅按拍摄时间排序、首图与中心的余弦相似度合组，默认阈值 .70。旧时间规则不再执行，旧结果提示重新扫描。
- UI 删除时间设置，浏览器 imageSimilarityDefaultsVersion=20261204-70 一次性把旧保存阈值迁移为 .70，此后用户自选阈值仍可保存。保留手动组/已确认组及服务端 200 上限。12 项分组测试和 Node UI 检查通过。

## 2026-12-04 异常 HEIC 元数据与直接操作（最新 20261204c）

- image_metadata.write 按文件头识别伪装成 JPG 的 HEIC，用独占 .heic 工作副本写入后替换工作文件，避免 ExifTool 误选 JPG 写入器。仅在明确 Bad IFD1 directory 时删除损坏缩略图目录重试，不清其他元数据；回读三个 EXIF 日期核对，不能只凭 updated 判断成功。
- 用户授权移除二次确认：reviewGroup 一次点击创建服务端方案并提交 execute，忙锁防重复；deleteSelected 直接提交快照路径/指纹，不弹 trashDialog。保留备份、冲突/指纹校验及系统回收站。
- 真实出错原图仅复制到忽略目录验证：像素相同、三个日期/标题正确，原文件哈希未变。合成伪装 HEIC+错误 IFD1、失败工作副本清理有回归；隔离浏览器一键两图整理和直接回收站删除通过。

## 2026-12-04 历史错误提示与 Live Photo 核查（20261204d）

- restoreJob 不再在刷新时把持久化失败记录重新 notice；历史失败仅在进度标题/tooltip 明确标注。当前 pollJob 先刷新目录再展示新错误，避免 refresh 抹掉错误；notice 增加关闭按钮。
- 用户实际三对 Live Photo 的 HEIC（JPG 后缀）与同名 MOV ContentIdentifier 一致；已修复元数据的测试副本仍保留配对标识。当前仅静态图流程，MOV 联动改名/写时间/删除未实现，不得宣称完整支持 Live Photo。此轮只核查与修提示，未修改用户配对素材。

## 2026-12-04 50% 与创建时间 3 秒（最新约定，20261204e）

- 默认阈值 .50，迁移浏览器旧值的版本为 20261204-50-create3。CREATION_WINDOW_SECONDS=3，created_timestamp 只取 st_birthtime，不用 Unix ctime 或 mtime 替代。
- creation_group 仅同目录且全组最早/最晚跨度≤3秒，与视觉条件 OR；追踪 creation_min/max，缺失 birthtime 的组不能通过时间条件接纳文件。按拍摄时间扫描，200 上限与已确认/手动组保持。
- 14 项分组测试和 Node UI 检查通过，覆盖 3 秒边界、跨目录、缺创建时间、0/3/6 秒不链式合并。

## 2026-12-04 左侧预览/相似模式（20261204f）

- 移除 goRoot/goParent/folderNavigation/scopeName，默认 state.mode=preview；setViewMode 仅重置渲染缓存/显示批次并 render，不调用 API 或扫描，保留选择。相似模式展示已有分组，无结果时提示；startScan 显式切到相似模式。底部选择目录保持。
- Node 模式/无网络/选择保留/旧 ID 移除检查通过；IAB 浏览器普通图片→分组→普通图片切换通过。仅静态变更，不需后端重启。

## 2026-12-04 框选默认累加（20261204g）

- selectionStart.base 始终复制 state.selected，不再依赖 Ctrl/Shift。连续框选累加，重复覆盖不取消，取消本次框选恢复 original；Node 回归覆盖两次不带修饰键框选和重复覆盖。仅静态修改。

## 2026-12-04 移除创建时间规则（最新，20261204h）

- 按用户测试阈值要求删除 created_timestamp/creation_group 和扫描中的时间分支，仅首图/中心视觉分数判断，默认 .50 不变。保留拍摄时间扫描顺序、200上限、手动及已确认组。旧结果标记为需重新扫描，不自动写用户文件。

## 2026-12-04 全画面与九宫格（最新，20261204i）

- `app/image_features.py`：DINOv2 完整画面+3×3 区域，等比补边不中心裁剪，10×384 描述，batch=2。缓存签名 `dino-full-grid3-v1|模型版本`，与旧向量隔离。整图/同位置/双向跨位置区域覆盖分别 .55/.15/.30，不以单块最高分决定归组。
- `image_similarity.choose_group` 支持区域矩阵及 CLIP 单向量，组中心逐区域归一化，保留首图/中心防串组。记录及手动合组保留 algorithm。默认 .50、前200张、仅点击扫描执行、手动/确认组保留均不变。前端说明与资源版本更新。
- 新增 `test_image_features.py` 5 项及扫描贯通 1 项；图片回归、Node UI 检查通过。`evaluate_image_grid.py` 对用户206张做只读标签重放，仅写缓存/忽略报告；分组整体改善有限，不能宣称解决了同套内容关联，详细指标见 docs/image-tool.md。29组/206张人工结果未改。
- 当前旧 WorkBuddy Python 缺 uvicorn；本次改用项目 `.venv/Scripts/python.exe`（Python3.12，onnxruntime1.32已验证），已按 requirements 补齐 pillow-heif1.9。Windows ONNX DLL仍需沙箱外运行。服务8899，确认任务空闲后重启加载新算法。

## 2026-12-04 相似分组参数化（最新，20261204j）

- `app/image_similarity_settings.py` 用 Pydantic 统一校验 threshold/grid_size/三项权重/group_check/scan_limit/inference_batch。默认 .50/3/.55+.15+.30/both/200/2，存 settings.image_similarity。移除 TEST_SCAN_LIMIT 常量，0表示全量，上限值1～10000。图像输入224/向量384保持固定。
- GET/PUT `/api/images/similarity-settings`，图片settings附参数及默认值；保存不扫描，忙时409，非法值422。POST scan可选完整parameters，未传读取保存值；兼容旧threshold覆盖。scan入口冻结参数，每个任务/结果落快照，手动合组继承最近自动扫描快照。
- 分块支持2×2/3×3/4×4，cache signature只按提取几何+模型区分，默认3×3沿用上一版缓存。权重/阈值/组检查可复用特征，中心按区域归一化。CLIP仍为整图余弦。
- 「更多操作→相似分组设置」展示八项参数、权重总和校验、恢复默认及保存。后端持久化替代localStorage阈值，保存后点击扫描才生效。Node覆盖保存/非法权重/失败保留旧值/恢复仅编辑表单；参数Python及真实隔离HTTP+ONNX 2×2/4×4、batch3/8、重启恢复通过。正式服务空闲后重启；浏览器验证默认参数保存成功，未重扫或覆盖用户手动组。图片回归44项通过（2项集成默认跳过），真实网格HTTP集成另行启用通过。

## 2026-12-04 分块阈值与校准（最新，20261204k）

- 新参数block_threshold=.25、block_match_ratio=.55、block_thresholds=[]，允许按位置覆写(null继承)。跨位置(i,j)采用max(t_i,t_j)；低分局部归零但按全部块数平均；双向匹配覆盖都达比例才允许归组。0阈值/0比例/空覆盖可复现旧计算；CLIP不适用局部门槛。特征缓存不变。
- 校准读取最新人工快照，整组排除IMG_5912和IMG_5626_00001共50张，仅用余下21人工组127张。保留用户25/40/35权重、head和.50总阈值。初值.25/55%已保存；未自动重扫或覆盖28组206张结果。统计、候选、5折整组隔离及实际流程回放见tests/calibrate_image_blocks.py和docs/image-tool.md，独立组验证尚未证明稳定提升，不宣称普遍准确率改善。
- 设置面板增加共享下限、最低比例及按行排列的逐块覆盖，切换网格清空表单覆盖值；合法性、继承/对称性/多对一拒绝/JSON有限值、缓存与持久化有回归。48项图片测试(2跳过)、Node通过，真实HTTP+ONNX及跨进程重启单独启用通过；排除前缀规则另测。浏览器核对初值与九宫格覆盖输入，正式8899已重启加载新规则。

## 2026-12-04 独立分块与后续批次（最新，20261204m）

- UI直接展示每块独立必填阈值，不再有共享下限控件或空值继承；保存完整4/9/16项数组，迁移保留已有独立值。旧block_threshold仅API兼容，新界面不使用它控制匹配。用户权重与已有分组保持。
- 预览=全部；相似=待复核自动候选/单图/未分组；新增已分组=有效人工组/已确认组。模式切换不发请求，筛选/全选/无限加载按当前模式范围。
- scan先排除有效手动/确认成员再取最多200待处理图片，保留批次外自动结果；部分旧自动组剩余成员独立ID避免与新组冲突。无额外扫描游标，未人工复核候选仍会参与下一次。进度/结果增加skipped/pending/remaining_count；0待处理正常完成。
- 220文件回归验证跳过15→扫描200→人工整理后只剩5；模式和独立阈值Node通过。隔离真实HTTP+ONNX验证手动两张后只处理第三张及重启恢复。正式服务空闲后重启，未自动扫描用户素材。

## 2026-12-05 相似模式与批量确认（最新，20261205a）

- 相似模式重新包含人工组/确认组，只移除这里的单组确认按钮；已分组仍仅人工与确认组。模式进入gallery key，避免按钮随模式切换残留。
- 已分组工具栏batchConfirmButton按完整图片勾选挑选manual+proposed组，部分组选中/已确认组不进入批次；现有组全选及顶栏全选可用于批量选择。不增加二次确认。
- POST /api/images/groups/confirm通过active锁启动单一organize任务；batch_plan校验最新结果/全部源/目标冲突，images.plan可_persist=False构建子组方案，汇总为一条完整备份/任务/可撤销记录。applied支持similarity_group_ids，整批确认及撤销同步所有组，逐组独立首图命名和编号。
- 单元与隔离真实HTTP验证多组改名、元数据、跨重启确认状态及完整字节撤销；Node验证模式按钮、完整组选择和跳过已确认。正式服务空闲后重启，未确认/重扫用户素材。

## 2026-12-05 已分组包含自动组（最新，20261205b）

- isListedGroup统一已分组/批量资格：confirmed，或proposed且manual/自动similarity多图组。自动单图、未分组、失效组不进入。batch_plan同步允许自动多图组；确认后原扫描跳过规则自然生效。
- Node验证自动多图显示并可批量、自动单图/未扫描隐藏；后端测试改为自动多图+手动单图混合确认与完整撤销。保留相似模式无确认按钮，未对用户原图执行确认。

## 2026-12-05 预览与待确认列表分开（最新，20261205c）

- 左侧顺序similarity/grouped/preview；preview仅confirmed有效成员，grouped仅proposed的manual/自动多图组，确认后不再显示于grouped。
- grouped按全部筛选结果渲染，不受galleryLimit限制，隐藏loadMore，图片仍loading=lazy。相似与预览保留滚动批次。Node验证150张全量渲染、确认状态范围和导航顺序，未对用户素材确认/扫描。

## 2026-12-05 已分组全部确认（最新，20261205d）

- confirmAllGroupsButton仅grouped显示，无需勾选，对当前筛选列表命中的全部待确认组提交既有/groups/confirm；命中组以完整成员确认。与所选批量入口共用submitGroupConfirmation及busy锁，不增加二次确认，备份和整批撤销沿用。
- Node覆盖无需选择、确认组跳过、空筛选及隐藏、筛选命中不拆组。仅静态变更，刷新生效；未对用户素材执行确认。


## 2026-12-05 隐藏确认组、性能与参数复盘（最新，20261205e）

- similarity与grouped均不显示confirmed成员，仅preview显示；images.html资源版本20261205e。
- batch_plan共享一次library索引；plan增加可选_indexed。head/center只计算对应分。元数据用ExifTool -execute同进程写入/三日期回读，已验证metadata_hint用于索引刷新，历史方案回退完整探测。publish_exclusive仅对准备好的临时文件使用独占硬链接/解除临时链接，失败回退独占复制，备份仍完整复制。
- 冻结确认快照14c4831ed03f4ee2a5b8806bb9556188，排除IMG_5912/IMG_5626_00001后45组330张，30组训练/15组留出，339次回放覆盖全部参数及九块单独阈值，133张子集比较2/3/4网格。训练选择候选留出F1仅.6290→.6306，保持用户当前全部设置，不强行应用。
- 候选、性能和全部对照在.workbuddy/analysis/confirmed-20261205；细节/局限/复现见docs/image-tool.md最新章节。写入测速只用副本并校验原图哈希，未对用户照片扫描/确认/撤销。6组方案准备18.06→3.13秒；3张副本完整写入6.01→4.87秒，小样本不外推整批速度。


## 2026-12-05 16块差异与中间/周边快捷规则（最新，20261205f）

- 参数新增center_priority/center_threshold/center_match_ratio与edge_priority/edge_threshold，默认关闭新规则。中间竖条（4×4第2/3列8块）达标快捷匹配，否则外圈12块任意高相似对达标，再否则原全画面；两者各自遵守位置阈值，both仍需首图/中心分别达标。不做人脸身份特征。缓存几何不变。
- 4×4全330张冻结回放，三轮每块九个候选，660次含复核评估。16块训练选择仅四处改值，留出F1与原配置均.6148；周边.95较稳，试用双规则.65/75%+.95的观察F1.6327，属于看过留出后的探索，未覆盖用户设置。
- 参数面板新增载入16块对照方案，仅填表；保存后点击扫描生效。保留用户其余权重。首次仍提取全部区域；本批纯匹配双规则比基线慢，不能宣称整体提速。
- docs/image-tool.md有矩阵、全部方案/中间周边对照及边界；忽略分析目录center-grid4-20261205包含冻结manifest、full-grid4.npz、comparison.json、trial-preset.json。测试只读原图/写缓存，服务空闲后重启。


## 2026-12-05 五级规则（最新，20261205g）

- app/image_matching.py集中执行five-stage-v1，按级跨全部候选判定：central同位置≥center_min_matches（当前3，可4）→perimeter外圈任意跨位置一对≥.90→offset当前任意块与前一张有效待扫描图片任意块≥.90并加入前图组→text底部文字相同且整图向量余弦≥.40→原全画面回退。首图/中心检查仅限最后回退；本次启用四快捷规则。
- 保留双方独立位置阈值。旧中间平均阈值/比例字段仅兼容读取，不影响新中间计数；UI换成最少块数，新增偏移/OCR参数。载入五级规则只填表，不自动保存/扫描，当前16块阈值及权重保持。
- app/image_ocr.py惰性RapidOCR3.10，本地包内模型，不上传图片；方向校正后底部30%含右下角，可信度.75/至少2字符，正规化后完整行相同。缓存含文件指纹/裁剪/模型，空结果也缓存；仅前三规则未命中且有整图.40候选才OCR，失败记录rule_warnings并提示。
- 版本/顺序/参数快照及每图matches证据落盘，确认/撤销迁移证据文件路径。规则规格docs/image-similarity-rules.json，历史与完整边界在docs/image-tool.md最新节，变更前设置快照在忽略analysis/five-stage-20261205目录。
- 当前项目.venv已安装rapidocr3.10及opencv等依赖，新增requirements-smart条目。图片回归、前端、真实本地OCR/隔离HTTP检查；未对用户素材扫描/确认/撤销。资源版本20261205g，服务空闲后重启。


## 2026-12-05 中间计数下限（最新20261205h）

- five-stage-v2，中间计数要求同位置score≥max(center_block_threshold默认.60, 两块位置阈值)，再至少3块。新增参数面板字段，旧结果不自动重算；其他规则保持。
- IMG_6360缓存复核：对IMG_6316仅1块，对IMG_6323仅2块，按原扫描其他开关均未归组。规则规格/文档更新，单元及Node通过，空闲重启加载；无原图或组记录变更。


## 2026-12-07 自动结果全部重算（最新20261207a）

- scan保留有效manual/proposed及confirmed；所有其他旧结果成员重新归组，移除批次外旧自动组carried逻辑。scan_limit只限制新增未扫描图片，旧自动重算不占名额，任务可超过200。记录automatic_rescan_count/new_scan_count，UI说明和统计同步，特征缓存复用。
- 后续matches记录reference，确认/撤销迁移reference/previous；merge保留rule_version/rule_order等元数据。IMG6671/6857原参照6661而非后来变更的6665：分别text（整图.727）和central三块.606/.623/.676；fallback也>.50。本次不改参数或旧结果。
- docs最新节记录核查来源和语义变化。自动超上限强制重算/新旧范围及保护、参数/Node/真实HTTP测试通过，空闲重启，无用户素材扫描或写入。


## 2026-12-07 最近200张复核与颜色复核（最新20261207b）

- 快照32825bce716147d488007f4e24c631bd、实际扫描5669b9746aa64a1db3d028978825f0cf，200张39组（人工158张21组，其余42张较弱标签）。离线回放当前FP739/TP349/F1.4079，主要直接错入来自central54次、offset11、text9；水印跨9组。单调参数容易拆正确组。
- 新app/image_color.py，方向校正后中部25%-75%宽/15%-85%高HSV12x4x4 sqrt直方图，vectors独立签名缓存。color_guard/color_similarity_min新增UI与持久化，所有五级候选均须与首图颜色过关（当前.60），不能单凭颜色接受；偏移首图约束避免串联，过滤后索引/OCR加载器映射正确。
- five-stage-v3-color，颜色.60全批FP356/TP364/F1.5421，人工F1.5195，分组隔离留出不变；选择探索，未证明未来准确率。保留原16块/权重/门槛和手动组。学得10特征配对模型仅离线，15模型排除两端组OOF F1.686，不上线/不自动改人工结果。
- 研究脚本tests/study_recent_groups.py，分析输入/特征/报告在忽略analysis/recent-manual-20261207；docs/image-tool.md最新节包含所有方案/边界，规则JSON更新。72项图片回归（3跳过）+真实HTTP/Node检查，服务空闲重启加载，无生产扫描/确认。


## 2026-12-07 已分组显示自动单图（最新20261207c）

- isListedGroup纳入有效proposed的manual/similarity非空组，自动单图也显示/可单独、所选、全部确认。batch_plan同步允许自动单图；未扫描/失效/已确认仍排除。确认后按既有规则整理并保留备份撤销，不自动确认用户素材。
- Node范围及单图按钮测试、自动多图+自动单图真实文件批量确认撤销单元通过。已有结果无需重扫，资源版本20261207c，空闲重启。


## 2026-12-07 确认组智能保留名称（最新20261207d）

- 组确认images.plan(_smart_names=True)，单图保持原名，数字模板相同且编号组合唯一的多图也保持（可缺号/不同扩展名）；其他组first_seq。numbered_names忽略数字位数/固定文本大小写、保留实际原路径及扩展名大小写；不重排组内顺序。
- 元数据排序/备份/撤销仍执行，普通显式整理命名保持。plan有naming_policy/renamed_count，批量逐组决定。Node/单元/真实HTTP文件副本回归，确认和撤销原字节，未改用户文件；资源20261207d，空闲重启。

## 2026-12-07 确认分组性能

- image_metadata.batch 在线程内惰性复用一个 ExifTool stay_open 进程；每图写入及 EXIF 三日期回读保留，stdout 编号 ready / stderr 随机标记分隔，超时或退出停止并清理进程。换行参数退回 argv，不跨批次共享进程。
- copy_exclusive(digest=True) 复制备份时计算 SHA-256，仍 fsync。execute 复用 SQLite 连接，prepared/written 独立提交；applied+索引+进度同事务，索引失败 written 日志仍支持完整撤销。取消每图开头重复进度提交。未并发写入或改变元数据/命名规则。
- 生成6张1200×800 JPEG，三轮中位数10.8171→5.6228秒（约-48%），日期与完整哈希撤销均验证；不外推真实全库/HEIC/NAS。复现 tests/benchmark_image_confirmation.py --label optimized，报告 .workbuddy/analysis/confirmation-performance-20261207。图片回归及隔离HTTP跨重启通过，未改用户原图。仅后端，空闲后重启，无需bump静态资源。

## 2026-12-07 确认分组后续优化（20261207e）

- prepared_batch 默认两槽（settings image_confirm_workers=1/2），各槽独立复用 ExifTool，仅并行准备备份/工作副本；主线程按顺序提交恢复屏障、发布、更新索引。窗口最多两张，失败等待工作结束再清临时文件；已发布项保留完整撤销，其他原图不变。共享备份父目录预先串行创建，避免 Windows realpath 缺失父目录并发创建时前缀误报。
- 伪 JPG/HEIC 直接准备 .heic 工作副本，避免额外别名复制，目标名/原图备份不变。selected_index 只检查选择项，继续禁止备份/缓存/越界/符号链接，不全目录扫描生成方案。
- POST /api/images/jobs/{job_id}/changes 接收当前列表 paths 返回变化图片/路径映射/分组；成功确认增量更新，未变化文件用缓存，不发现外部新增，手动刷新仍全量。异常/旧接口/失败任务回退全量；前端请求版本与根/子目录保护。撤销菜单批量读取 action 摘要。
- 18张生成JPEG，两轮中位数串行19.0331→双并行14.5356秒（约-24%，小批次无稳定收益）；2907张真实库只读索引三轮中位数2.2336秒，选18张0.00646秒（范围不同，仅目录检查）。新 benchmark 参数 --workers/--photos/--repeats，报告忽略 analysis/confirmation-performance-20261207。不外推 NAS/HEIC，也未确认用户图片。
- 82项图片回归（3跳过）及额外真实HTTP跨重启/增量/撤销、Node通过；静态20261207e，空闲后重启。

## 2026-12-07 新200张复盘与近远景（20261207f）

- 冻结 d1197771c5f64f338077e0d86d06319d / 扫描 bcca642b52ee4a4c9e77d246c94444f7：200张40组，人工102张20组。与原recent-manual200张39组对照；已确认旧文件经actions源/目标指纹链定位，排序仍用原时间。两批不含需排除的5912/5626整组。
- tests/study_scale_groups.py 做177项回放（含16块分别调整和96尺度组合）。新批按组141训练/59留出；无稳定逐块改善。降低总阈值.45旧批FP356→440，不应用；颜色.65/偏移.95也存在跨批退化。权重.4/.3/.3 + 周边.93 + 保守尺度，两批F1 .6586→.6840、.5421→.6233，FP197→179/356→340。组合仅供「载入本轮对照参数」填表，保存后手动扫描；不直接覆盖用户权重。
- image_scale.py 11个EXIF方向窗口：四象限、中心半/三四幅、中心半/三四宽竖条、上中下半高横条。整图与窗口双向DINO内容相似，six-stage-v4-scale放在offset之后OCR之前。参数 scale_priority / scale_threshold=.80 / scale_global_min=.50 / scale_min_gain=.10，沿用共同颜色.60，原4×4全部保留。库默认关闭，本地新增开启保守尺度，其他参数不变；不做人脸身份特征。
- 尺度是单独文件指纹+窗口+模型签名缓存，lazy在前三条和整图门槛之后；失败warning回退。记录scale_algorithm、方向/窗口/box/全图/局部分/增益/reference，改名迁移reference。首次额外最多11视图，非提速承诺。SDQR6273/HNEH4187全图.58419、左下局部.84882、增益.26463、颜色.69231命中；新批只保守规则找回2对，不增加FP，旧批分配不变。
- 报告 .workbuddy/analysis/reviewed-scale-20261207；选型看过完整数据，留出/旧批只作探索验证，非未来准确率。旧研究目录原报告不覆盖，只新增尺度缓存/lineage。生产choose与离线两批分配核对一致。88项回归4跳过，额外真实ONNX尺度裁剪/缓存/源哈希与HTTP参数重启、Node通过。无用户扫描/确认/重命名，静态20261207f，空闲重启。


## 2026-12-07 参数弹框收起（20261207g）

- 浏览器复现保存后 rulesDialog.open=false，但 moreMenu.open=true 残留。showRules 先收起更多菜单，成功保存关闭弹框和菜单，再独立更新扫描提示，辅助UI异常不阻止关闭。验证失败仍保留表单和输入。
- Node及真实浏览器验证：打开设置菜单收起；成功保存两层均关闭；权重总和错误保留弹框、提示和输入。仅静态修改，资源20261207g，刷新生效，无需重启。


## 2026-12-07 全量相似扫描（20261207h）

- SimilarityParameters.scan_limit 默认0，当前本地保存值也改0；前端默认值/说明同步。0表示当前目录范围内全部待处理图片，包含子目录沿用现有开关，手动/确认组继续保护。显式指定小批上限API仍兼容。历史200张结果保留，在范围提示标明上次/下次，不自动扫描。
- 205张默认全量及显式小批兼容、参数、Node回归通过。静态20261207h，空闲重启加载后端默认；其他阈值/权重保持。


## 2026-12-07 扫描历史与默认模式（20261207j）

- 页面启动、刷新按钮和切换目录加载完成后，有相似结果且有未确认成员（包含相似模式中的未扫描图片）则进similarity，否则preview；普通操作刷新保留手动选择的模式。
- image_history.history从所有scan记录按根目录去重，跨重启保留，缺失目录仍可删除。左侧扫描历史可点击切换，沿用设置保存和加载流程，不自动扫描。
- DELETE /api/images/history/{id}以历史ID校验，仅删除该根目录records/images/actions及独占vectors/OCR/预览缓存，清掉撤销记录；原图、确认后文件名/元数据、_IMAGE_TOOL/backups不改。重叠目录共享缓存保留。删除当前根目录后清空image_root并取消选择，防止立即重新建库。UI有明确清理确认。
- 新image_cache_files登记缩略图/HEIF兼容预览归属；旧缓存由索引/向量/分组/操作指纹追溯。所有磁盘删除只允许应用thumbnails/heif_previews内文件，不递归删除媒体目录。删除时active互斥，等待library读取和4个缩略图生成槽位。
- 92项回归4跳过，额外隔离真实HTTP跨目录恢复/清理/源哈希，Node默认模式与历史切换删除通过。嵌套共享缓存、异常缓存路径、原图及备份不变有测试。静态20261207j，空闲重启。


## 2026-12-08 合并后局部刷新（20261208a）

- mergeSelected直接采用groups/merge返回的结果，复用现有图片元数据，不再GET全库或重置galleryLimit。group renderer按组头/可见成员与指纹复用DOM，先移除消失组，只重建受影响组并插入新合并组；未变组和缩略图不重建、不移动。无限追加仍按前缀追加，变少/重排正确更新。
- 合并前保留可见未选图片作为滚动锚点，完成后补偿位置；预览模式也复用未变卡片。API失败保留选择/已加载页数；旧响应缺groups时才回退读库。扫描范围提示用updateScanScope共用，不触发扫描或确认。
- Node400图加载360后跨组测试：只一个merge请求、limit360不变、未变组同节点、仅新组插入、滚动补偿及失败保留通过。隔离真实浏览器400图第三页合并后360卡片/剩余40保持、无loading、仍在p0298附近。只操作临时测试库，未改用户分组/图片。纯前端静态20261208a，刷新生效，无需重启。


## 2026-12-08 删除所选性能（20261208b）

- trash_images默认send2trash按最多100路径一批调用系统回收站；全量预检+每批指纹复核保留。原生批次异常时根据文件实际存在性识别成功项，只对未移走且未变化项单独重试；失败项返回错误，不删除替换文件，不退回永久删除。trash_fn单文件注入兼容。
- remove_paths改为单连接/事务批量UPDATE最近30个相似快照，保持rowid/历史顺序；project_results共用于常规读取和删除响应，直接返回剩余分组，不遍历目录。删除API与library_lock互斥，active忙锁仍在。
- 前端删除成功本地移除成功项，复用返回分组及未变DOM，不GET全库、不重置分页，滚动保持；失败继续勾选。处理中按钮显示移动数量。
- 复制30条实际快照、模拟移除44条路径，三轮记录更新中位数8.4780→3.3135秒（约-61%，不含OS回收站和UI），输入和报告在忽略analysis/delete-performance-20261208；未改真实分组/文件。105临时文件正常批次为100+5两次调用；部分失败/替换文件保护/无操作失败、接口投影和Node通过。95项全图片回归4跳过+新增接口单测通过，隔离HTTP确认撤销通过。静态20261208b，空闲重启。


## 2026-12-08 防止远距离旧组吸入后续图片（20261208c）

原候选遍历全部已创建的自动组，靠后图片可能命中早期组的快捷规则，抢在更合适的近期组之前。只读检查中，IMG_9174.PNG 通过周边规则进入 IMG_7765，该组上次加入成员与当前图相隔625张待处理图片；长距离关联并不全部代表错误，但说明原规则缺少候选范围约束。

新增 candidate_lookback，默认20，可在相似参数中调整；0恢复不限。按拍摄顺序处理时，只比较最近20个待处理位置内仍有成员加入的组，之后再执行原六阶段规则和颜色复核。每次加入推进组的活动位置，连续长组不受20张组大小限制；205张连续相似图仍为一组。窗口单位为本次待处理序列位置，不是秒数、组数或扫描上限，不按时间接近直接合组。scan_limit仍为0全量。跨较大间隔重复出现的内容可能拆组，可增大窗口或设0。

两批各200张已有复核结果，在其他当前参数不变时比较0/10/20/30/50/75/100/200。不限→20：较新批次图片对F1 0.6840→0.7225，误合图片对179→128；前批0.6233→0.7766，340→171。10和20相同，选择20给连续组留余地。这是已观察样本的探索性回放，部分原自动组属于弱标签，不代表未来准确率。报告 .workbuddy/analysis/candidate-window-20261208/reviewed-batches.json；没有修改源图片或真实分组。

规则版本 six-stage-v5-recent；命中证据增加 candidate_lookback/candidate_count/candidate_age。生产匹配与快速回放在两批0/20/50的分组一致；100项图片测试4项opt-in跳过。参数保存与刷新不扫描，只有再次点击相似分组才重算未手动/未确认的自动组，保护已有人工与确认结果。静态版本20261208c，后端需空闲重启。


## 2026-12-08 参数弹窗固定操作栏（20261208d）

相似参数表单改为标题、独立滚动内容、底部操作栏；弹窗内始终显示载入对照参数/恢复默认/保存参数，窄屏按钮可换行。仅静态布局修改，Node交互回归通过；刷新页面生效，无需重启服务。


## 2026-12-08 预览模式查看已有组并继续分组（20261208e）

预览模式改为包含全部图片，工具栏增加默认开启的「显示已有分组」开关。开启时复用分组容器显示自动、手动、已确认组，未分组使用无标题/边框的原卡片网格；关闭全部平铺。不增加确认按钮，保留组全选、点击/框选与跨组手动合并，包括已确认图片。模式切换/显示开关不提交扫描或写文件；合并仍走原接口、局部刷新与分页。已分组/相似模式的确认筛选不变。Node验证已确认组与未分组同时显示、不重复、可共同选中合组、模式切换无请求。静态版本20261208e，刷新生效无需重启。


## 2026-12-08 已确认目录迁移到 NAS（20261208f）

工具栏「更多 → 迁移到 NAS」，填写服务端可访问的目标父目录（Windows UNC共享或映射盘），检查迁移范围后点击开始。目标为父目录/当前目录名，已有同名目录拒绝覆盖。默认整体迁移：递归检查全部可索引图片均已确认，无读取错误、无索引截断；不受当前搜索、显示模式或包含子目录开关影响。配套MOV、其他文件、空子目录和_IMAGE_TOOL备份全部计算并迁移，含链接/目录联接的树拒绝，源目标互相包含/应用数据库所在目录拒绝。

app/image_migration.py：预览只写本地清单，不创建NAS目录、不删除源文件。执行前复核分组版本及目录指纹，独占创建目标；逐文件暂存复制、SHA-256校验、保留修改时间并发布（不覆盖）。全部复制完成后再复核源目录新增/变化与全部副本，随后逐文件校验、移除本地原件；不递归删除源目录，只移除已空的目录。大文件复制按字节更新进度。图片内部EXIF/XMP保持原字节，文件创建/入库时间仍取决于NAS。

迁移清单migration_manifest及任务migration持久保存在本地SQLite，清单不混入普通任务列表。失败/重启中断可打开迁移弹窗点击「继续上次迁移」：只复用本任务拥有且哈希一致的副本；复制阶段失败保留全部本地原件，清理阶段失败时完整副本已存在，继续前重新核对。目标文件被修改或冲突时停止，不覆盖。迁移任务不提供一键撤销；原整理撤销日志未迁入新根目录，完整图片备份随目录搬迁。

成功后复制当前确认分组与图片索引到目标根目录并更新指纹，生成目录历史，切换当前路径到NAS；旧路径历史仍可看到但已离线。特征/缩略图缓存按新路径按需生成，不复制旧路径向量。不会自动执行任何真实迁移。API为POST /api/images/migration/plan、/migration/{id}/execute、/migration/jobs/{job_id}/retry，沿用单图片写任务互斥、目录读锁及预览槽位等待。任务刷新和跨根目录轮询保持。

临时目录测试覆盖图片/配套MOV/备份/空目录完整迁移、哈希与mtime及分组状态保留，未确认/同名目标/源变化阻止执行、网络失败/校验失败不删原件、清理部分失败可继续、API任务和根目录衔接。隔离HTTP服务完成真实移动并重启后保留确认组；未连接真实NAS，未移动用户图片。静态20261208f，后端空闲重启后生效。

- 本次108项图片回归4跳过通过，新增真实迁移HTTP/重启测试及配置发布失败恢复、分组变化和跨根目录重试通过，Node通过。正式服务22472正在扫描18da940c5c1e4efe8c763ffc195df5da，未中断；隐藏助手20812等待图片/视频及原生写任务空闲后自动重启。助手脚本与日志为忽略目录 .workbuddy/enable-migration-when-idle.ps1、migration-enable.log；若服务PID已改变则取消自动重启，等待最长12小时。新服务输出service-migration.stdout.log/stderr.log。尚未连接NAS或迁移真实数据。


## 2026-12-09 NAS 默认入口与共享目录选择（20261209a）

迁移弹窗新增NAS默认入口配置，保存到settings.json的image_nas_entry；本机配置为\\192.168.101.31。浏览从已保存入口开始，不再调用本地原生目录选择器。新增nas_browser.py用Windows NetShareEnum列出磁盘共享（不显示管理$共享），随后scandir浏览下级目录；入口服务器只可导航，进入共享后可选择作为目标父目录。配置可保存服务器或某个共享/子目录UNC路径；限定浏览范围在配置入口下，拒绝本地盘/其他服务器/相对越界。沿用当前Windows会话的NAS凭据，不保存密码；连接错误显示提示。手填迁移目标仍可用。

API：PUT /api/images/migration/config {entry}；GET /api/images/migration/folders?path=。迁移设置返回nas_entry。原视频/图片源目录原生选择器不变。3项目录导航/边界测试、Node保存/浏览/服务器不可选/选择共享回填通过；实际只读列出192.168.101.31六个共享（含photos、gallery），未迁移或写入NAS文件。静态20261209a，空闲重启生效。


## 2026-12-09 迁移排除备份与清理旧任务（20261209b）

迁移清单递归跳过名称为_IMAGE_TOOL的目录（大小写不敏感），不扫描、不统计容量、不复制、不删除其中的本地备份。图片、MP4/MOV和其他文件照常校验迁移；若本地剩备份，源目录保留属于正常完成。旧方案若包含备份目录，拒绝继续执行并提示重新检查范围，防止旧预览带入已排除内容。

只有全部文件完成迁移并发布目标分组和配置后，事务清除该源根目录的records（旧扫描、整理、分组快照、迁移清单）及相应plan动作日志。目标根目录确认分组、新目录历史与本次迁移完成记录保留，其他目录任务不动；识别缓存未作全局清除。本地_IMAGE_TOOL备份仍在，但旧任务撤销日志已清除。失败/中断不执行此清理，保留清单供继续。前端范围说明同步，不会自动清理此前已经完成的任务，也未对真实图片执行迁移。静态20261209b。

本次13项迁移专项通过，另补充事务失败回滚动作日志、嵌套备份目录排除两项通过。真实隔离HTTP迁移/重启验证本地备份保留、目标无_IMAGE_TOOL、源旧records清零和目标确认分组仍有效；Node通过。仅临时文件测试，未迁移用户文件，也未立即清理用户现有历史记录。


## 2026-12-09 分组参数紧凑布局（20261209c）

菜单和弹窗统一命名「分组参数」。前端固定4×4（16块+整图），移除2×2/3×3布局选择；旧小网格设置载入前端时转为4×4，各块阈值重新采用初值，不混用旧位置。后端保留旧接口兼容。现有4×4权重/独立阈值不变，不自动保存或扫描。

上方三列卡片按真实顺序列出中间、周边、偏移、近远景、文字、全画面六规则，前五项可勾选启停；说明候选窗口及颜色前置复核。下方两列分区集中候选/扫描、中间/周边/偏移、近远景、OCR，全画面参数横跨两列；长说明收至标题提示及短注。16个独立阈值按4×4排列，中间两列浅色标识。缩小控件/间距，窄屏自动单列，底部三个操作按钮继续固定。

Node全交互回归通过，保存、恢复默认和对照载入均为4×4、16个独立阈值；真实浏览器验证规则在上、参数分区与4×4网格、滚动底部操作栏始终可见。纯静态修改，刷新生效，无需后端重启；未改用户分组或发起扫描。


## 2026-12-09 参数页仅保留正式配置（20261209d）

按用户约定移除「载入本轮对照参数」按钮、事件和硬编码试验预设函数。页面不展示测试批次/对照过程，扫描范围旧提示改为中性文案。后续算法测试保留在开发脚本与记录，确定结论后更新正式默认值；本次没有指定新的参数值，因此不改当前用户配置或正式默认值。参数页仅保留恢复默认和保存参数，底部仍固定。Node回归检查入口不存在及配置保存通过；刷新生效，无需重启。
