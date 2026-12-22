# PhotoFlow

[中文](#中文) · [English](#english)

## 中文

一个在 Mac 上本地运行的选片和修图流程工具，给拍 RAW 的人用。

我是程序员，也拍照。每次拍完有几百张 RAW，要选片、修图、导出、发小红书，很容易忘记哪张做到了哪一步，所以给自己写了这个工具。它跟着我的流程走，也还在变。

### 它能做什么

- **选片**：快速预览 RAW，左手就能完成挑选、放大、标记裁切。选中的照片会**复制**到工作文件夹。
- **跟踪进度**：每次拍摄选了几张、修了几张、导出了几张，一眼看到。
- **照片历史**：一张照片从拍摄、导入、修图到每次导出的完整记录。
- **用你自己的修图软件**：一键在 Pixelmator Pro、Lightroom、Photoshop 等软件里打开，可以一次打开多张。
- **视频**：和照片放在一起，直接在网页里播放，用 8 帧画面快速看完一条。
- **自动导入**：插入索尼相机的存储卡，新照片和视频自动复制到导入文件夹。
- **系列项目**：为社交媒体配组图、写文案、做封面、按平台尺寸导出。里面自带的「湘南101」是我自己的系列，当例子看就好。
- **AI（可选）**：打分、配组、写文案草稿、给出修图方向。

### 对照片的承诺

- 不删除、不移动、不改写原片，选片只做复制。
- 没有服务器，没有账号，网页只有你这台电脑能打开。
- **AI 功能是例外**：它通过你电脑上的 Claude Code 运行，会把缩小的照片预览和相关文字发给 Claude；如果你导入了小红书笔记数据，写文案、配组和选标签时也会发送其中的标题和数字。大部分要你点了才运行；在系列项目里，打开页面会查询你的 Claude 用量，进入「成图」这一步会自动写一次封面文字。没有安装 Claude Code，就什么都不会发送。
- 选片和历史记录就存在这个文件夹里。删掉文件夹，记录也就没了，请自己备份。

### 开始使用

需要：macOS、Python 3。不用安装其它 Python 包。

1. 建好照片文件夹，把 PhotoFlow 放进去：

   ```bash
   mkdir -p ~/Pictures/PhotoWorkflow/01_Import
   cd ~/Pictures/PhotoWorkflow
   git clone https://github.com/feifeijin/PhotoFlow.git 00_PhotoFlow
   ```

2. 把照片按拍摄放进 `01_Import`，每次拍摄一个文件夹，名字以日期开头，比如 `20261218 江之岛`。
3. 双击 `00_PhotoFlow/PhotoFlow.command`，或者运行：

   ```bash
   python3 ~/Pictures/PhotoWorkflow/00_PhotoFlow/photoflow.py
   ```

   浏览器会打开 `http://127.0.0.1:8765`。

**注意：**PhotoFlow 运行时，插入索尼存储卡会自动开始复制。不想要的话，启动前设置 `PHOTOFLOW_NO_CARD_WATCH=1`。

可选：
- AI 功能需要安装并登录 [Claude Code](https://claude.com/claude-code)，会占用你的 Claude 用量。
- 封面用的字体是 Noto Serif CJK SC，没有放进仓库。需要的话把 `NotoSerifSC-Light.otf`、`NotoSerifSC-Regular.otf`、`NotoSerifSC-Bold.otf` 放进 `fonts/`。

### 文件夹

| 文件夹 | 用途 |
|---|---|
| `01_Import` | 相机里的全部原片 |
| `02_Working/Raw` | 选中的照片（副本） |
| `02_Working/PImages` | 修图软件保存的文件 |
| `03_Export` | 导出的成片 |
| `05_Distribute` | 按平台导出的版本 |

### 选片快捷键

| 按键 | 作用 |
|---|---|
| `W` `A` `S` `D` | 移动 |
| `Space` / `F` | 选中 |
| `X` / `C` | 不要 / 取消标记 |
| `E` / `Q` | 放大 / 缩小 |
| `Z` | 适合窗口 ↔ 100% |
| `1`–`4` | 适合窗口 / 50% / 100% / 200% |
| `B` / `V` | 画裁切提示框 / 清除 |
| `T` | 照片历史 |
| `Tab` | 用修图软件打开 |
| `G` | 网格 |
| `R` | 自动跳到下一张 开 / 关 |
| `Esc` | 返回 |

### 现状

- 个人项目，按我自己的节奏更新，路线图也由我决定。欢迎报 bug，新功能的建议不一定会做。
- 目前只支持 macOS，主要用索尼 ARW 测试。DNG、CR2、CR3、NEF、RAF、RW2、ORF 也会识别，能不能预览取决于 macOS 支不支持那台相机。
- 界面是中英文混用的。
- 以后想做成双击就能安装的 Mac App。想法和进度见 [产品笔记](docs/product-notes.md)。

## English

A photo culling and editing-workflow tool for RAW shooters. It runs locally on your Mac.

I'm a developer who takes photos. Every shoot leaves me with hundreds of RAW files to pick, edit, export and post, and I kept losing track of which photo was at which step. So I built this for myself. It follows my own workflow and is still changing.

### What it does

- **Culling**: fast RAW previews, with picking, zooming and crop notes all under your left hand. Picks are **copied** to a working folder.
- **Progress**: see how many photos in each shoot are picked, edited and exported.
- **Photo history**: a full record of each photo, from capture and import through every edit and export.
- **Your own editor**: open photos in Pixelmator Pro, Lightroom, Photoshop and others, one or many at a time.
- **Video**: clips sit next to your photos, play in the page, and come with an 8-frame summary.
- **Card import**: insert a Sony memory card and new photos and videos are copied to the import folder.
- **Series projects**: build photo sets for social media, with captions, covers and exports sized per platform. The built-in 湘南101 project is my own series; treat it as an example.
- **AI (optional)**: scoring, grouping, caption drafts and editing directions.

### What it promises your photos

- Originals are never deleted, moved or changed. Picking only makes copies.
- No server and no account. The page can only be opened on your own computer.
- **AI features are the exception**: they run through Claude Code on your Mac and send reduced-size previews and related text to Claude. If you import your 小红书 (RedNote) post statistics, their titles and numbers are also sent when AI writes captions, groups photos or picks tags. Most run only when you click them. In a series project, opening the page checks your Claude usage, and entering the final step (成图) writes the cover text once automatically. Without Claude Code installed, nothing is sent.
- Picks and history are stored in this folder. Delete the folder and they are gone, so keep a backup.

### Getting started

You need macOS and Python 3. There are no Python packages to install.

1. Create the photo folder and put PhotoFlow inside it:

   ```bash
   mkdir -p ~/Pictures/PhotoWorkflow/01_Import
   cd ~/Pictures/PhotoWorkflow
   git clone https://github.com/feifeijin/PhotoFlow.git 00_PhotoFlow
   ```

2. Put your photos in `01_Import`, one folder per shoot, with a name that starts with the date, such as `20261218 Enoshima`.
3. Double-click `00_PhotoFlow/PhotoFlow.command`, or run:

   ```bash
   python3 ~/Pictures/PhotoWorkflow/00_PhotoFlow/photoflow.py
   ```

   Your browser opens `http://127.0.0.1:8765`.

**Note:** while PhotoFlow is running, inserting a Sony memory card starts copying automatically. To turn that off, set `PHOTOFLOW_NO_CARD_WATCH=1` before you start it.

Optional:
- AI features need [Claude Code](https://claude.com/claude-code), installed and signed in. They count toward your Claude usage.
- Covers use Noto Serif CJK SC, which is not in this repository. To use it, put `NotoSerifSC-Light.otf`, `NotoSerifSC-Regular.otf` and `NotoSerifSC-Bold.otf` in `fonts/`.

### Folders

| Folder | What it holds |
|---|---|
| `01_Import` | Every original from the camera |
| `02_Working/Raw` | Your picks (copies) |
| `02_Working/PImages` | Files saved by your editor |
| `03_Export` | Finished exports |
| `05_Distribute` | Versions sized for each platform |

### Culling shortcuts

| Key | Action |
|---|---|
| `W` `A` `S` `D` | Move |
| `Space` / `F` | Pick |
| `X` / `C` | Reject / unmark |
| `E` / `Q` | Zoom in / out |
| `Z` | Fit ↔ 100% |
| `1`–`4` | Fit / 50% / 100% / 200% |
| `B` / `V` | Draw a crop note / clear |
| `T` | Photo history |
| `Tab` | Open in your editor |
| `G` | Grid |
| `R` | Auto-advance on / off |
| `Esc` | Back |

### Status

- This is a personal project, updated at my own pace, and I decide the roadmap. Bug reports are welcome; feature requests may not be built.
- macOS only, tested mainly with Sony ARW. DNG, CR2, CR3, NEF, RAF, RW2 and ORF are also recognised; previews depend on whether macOS supports your camera.
- The interface mixes English and Chinese.
- The plan is a Mac app you can install with a double-click. Ideas and progress are in the [product notes](docs/product-notes.md) (in Chinese).

## License

[MIT](LICENSE)
