# FixBubble

> 终端报错，不用再复制粘贴：按一下 `Alt+E`，鼠标旁弹出修复气泡，`Enter` 执行，`Esc` 消失。

FixBubble 是一个 Windows 桌面小工具：读取当前终端最后若干行输出 → 本地规则库毫秒级定位常见报错并给出一行修复命令 → 鼠标旁浮现极简气泡 → 按 `Enter` 把命令敲回原终端并回车执行。本地规则未命中时，可选地调用 OpenAI 兼容的轻量 API 兜底。

![本地规则气泡](docs/screenshots/bubble-local-rule.png)

## 特性

- **极速**：本地规则平均 0.10ms 判定；Windows Terminal 捕获 + 诊断端到端实测约 47–51ms（含 UIA 文本读取）。
- **低打扰**：气泡出现在鼠标旁，不抢终端焦点（用低级键盘钩子接收 Enter/Esc），不碰剪贴板（`SendInput` 逐字符输入）。
- **单实例**：命名互斥量阻止重复启动（第二次启动直接提示并退出，不再互抢热键/托盘）；`--quit` 会退出全部实例并确认进程结束。
- **旧报错去重（0.1.3 增强）**：按终端窗口记录执行修复命令时的屏幕快照并落盘到 `%LOCALAPPDATA%\FixBubble\handled.json`（每终端最多 10 条、最多 32 个终端，重启可恢复）。修复后再按 `Alt+E`，若只是旧屏幕追加了正常输出，会提示「这条报错已经处理过」而不再重复给命令；此时按 `R` 可按原风险等级重新执行上次命令（`confirm` 仍需再确认）。新增输出里出现新报错时仍按新报错正常诊断（AI 命令同样适用，且不会重复请求 AI）。**落盘只保存行哈希（SHA-256 截断），不保存原始终端文本**，JSON 里仅有哈希、命令与标题等元数据；终端窗口重建导致 hwnd 变化时，可按「窗口标题 + 快照重叠」重新绑定旧记录。
- **执行后回读校验（0.1.3 增强）**：`Enter` 注入后回读终端，先确认文本出现变化（命令回显），再等命令返回提示符/输出稳定（最长 12 秒）才写入去重记录：
  - 1.2 秒内屏幕毫无变化（按键未进终端）→ 不写记录；
  - 12 秒内没回到提示符且只有回显（命令可能仍在静默执行）→ 记录标记 `completed=False`，旧报错气泡会显示「上次命令尚未确认完成」，不再当成已成功；
  - 新增输出出现真实报错信号 → 记录标记 `had_error=True`，气泡显示「上次修复命令报错了」；同时后台自动弹出下一条修复提示（本地规则优先；本地未命中且已配置 AI 时自动调用 AI 兜底，AI 命令仍强制二次确认）。
  - 后台观察采用「连续 12 秒无新输出才放弃 + 总时长硬上限 180 秒」，慢命令/长构建仍在输出时会持续等到结束。
- **本地优先**：内置 64 条本地规则（由 64 条常见报错样例覆盖验证），覆盖 Python/pip、端口、PowerShell、cmd、git、npm/Node、Docker、Go、C++ 等；无网络、无 API Key 也能用。
- **可选 AI 兜底**：本地未命中时才请求 OpenAI 兼容接口；AI 生成的命令强制二次确认。
- **安全门禁**：单行校验、控制字符拒绝、命令风险扫描（safe / confirm / blocked）、仅向受支持终端自动输入、危险命令禁止自动执行。
- **两种终端**：Windows Terminal（UI Automation 读取 `TermControl`）与传统 conhost / cmd（读取控制台屏幕缓冲区）；读取失败时可用剪贴板里的报错兜底。
- **系统托盘**：pystray 托盘图标，支持「立即诊断」「退出」；另有 `Ctrl+Alt+Q` 退出热键。

![AI 兜底二次确认](docs/screenshots/bubble-ai-confirm.png)

## 快速开始

要求：Windows 10 1809+（实测 Windows 11）、Python 3.10+（实测 3.13），系统自带 tkinter。

```powershell
pip install -r requirements.txt     # uiautomation / pystray / pillow
python -m fixbubble                 # 启动后台服务（默认热键 Alt+E，退出热键 Ctrl+Alt+Q）
```

第一次运行会在 `%APPDATA%\FixBubble\config.json` 生成默认配置；日志在 `%LOCALAPPDATA%\FixBubble\fixbubble.log`。

现场演示：

```powershell
# 在另一个终端里制造真实报错（真实 import 失败，不是硬编码打印）
python scripts\demo_terminal.py module qrcode
# 然后按 Alt+E → 气泡出现 → Enter 自动执行 pip install qrcode
```

其它 CLI（不启动气泡，适合排查/测试）：

```powershell
python -m fixbubble --doctor        # 环境体检（依赖、热键配置、AI 配置、是否管理员）
python -m fixbubble --selftest      # 运行内置 64 条报错样例并打印命中率与耗时
python -m fixbubble --diagnose "ModuleNotFoundError: No module named 'cv2'"
python -m fixbubble --diagnose-file err.txt --json
python -m fixbubble --trigger       # 让正在运行的实例立即诊断当前终端（等价于按 Alt+E）
python -m fixbubble --quit          # 让正在运行的实例退出
python -m unittest discover -s tests
```

## 交互说明

| 操作 | 效果 |
| --- | --- |
| `Alt+E`（可配置） | 读取当前终端最后 40 行 → 显示诊断气泡 |
| `Enter` | 执行气泡里的修复命令（安全命令直接执行；需确认命令第一次按只进入确认态，再按一次才执行） |
| `Esc` | 关闭气泡并把焦点还给原终端 |
| `R`（仅旧报错气泡） | 还原并重新执行上次命令：`safe` 直接进入结果气泡，`confirm` 仍需再按一次 Enter，`blocked` 仍禁止执行 |
| 点击气泡 | 复制当前修复命令到剪贴板（1.6 秒提示） |
| 无操作 30 秒 | 自动隐藏 |
| `Ctrl+Alt+Q` | 退出 FixBubble |

## 配置

`%APPDATA%\FixBubble\config.json`：

```json
{
  "hotkey": "alt+e",
  "quit_hotkey": "ctrl+alt+q",
  "capture_lines": 40,
  "auto_hide_sec": 30.0,
  "log_file": "",
  "ai": {
    "enabled": false,
    "base_url": "https://api.openai.com/v1",
    "api_key": "",
    "model": "gpt-4o-mini",
    "timeout_sec": 8.0
  }
}
```

- 支持任何 OpenAI 兼容的 `/chat/completions` 接口（如 DeepSeek、SiliconFlow、OpenRouter）。
- 不想把 Key 写进文件时用环境变量：`FIXBUBBLE_AI_ENABLED=1`、`FIXBUBBLE_API_KEY`、`FIXBUBBLE_AI_BASE_URL`、`FIXBUBBLE_AI_MODEL`。
- 其它环境变量：`FIXBUBBLE_CONFIG`（配置文件路径）、`FIXBUBBLE_HOTKEY`、`FIXBUBBLE_LOG_FILE`、`FIXBUBBLE_HANDLED_FILE`（旧报错去重记录 JSON 路径，默认 `%LOCALAPPDATA%\FixBubble\handled.json`）。
- 注意：`Alt+E` 是 Chrome/Edge 的菜单快捷键，FixBubble 注册后会全局占用它；介意的话在配置里改成 `ctrl+alt+e` 等组合。

## 安全模型

1. **基础校验**：只接受单行、≤512 字符、无控制字符的命令，拒绝多行命令；
2. **风险扫描**：正则扫描 `rm -rf`、`format`、强制推送、管道执行远程脚本、`Invoke-Expression`、`-EncodedCommand`、`DROP TABLE`、`shutdown`、删除系统目录等；命中 `blocked` 时只能点击复制，`confirm` 时必须二次按 Enter；
3. **只向终端注入**：目标窗口必须是 Windows Terminal 或 conhost，且注入前会重新切前台并校验焦点；
4. **不覆盖剪贴板**：用 `SendInput` + `KEYEVENTF_UNICODE` 逐字符输入，再单独发 Enter；
5. **AI 命令最低 confirm**：无论模型自称多安全，AI 生成的命令永远需要二次确认，并再次经过同样的校验和风险扫描。

## 项目结构

```
fixbubble/
  rules.py     本地规则库（64 条规则、多模式与动态 builder）
  samples.py   内置报错样例集与自检统计（64 条）
  capture.py   Windows Terminal（UIA）/ conhost 捕获、剪贴板兜底
  injector.py  单行校验、风险扫描、Unicode 注入 + Enter
  stale.py     旧报错去重（行哈希快照重叠判定、提示符/回显行噪声过滤、R 重试还原、HandledStore 哈希落盘与窗口重绑定）
  ai.py        OpenAI 兼容异步兜底与返回解析
  control.py   全局热键、单实例隐藏窗口、低级键盘钩子
  bubble.py    tkinter 圆角半透明悬浮气泡（DPI 自适应）
  app.py       状态机与事件泵
  tray.py      pystray 托盘
  winutil.py   Win32 封装（窗口、焦点、剪贴板、SendInput、热键解析）
  cli.py       入口与 --diagnose / --selftest / --doctor / --trigger / --quit
scripts/demo_terminal.py  真实现场演示脚本（module / port / syntax 三种场景）
tests/                    单元测试（unittest）
```

## 测试与实测数据

- 单元测试：`85 tests OK`（规则、样例、风险扫描、AI 解析与 mock 服务、配置、捕获清洗、旧报错去重、噪声过滤、严格新报错判定、HandledStore 哈希落盘/不保存明文/限额/容错/窗口重绑定、R 重试还原、单实例互斥）
- 内置样例自检：`64/64 通过`，单条规则判定平均 `0.10ms`、P50 `0.09ms`、最大 `0.54ms`
- 真实桌面端到端（Windows 11 / Windows Terminal / PowerShell 7）：
  - 按 `Alt+E` → 捕获 `46.0ms`（UIA）→ 规则 `0.72ms` → 气泡出现，总耗时约 `47ms`
  - `Enter` → 注入并执行 `python -m pip install rich` → `Successfully installed ... rich-15.0.0`
  - 再次 `Alt+E` → `Esc` 关闭并还原焦点到终端
  - AI 兜底（本地 mock OpenAI 接口）：本地未命中（0.21ms）→ AI 53ms 返回 `safe` 命令被强制升为 `confirm` → 第一次 Enter 只进入确认态 → 第二次 Enter 才执行 `echo fixbubble_ai_ok`
  - 以上本地规则流程另外用 computer-use 插件做过真实桌面按键验证（PASS）
- 0.1.1 修复验证（真实桌面，全部 PASS）：
  - 重复启动第二次：`FixBubble 已在运行（PID …），本次启动已取消。`，后台进程数仍为 1
  - 修复成功后再次 `Alt+E`：`stale sid=2 ... overlap=17/18`，气泡提示「这条报错已经处理过」，不提供自动执行
  - 之后运行时产生的新报错：`fresh_after_exec ... command='python -m pip install pyperclip'` 正常诊断，不再回落到旧报错
  - `Clear-Host` 清屏后：`stale_clear ... reason=snapshot_changed`，旧记录自动失效
  - AI 兜底命令执行后再次 `Alt+E`：`stale sid=2`，mock 接口请求数保持 1（不再重复请求 AI）
  - `--quit`：`已退出 1 个 FixBubble 实例。`，控制窗口与 pythonw 进程均清零
- 0.1.2 增强验证（真实桌面，全部 PASS）：
  - 注入后回读校验：`Enter` 后 ~0.5s 内读回终端回显变化并 `handled saved`；重试第二次执行后 `handled saved ... lines=26`
  - 旧报错气泡按 `R`：`retry -> result ... risk=safe command='python -m pip install wcwidth'` → 再按 `Enter` 实际执行（终端出现 `Requirement already satisfied`）→ 再次 `Alt+E` 仍判定 stale
  - 噪声过滤：stale 日志 `appended_chars=84 noise_chars=84`（提示符与回显行被剔除后无剩余，不误判为新报错）；AI 场景 `appended_chars=146 noise_chars=131`
  - 记录落盘：`logs/handled.e2e.json` 出现 `python -m pip install wcwidth` 记录（单元测试覆盖重新加载/损坏容错/限额）
  - 执行后自动提示：缺包 `missing_pkg_zzz9` → Enter 执行 `pip install` → pip 失败后 `followup sid=9 rule=pip_no_matching_version ... risk=confirm`，气泡自动弹出新修复建议
  - AI 兜底命令执行后再按 `Alt+E`：仍为 `stale`，mock 请求数保持 1
- 0.1.3 增强验证（真实桌面，全部 PASS）：
  - 回读等待命令完成：`inject ... verify_changed=True verify_completed=True verify_had_error=False` → `handled saved ... completed=True had_error=False`（`pip install wcwidth` 执行完成并回到提示符后才写记录）
  - 失败命令识别：`pip install missing_pkg_zzz9` → `verify_completed=True verify_had_error=True` → 自动 `followup sid=9 source=rule rule=pip_no_matching_version ... risk=confirm`
  - 隐私落盘：`logs/handled.e2e.json` 为 `version: 2`，只含 `line_hashes`/`error_hash`/`command` 等，断言不含 `No module named`、`Traceback`、`PS C:` 等原始文本
  - `R` 重试、`fresh_after_exec`、`stale_clear`、AI 场景 stale（mock 请求数保持 1）、`--quit` 清零均回归通过

## 已知限制与不足

- **终端支持范围有限**：只支持 Windows Terminal（`CASCADIA_HOSTING_WINDOW_CLASS`）和传统 conhost（`ConsoleWindowClass`）。VS Code / Trae / Cursor 集成终端、JetBrains 终端、tmux/mintty、WSL 独立窗口等不支持；没有实现截图 OCR，任意 GUI 程序里的报错读不到。
- **读的是屏幕文本，不是结构化的"最后 N 行输出"**：依赖 UIA 文本 / 控制台缓冲区；小窗口、进度条、全屏 TUI（vim/htop）或清屏会影响判断；窗口太小时可读行数受实际屏幕限制。
- **"80% 基础报错"尚未被真实世界数据证明**：64/64 是精选的常见报错模板；真实项目里的长尾错误、框架专属错误、业务逻辑错误大多需要 AI 或人工。信息型规则（语法错误、None 调用、KeyError 等）只能解释，不能一键修复。
- **旧报错去重仍是启发式**：靠"执行命令时的屏幕快照哈希重叠 + 新增输出"判断。回读校验以「返回提示符 / 输出稳定」判断命令是否结束，并记录新增输出里是否有严格报错信号；但无法证明命令语义上成功（例如命令正常结束却修复了错误对象，或输出完全不像报错）；若 12 秒内没等到提示符会标记 `completed=False` 并在气泡提示「尚未确认完成」，仍需人工判断。新增输出里的"真实报错信号"是严格正则集（traceback、`ERROR:`、异常类名、`command not found`、`npm ERR!`、`FAILED` 等），普通文字里出现 error/failed 不再误判；但自定义业务报错若恰好不符合这些形态，仍可能被当成普通输出忽略，需要手动重新按 `Alt+E` 或看终端。
- **容量、隐私与自动提示边界**：每个终端最多保留 10 条已处理记录、最多 32 个终端，超出按时间淘汰；落盘为哈希 JSON（`version: 2`），**不保存原始终端屏幕文本**，只保存行/报错特征行的 SHA-256 截断哈希，以及命令、标题、摘要等元数据（命令本身可能含路径/参数，JSON 文件可手动删除；旧版明文 v1 记录会因版本不符被忽略）。终端窗口重建（hwnd 变化）时，仅当窗口标题一致且快照仍与旧记录重叠才会重绑定，改标题或内容已滚走则旧记录失效。执行后的自动 followup 会一直观察到命令结束：连续 12 秒无新输出或总时长超过 180 秒才放弃；本地规则未命中但新增输出有严格报错信号且已配置 AI 时会自动调用 AI 兜底（AI 命令强制 confirm）；未配置 AI 且本地未命中时不会自动弹窗，但气泡/日志不打扰。若注入后 1.2 秒内屏幕完全无变化，去重记录不会写入（下次按热键会重新诊断旧报错）。
- **单实例作用域**：互斥量只在同一 Windows 登录会话内生效（不同用户/RDP 会话各自可运行一个实例）；旧版本残留的无窗口僵尸进程会占住互斥量，需要手动结束 pythonw.exe（0.1.1 已修复 `--quit` 后残留僵尸进程的问题）。
- **多错误并存时按"优先级 + 最靠后匹配"选取**：同时出现多种报错时，可能命中较早但优先级更高的那一条。
- **端口占用只给定位命令**：`netstat -ano | findstr :PORT | findstr LISTENING` 需要用户再手动 `taskkill`，没有自动杀进程（避免误杀和 PowerShell/cmd 语法差异）。
- **命令执行结果识别仍有边界**：Enter 注入后会回读终端、以提示符返回判断命令结束，并对新增输出做本地规则/AI followup；但不解析退出码，也不保证"命令成功"（见上一条）。
- **AI 通路**：需要自备 OpenAI 兼容 API Key；会把最后 40 行终端文本发给第三方（可能含路径、代码片段、密钥等敏感信息）；真实云端延迟通常 1–5 秒；模型可能幻觉出错误的包名/命令（因此强制二次确认 + 风险扫描）。AI 只做过本地 mock 服务验证，没有用真实商业模型 Key 实测。
- **包名映射不完整**：未收录映射的模块按同名包尝试安装；模块名与 PyPI 包名不一致时会装错或失败；常见的本地模块名启发式可能误判。
- **权限与注入限制**：普通权限的 FixBubble 无法向"以管理员身份运行"的终端注入命令（UIPI），需以管理员身份启动；安全软件可能拦截全局热键/低级键盘钩子/`SendInput`；钩子安装失败时会降级为气泡抢焦点监听按键。
- **热键冲突**：`Alt+E` 会抢占 Chrome/Edge 的菜单快捷键，也可能与输入法/其他软件冲突；注册失败时只能改配置重启。
- **单行命令限制**：多行脚本、需要交互输入（密码/确认）的命令、依赖特定 shell 语法的命令（cmd 与 PowerShell 的 `;`/`&&` 差异）无法可靠支持；含 Tab 等控制字符的命令会被拒绝。
- **气泡细节**：没有历史记录、设置界面、主题切换、多语言；无边框圆角依赖 Windows 的 `-transparentcolor` 方案，极少数系统/主题下可能显示为直角深色窗口；`alpha 0.95` 在浅色壁纸下略偏灰；点击气泡会激活窗口。
- **工程化不足**：未打包 `.exe`（需要用户装 Python 与依赖），无代码签名（SmartScreen 可能提示），仅支持 Windows，无自动更新/安装器/CI；E2E 验证依赖本机桌面环境的手工脚本，未纳入仓库自动化。
- **竞争风险**：Windows Terminal 自带 AI 补全、Trae/Cursor 等 IDE 已内建终端报错修复；FixBubble 的差异点只在"本地毫秒级 + 不切窗口 + 低打扰"，护城河不深。
- **隐私**：本地日志会记录捕获文本末尾约 120 字符用于调试（`%LOCALAPPDATA%\FixBubble\fixbubble.log`），如终端里打印过密钥请清理日志。
