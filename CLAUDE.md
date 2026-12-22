# PhotoFlow — 给 Claude Code 的项目说明

PhotoFlow 是 Feifei 为自己的修图流程写的本地工具：选片（culling）、跟踪每张照片的进度、管理小红书系列（如「湘南101」）的组图和导出。
现在是自用阶段；代码已公开在 GitHub（`feifeijin/PhotoFlow`，MIT 协议），还没有给普通用户的安装包。定位（2026-12-22 定）：**开源 + 做内容**，目标是有人用、能拿来做视频和播客，不以赚钱为目标；以后做成非程序员也能用的 App。

## 照片工作流（PhotoWorkflow 文件夹）

本文件夹 `00_PhotoFlow` 放在 `PhotoWorkflow` 里，`ROOT` = 上一级目录（可用 `PHOTOFLOW_ROOT` 覆盖）。

| 目录 | 用途 |
|---|---|
| `01_Import` | 从相机卡导入的全部原片（主要是 Sony ARW）。`.import_log.tsv` 是导入记录 |
| `02_Working/Raw` | 选中的照片，从 Import **复制**过来 |
| `02_Working/PImages` | 在修图软件（主要是 Pixelmator Pro）里修好的文件，按拍摄文件夹对应存放 |
| `03_Export` | 最终导出的成片 |
| `04_Reference` | 参考资料 |
| `05_Distribute` | 按平台（尺寸/裁切）导出的分发版本 |
| `06_Video` | 视频 |

流程：Import → 选片复制到 Working/Raw → 外部软件修图存到 PImages → 导出到 Export / Distribute。
PhotoFlow 负责把这个循环可视化、记录每张照片的修图和导出历史（重修参赛也要算），以后做年度报告。

## 铁律

- **绝不删除、移动或改写原片。** 选片只做复制；裁切提示框等只是记录，不碰原文件。
- **完全本地。** 没有服务器、没有在线数据库。用户卸载就丢失全部历史——这是产品边界，不要加云端同步或账号系统（以后的归档功能另行设计）。
- 只监听 `127.0.0.1`。
- 后端只用 **Python 3 标准库**，不引入 pip 依赖。macOS 原生能力通过 `sips`、`osascript`（JXA 脚本）调用；ImageMagick（`magick`）是可选的。

## 代码结构

- `photoflow.py`（约 4800 行，单文件）：HTTP 服务（`ThreadingHTTPServer`，默认端口 8765）+ 全部业务逻辑 + 前端（文件末尾的 `HTML` 字符串，内嵌 HTML/CSS/JS）。
  - 扫描拍摄文件夹、选片状态：`scan()`、`shoot_detail()`、`do_mark()`、`start_copy()`
  - RAW 预览与缓存：`raw_preview()`、`image_for()`；缓存在 `~/Library/Caches/PhotoFlow`
  - 视频：自己解析 MP4 box 读取元数据（`_parse_mp4()`、`video_meta()`）
  - 修图/导出历史：`record_history()` → `history.jsonl`，`snapshot.json` 用于比对文件变化
  - 相机卡自动导入：`watch_cards()` 监视 `/Volumes`，`import_cards()` 写入 `01_Import`。**只认索尼**：`sony_roots()` 要求卡上真的有索尼照片/视频（`xxxMSDCF`、ARW、EXIF Make、M4ROOT/CLIP），空的索尼文件夹不算；Insta360、GoPro 等一律忽略（它们走另外的流程）
  - 用外部软件打开：`detect_apps()`、`open_photo()`（Pixelmator Pro、Lightroom、Final Cut 等）
  - 多选（选片页和 📷 全部照片）：⇧ 拖动框选（`bindMarquee()`）、⇧ 点选范围、⌘ 点选、⌘A；右键或底部条「Open N in …」→ `openMany()` → `/api/open-many` → `open_photos()`，一次 `open -a` 把全部文件交给同一个 App（有 Working 副本就用副本，否则用 Import 原片；只打开，不改）。选片页网格里 F / X / C / Tab 对选中的全部生效（`markMany()`）；全部照片里一摞只打开显示的那一张（`phChosen()`）
  - 系列项目（小红书）：`projects.json`，`DEFAULT_PROJECTS` 里是「湘南101」的默认配置（关键词 + GPS 范围匹配拍摄）
  - AI 功能：通过本机 `claude` CLI 调用（`claude_json()`），用拼好的 contact sheet 一次给 AI 看多张图。打分 `ai_suggest()`、组图补全 `ai_fill()`、文案 `ai_caption()`、模板编辑 `ai_template()`、封面/信息卡文字 `ai_card()`（进入成图时自动写一次空字段；日落时间 `sun_times()` 和拍摄时间在本地算，不让 AI 编）。模型可用 `PHOTOFLOW_*_MODEL` 环境变量切换
  - 平台版本与导出：`PLATFORMS`、`set_version()`、`render_version()`、`export_set()`（不需要裁切的 JPEG 用 `export_version()` 原样复制，不二次压缩）
  - 文案里的编号：存的时候保留「第N篇」/「N/101」，显示、复制、导出时用 `fill_no()`（页面 `fillNo()`）换成 `post_no`；保存文字前用 `keep_no()` 换回 N；改编号一律走 `set_post_no()`
  - 📈 笔记数据和标签（项目「📮 Posted」页）：`import_stats()` 读小红书导出的「笔记列表明细表」.xlsx（`read_xlsx()`，按发布时间去重更新，像别的账号时先确认），存在项目的 `stats`；进行中的活动话题在 `campaigns`（每行一个，最后一个日期是截止日）。`post_facts()` 把两者写进文案、配组和标签的提示词；🏷 `ai_tags()` 一次更新一组或全部待发的组，旧标签在 `tags_prev`，可用 `tags_undo()` 换回。小红书没有公开的热门标签接口，不要让 AI 声称知道当下趋势
  - 🔗 自动标记已发布：导入表格后 `match_notes()` 按标题（`_tkey()` 去掉标点和表情）把笔记和组对上，用真实发布时间写入 `posted`（`note` = 笔记发布时间，`auto` = 自动标记）；标题相近或时间接近的由 `note_options()` 列出，用户在 Posted 页确认（`note_match()`）；撤销过和选「都不是」的记在 `note_skip`，不再自动匹配。不爬小红书
  - 照片方向（横/竖）：`photo_orient()` 读 EXIF 尺寸+旋转，`_compat()` 保证一组只用同一方向；🎲 范围（只 Pick / 全部）：`pool_ok()`；🔎 按关键词摇（项目设置 `roll_q`，匹配 AI 描述/标签/拍摄文件夹，近义词见 `KW_RELATED`）
  - 修图状态自动刷新：页面每 4 秒和切回窗口时请求 `/api/edit-states`
  - 📷 全部照片（项目分页）：`project_photo_list()` → `/api/project-photos`，按拍摄分组，可筛选（Pick / 已修完 / 在待修图·成图 / 已发布 / Rejected）和搜索；左栏按文件夹浏览（`drawFolders()` / `setFolder()`，W / S 切换，每个项目记住上次的文件夹）
  - ⧉ 相似照片叠成一摞：`apply_stacks()` / `_auto_stacks()`（同一拍摄、同方向、从这一摞第一张起 ≤5 分钟，并且和第一张或最近一张相像：32×32 灰度布局相关、轮廓相关、4×4 区域颜色接近；参数见 `STACK_*`），指纹在后台算并存 `~/Library/Caches/PhotoFlow/fingerprints.json`；每摞一张代表，🎲 / AI 只用代表（`pool_ok()`）；手动调整存在项目的 `stack_cover` / `stack_merge` / `stack_split`（`stack_edit()`），只是记录，不碰文件
  - ✍️ 作者模式（项目设置 `mode`）：一篇从一张照片 + 一句话开始（`author_new()`），其余照片自己挑；分数和 AI 配组隐藏，AI 不写副标题和正文，文案自己写（`set_text()`）
  - 🪄 自动修图（「✅ 待修图发布」卡片）：`ai_retouch()` 让 AI 给整组出 3 个方向（菜谱 = 数字参数，`RT_RECIPE` / `rt_clean()`），`develop.js`（JXA + Core Image，读 RAW，Vision 识别人物）在本机出图；`ai_retouch_chat()` 按对话改；`retouch_op()` 采用（全分辨率 JPEG 97 4:4:4 写到 `03_Export/Web/<名>_auto.jpg`，只覆盖自己写的、没被改过的文件，EXIF 用 ImageIO 无损补回）/ 撤销（移到缓存，不删）/ 转 Pixelmator（16-bit TIFF 放进 PImages）。数据在组的 `rt` 里，模型 `PHOTOFLOW_RETOUCH_MODEL`。预览里「◐ 原片」点击切换、按住 E 临时看原片、Q「⇆ 并排对比」（左修过 / 右原片，`rtCmp()`）；卡片和缩略图上有 🪄 标记（`rt_brief()`），「✅ 待修图发布」可按 全部 / 🪄 自动修过 / 还没采用完 / 没自动修 筛选（`applyQF()`，只隐藏卡片）
  - 封面/信息卡模板：`TEMPLATE_SHONAN`、`project_template()`、`save_render()`
  - 路由在 `class Handler` 的 `do_GET` / `do_POST` 里（`/api/...`、`/img`、`/video` 等）
- `render.js`：JXA 脚本，用 ImageIO 做全分辨率裁切/转换，保留 ICC。
- `contactsheet.js`：JXA 脚本，把多张缩略图拼成一张带标签的 contact sheet 给 AI 看。
- `PhotoFlow.command`：双击启动。
- `fonts/`：Noto Serif CJK SC（Light / Regular / Bold，SIL OFL），封面和信息卡用，页面经 `/font/` 自己加载。不进 git。
- 运行时数据（不要手改结构，改代码时注意兼容旧数据）：`state.json`（每次拍摄的 picks/rejects/done）、`projects.json`、`history.jsonl`、`snapshot.json`。

## 运行

```bash
python3 photoflow.py
```

常用环境变量：`PHOTOFLOW_ROOT`、`PHOTOFLOW_PORT`、`PHOTOFLOW_CACHE`、`PHOTOFLOW_NO_BROWSER`、`PHOTOFLOW_NO_CARD_WATCH`、`PHOTOFLOW_CLAUDE`（claude CLI 路径）。

## 开发约定

- UI 快捷键：Feifei 始终用**左手**操作键盘。新加的快捷键请用左手区的键，方向用 **WASD**。
- 修图建议的提示词用中文写，但 Pixelmator Pro 的工具和滑杆名称保留英文原名（见 `EDIT_PROMPT_PIXELMATOR`）。
- 改动前不要再手动复制 `photoflow.py.bak-*`，改用 git 管理版本。
- 改完至少启动一次服务，确认首页和相关 API 能正常返回。

## 方向（还没做，做之前先确认）

产品决定的来由、路线图状态和未定的问题见 `docs/product-notes.md`（从 Claude Chat 的 PhotoFlow Project 合并过来）。以后产品想法也记在那里。

- **Agent-native / AI-native**：每个人的工作流不同且会变，流程本身要能由用户通过 AI 自定义；不是给 Claude Code 套个壳。也希望 Claude Code 等 agent 能直接连接 PhotoFlow 帮忙选片、给建议。
- 给所有照片自动打标签（日落、船、云海……），按主题快速找出参赛候选（九图主题组、单图切九宫格）。
- 归档：把 RAW 压缩/转移到外接硬盘或云端，本地保留标签和记录，需要时能找回。
- 打包：测试阶段保持本地 Web App；之后做成 Mac App（倾向 **Tauri**，主要看框架稳定性和健壮性，之前考虑过 Electron），再做 Windows 版。
- 产品取向：开源 + 做内容；不追求所有摄影师，先服务好拍 RAW、发社交媒体、参加比赛的爱好者。排优先级时，「容易安装」先于新功能。
