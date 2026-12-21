---
name: exam-scan-grader
description: >-
  Use this skill when the user wants to scan exam papers with the Canon
  imageFORMULA P-208II USB scanner, listen for the physical scan/start button,
  perform single-pass duplex multi-batch scanning, confirm completion, and grade
  the scanned exam papers (扫描试卷、按扫描按钮、双面扫描、放试卷批改、P-208II、批改扫描试卷).
---

# 试卷自动扫描与批改规范（Canon P-208II）

本技能通过 Homebrew `sane-backends`（`canon_dr` 后端）直接监听 **Canon imageFORMULA P-208II** 的物理 **Start 按钮**，支持多批进纸、一次进纸双面同步扫描、保守空白背页跳过（不删除，可恢复），并在用户确认扫完后自动停止监听、逐页高清识图并批改试卷。

## 1. 硬件前提与双面扫描说明

1. **一次进纸双面扫描（无需手动翻面）**：
   - P-208II 内置正反双 CIS 扫描头与 10 页自动送稿器（ADF），默认使用 `ADF Duplex`（`--mode duplex`）+ **300 DPI 彩色** + **A4 幅面（210 × 297 mm）**，一次进纸同时扫描正反两面。
   - 试卷超过 10 张时可分多批放入，每放一批按一次物理 **Start 按钮**，结果会按顺序自动累加到同一会话。
2. **背面开关与电源状态**：
   - 机身背面的 **`Auto Start` 开关必须拨到 `OFF`**（此时 USB ID 为 `0x1083:0x165f`，标准扫描仪模式）。
   - 若检测到 `0x1083:0x1660`（大容量存储模式），提示用户将背面开关拨到 `OFF` 并重新插拔 USB 线（或合上再展开进纸托盘）。
   - 展开进纸托盘后设备自动上电。
3. **默认空白背页处理**：
   - 默认开启 `--skip-blank`：使用保守阈值自动将几乎全白的背面移入 `<session_dir>/skipped_blank/`（**绝不直接删除**），确保单面卷、双面卷都能直接放进去扫，也避免漏掉铅笔浅字页。
   - 若批改时发现疑漏页或用户提示某面有浅字，立即检查 `<session_dir>/skipped_blank/` 并按需补读。

## 2. 交互式扫描工作流

### 第 1 步：检查扫描仪状态

```bash
python3 .agents/skills/exam-scan-grader/scripts/scan_watch.py status --verbose
```

- 若返回退出码 `0` 且 `ready: true`，继续第 2 步。
- 若返回非 `0`，按输出中的 `message` 中文提示告知用户处理（开关位置、USB 连接或展开进纸托盘），不要强行启动监听。

### 第 2 步：启动后台按钮监听

使用 `run_command`（`WaitMsBeforeAsync: 1000`）在后台启动 `watch`，让对话保持可交互状态：

```bash
python3 .agents/skills/exam-scan-grader/scripts/scan_watch.py watch --mode duplex --skip-blank --dpi 300 --color Color
```

- 脚本会立刻输出 `SESSION_DIR=<路径>`（默认位于 `~/Library/Caches/reid-exam-scans/<YYYYMMDD_HHMMSS>`，**位于 Git 仓库之外**，避免触发仓库的 `auto-sync` 提交扫描原图）。
- 记录下该 `SESSION_DIR` 与后台任务 ID，随后用简明的话通知用户：
  - 已进入监听状态，可以放入试卷（单批最多 10 张，默认一次进纸双面扫并自动跳过空白背页）；
  - 按下机身物理 **Start 按钮**即自动开始扫描，每批完成会播放提示音（`Glass.aiff`）并打印扫描张数；
  - 可分批继续放纸按键；全部扫完后在对话中回复“扫完了”/“确认完成”/“开始批改”。

> **备选方式**：若用户不方便按物理按钮，可直接说“现在扫”，此时改用单次触发命令（可附加 `--session-dir <路径>` 追加到同一会话）：
> ```bash
> python3 .agents/skills/exam-scan-grader/scripts/scan_watch.py scan-once --session-dir "<SESSION_DIR>" --mode duplex --skip-blank
> ```

### 第 3 步：用户确认完成后停止监听并读取清单

当用户回复“扫完了”/“确认完成”/“开始批改”等确认指令时，立即执行：

```bash
python3 .agents/skills/exam-scan-grader/scripts/scan_watch.py stop --session-dir "<SESSION_DIR>"
```

- 该命令会写入 `.stop` 信号文件，安全等待当前扫描批次完成并退出后台进程（释放 USB 设备），最后输出完整的 `manifest.json`。
- 检查 `manifest.json` 中的 `pages`（按扫描顺序排列的待批改页面）与 `skipped_blank`（被跳过的空白页数量与路径）。
- 若 `pages` 为空，先检查 `last_error` 与 `skipped_blank/`，并如实提示用户。

## 3. 阅卷与批改规范

1. **逐页高清识图**：
   - 使用 `read_file` 并设置 `ImageOptions: {"MediaResolution": "high"}`，按 `manifest.json` 中 `pages` 的顺序完整读取所有页面（每页务必看清题号、印刷题干与学生手写笔迹）。
   - 如页数较多，可并行分批读取。
   - **严禁凭猜测补全模糊字迹**：凡手写涂改、连笔或扫描不清难以辨认的地方，必须诚实标注“字迹待确认”并提示用户核对原卷或指定页码。
2. **优先匹配本地标准答案与教材**：
   - 先检查卷面标题、年级、学科、单元，在 `试卷/<科目>/` 中查找是否已有本项目生成的对应原卷 PDF（含参考答案与评分标准）。若匹配成功，严格依据该原卷的答案、分值与采分点阅卷。
   - 依据项目根目录 `AGENTS.md` 规则，凡涉及知识点判定、教材表述或拓展讲解，先核对 `教材/` 目录下的实际教材文件，以现行教材为唯一标准。
3. **输出结构化批改报告**：
   - 按 [grading-rubric.md](./references/grading-rubric.md) 的模板在对话中输出完整批改报告（总评表、逐题批改明细、错因归类与教材单元定位、订正建议）。
   - 如卷面存在 `skipped_blank/` 被跳过页面，在报告末尾附一句说明（如“另跳过 N 张空白背页，如需核查请告知”）。

## 4. 后续延伸服务与文件留存约定

1. **扫描原图留存**：
   - 原图始终仅保存在 `~/Library/Caches/reid-exam-scans/`（Git 仓库外），不进入仓库或 `试卷/` 目录。
   - `watch` 每次启动时会自动清理超过 **3 天** 的旧扫描会话缓存（`--cleanup-days 3`）。
2. **按需延伸服务**（批改报告末尾简明询问，用户确认后再生成）：
   - 是否需要导出可打印的 A4 **「错题分析与订正单」PDF**（排版、目录归档及 10 天清理规则遵循 `exam-paper-generator`；若用户要求打印，默认使用 `EPSON_L8160_Series` 彩色 A4 双面长边翻转打印，见 `AGENTS.md`）；
   - 是否需要针对本次薄弱知识点生成专项巩固卷 / 错题清零题单。

## 5. 常见问题速查

| 现象 | 原因与处理 |
| --- | --- |
| `0x1083:0x1660` 大容量存储模式 | 背面 `Auto Start` 开关处于 `ON`，拨至 `OFF` 后重插 USB |
| 未检测到 `0x1083` 设备 | 检查 USB 线并展开进纸托盘（展开才通电） |
| 按 Start 提示 `ADF 进纸器为空` | 确认纸张插到位（接触进纸传感器）后再按 Start |
| 某面有浅铅笔字但未出现在批改里 | 检查 `<SESSION_DIR>/skipped_blank/` 对应图片并补读 |
| `SANE_STATUS_DEVICE_BUSY` | 确认没有其他 `scan_watch.py` 或扫描软件占用 USB；对旧会话执行 `stop` |
