---
name: exam-scan-grader
description: >-
  Use this skill when the user wants to scan exam papers with the Canon
  imageFORMULA P-208II USB scanner, manage the always-on scan daemon or inbox,
  claim/discard/grade recently scanned exams, or run manual duplex scans
  (扫描试卷、按扫描按钮、双面扫描、放试卷批改、P-208II、批改扫描试卷、确认完成、批改、收件箱、守护进程).
---

# 试卷自动扫描与批改规范（Canon P-208II）

本项目已配置 **macOS 常驻扫描守护进程（LaunchAgent）+ 项目级 `PreInvocation` Hook**：
**无需在对话里先输入“准备扫试卷”**，随时放入试卷并按下机身物理 **Start 按钮** 即可自动完成双面扫描、去空白背页并暂存至本地收件箱；扫完后在本项目**任意对话**里直接发送“确认完成 / 批改”即可立即开始批改。

## 1. 硬件前提与双面扫描说明

1. **一次进纸双面扫描（无需手动翻面）**：
   - P-208II 内置正反双 CIS 扫描头与 10 页自动送稿器（ADF），默认使用 `ADF Duplex`（`--mode duplex`）+ **300 DPI 彩色** + **A4 幅面（210 × 297 mm）**，一次进纸同时扫描正反两面。
   - 试卷超过 10 张或多份试卷可分多批放入，每放一批按一次物理 **Start 按钮**，会自动累加进收件箱。
2. **背面开关与电源状态**：
   - 机身背面的 **`Auto Start` 开关必须拨到 `OFF`**（此时 USB ID 为 `0x1083:0x165f`，标准扫描仪模式）。
   - 若检测到 `0x1083:0x1660`（大容量存储模式），提示用户将背面开关拨到 `OFF` 并重新插拔 USB 线（或合上再展开进纸托盘）。
   - 展开进纸托盘后设备自动上电；未插线或合盖时常驻守护进程低功耗静默等待，不占用 AI Token。
3. **默认空白背页处理**：
   - 默认开启 `--skip-blank`：使用保守阈值自动将几乎全白的背面移入 `skipped_blank/`（**绝不直接删除**），确保单面卷、双面卷都能直接放进去扫，也避免漏掉铅笔浅字页。
   - 若批改时发现疑漏页或用户提示某面有浅字，立即检查对应归档目录的 `skipped_blank/` 并按需补读。

## 2. 默认无感工作流（常驻守护进程 + 自动感知 Hook）

### 2.1 自动扫描入箱（用户直接操作硬件）
- macOS LaunchAgent `com.reid.exam-scan-daemon` 开机常驻，独占 P-208II（避免多对话抢占 USB 导致 `DEVICE_BUSY`）。
- 每次按下物理 **Start 按钮**后，守护进程自动扫描并累加存入 `~/Library/Caches/reid-exam-scans/inbox/`（位于 Git 仓库外，不触发 `auto-sync`），播放提示音（`Glass.aiff`）并弹出 **macOS 系统通知**显示当前待批改页数。

### 2.2 本项目任意对话直接认领与批改
- 当用户在本项目任意对话发消息时，[hooks.json](../../hooks.json) 触发 [inbox_hook.py](./scripts/inbox_hook.py)，在 `invocationNum == 0` 时快速检查 `inbox/pending.json`；若收件箱非空且未重复提示（或用户消息含“批改 / 确认 / 扫完 / 试卷 / 作废”等关键词），会自动向模型注入待批改队列信息。
- **用户确认批改时**，立即执行：
  ```bash
  python3 -B .agents/skills/exam-scan-grader/scripts/scan_watch.py inbox claim
  ```
  - 该命令会通过 `fcntl.flock` 安全等待正在进行的扫描批次完成，将页面与 `skipped_blank/` 原子移至 `~/Library/Caches/reid-exam-scans/archive/<YYYYMMDD_HHMMSS>/`，重写 `manifest.json` 路径并清空收件箱。
  - 若 `claimed: false`，如实告知用户收件箱暂无待批改试卷，并可附上 `status` 检查结果。
- **用户要求作废 / 重扫时**，执行：
  ```bash
  python3 -B .agents/skills/exam-scan-grader/scripts/scan_watch.py inbox discard
  ```
- **用户只是在聊无关话题时**：不要认领或清空收件箱，正常回答并在末尾简短提醒一句即可。

### 2.3 守护进程与状态管理命令

```bash
# 查看守护进程与扫描仪状态（不抢占 USB）
python3 -B .agents/skills/exam-scan-grader/scripts/scan_watch.py status --verbose
python3 -B .agents/skills/exam-scan-grader/scripts/scan_watch.py daemon-status
python3 -B .agents/skills/exam-scan-grader/scripts/scan_watch.py inbox status

# 安装/重启/卸载开机自启守护进程
python3 -B .agents/skills/exam-scan-grader/scripts/scan_watch.py daemon-install
python3 -B .agents/skills/exam-scan-grader/scripts/scan_watch.py daemon-uninstall
```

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

## 4. 手动 / 备用扫描模式

- **立即触发一次扫描（不按物理按钮）**：
  ```bash
  python3 -B .agents/skills/exam-scan-grader/scripts/scan_watch.py scan-once --mode duplex --skip-blank
  ```
  - 守护进程运行时会自动通过 `.trigger_once` 委托给守护进程执行并存入 `inbox/`，**绝不抢占 USB**；守护进程未运行时则直接调用 `scanimage`。
- **未启用守护进程时的单会话监听（备用）**：
  ```bash
  python3 -B .agents/skills/exam-scan-grader/scripts/scan_watch.py watch --mode duplex --skip-blank --dpi 300 --color Color
  python3 -B .agents/skills/exam-scan-grader/scripts/scan_watch.py stop --session-dir "<SESSION_DIR>"
  ```

## 5. 后续延伸服务与文件留存约定

1. **扫描原图留存**：
   - 待批改文件暂存于 `~/Library/Caches/reid-exam-scans/inbox/`（不会被自动清理，直到认领或作废）。
   - 认领后归档于 `~/Library/Caches/reid-exam-scans/archive/<时间戳>/`（Git 仓库外），超过 **3 天** 的旧归档会自动清理。
2. **按需延伸服务**（批改报告末尾简明询问，用户确认后再生成）：
   - 是否需要导出可打印的 A4 **「错题分析与订正单」PDF**（排版、目录归档及 10 天清理规则遵循 `exam-paper-generator`；若用户要求打印，默认使用 `EPSON_L8160_Series` 彩色 A4 双面长边翻转打印，见 `AGENTS.md`）；
   - 是否需要针对本次薄弱知识点生成专项巩固卷 / 错题清零题单。

## 6. 常见问题速查

| 现象 | 原因与处理 |
| --- | --- |
| `0x1083:0x1660` 大容量存储模式 | 背面 `Auto Start` 开关处于 `ON`，拨至 `OFF` 后重插 USB |
| 未检测到 `0x1083` 设备 | 检查 USB 线并展开进纸托盘（展开才通电） |
| 按 Start 提示 `ADF 进纸器为空` | 确认纸张插到位（接触进纸传感器）后再按 Start |
| 某面有浅铅笔字但未出现在批改里 | 检查对应归档目录的 `skipped_blank/` 并补读 |
| `SANE_STATUS_DEVICE_BUSY` | 先执行 `daemon-status` 确认常驻守护进程状态，不要同时运行 `watch` 或其他扫描软件 |
| 查看守护进程日志 | `~/Library/Caches/reid-exam-scans/daemon.log` |
