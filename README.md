# FixBubble

> 终端报错，不用再复制粘贴：按一下 `Alt+E`，鼠标旁弹出修复气泡，`Enter` 执行，`Esc` 消失。

FixBubble 是一个 Windows 桌面小工具：读取当前终端最后 20 行输出，或截取活动窗口里鼠标附近的报错区域 → 本地规则库毫秒级定位常见报错并给出一行修复命令 → 鼠标旁浮现极简气泡 → 按 `Enter` 把命令敲回原终端并回车执行。本地规则未命中时，可选地调用 OpenAI 兼容的轻量 API 兜底。

![本地规则气泡](docs/screenshots/bubble-local-rule.png)

## 特性

- **极速**：本地规则平均 0.10ms 判定；Windows Terminal 捕获 + 诊断端到端实测约 47–51ms（含 UIA 文本读取）。
- **低打扰**：气泡出现在鼠标旁，不抢终端焦点（用低级键盘钩子接收 Enter/Esc），不碰剪贴板（`SendInput` 逐字符输入）。
- **单实例**：命名互斥量阻止重复启动（第二次启动直接提示并退出，不再互抢热键/托盘）；`--quit` 会退出全部实例并确认进程结束。
- **旧报错去重（0.1.4 增强）**：按终端窗口记录执行修复命令时的屏幕快照并落盘到 `%LOCALAPPDATA%\FixBubble\handled.json`（每终端最多 10 条、最多 32 个终端，重启可恢复）。修复后再按 `Alt+E`，若只是旧屏幕追加了正常输出，会提示「这条报错已经处理过」而不再重复给命令；此时按 `R` 可按原风险等级重新执行上次命令（`confirm` 仍需再确认）。新增输出里出现新报错时仍按新报错正常诊断（AI 命令同样适用，且不会重复请求 AI）。**记录正文用当前 Windows 用户的 DPAPI 加密后落盘（v3），磁盘上不出现明文命令、标题、摘要或终端文本**（正文内部仍用 SHA-256 行哈希做重叠判定）；终端窗口重建时依次按同 hwnd → 同标题 → 纯内容高重叠（≥60% 且至少 4 行）重绑定旧记录。
- **执行后回读与后台监控（0.1.4 增强）**：`Enter` 注入后先确认 1.2 秒内出现回显（否则不写记录），随后由**后台监控线程**等待命令结束，不阻塞气泡操作：
  - 回到提示符才算完成（静默长命令不会被误判完成，也不会提前写记录）；有真实输出且连续稳定 1.2 秒也视为完成；最长等 180 秒，超时记 `outcome=timeout`。
  - 命令执行期间按 `Alt+E` 会显示「修复命令正在执行中」气泡（不再沉默忽略，也不会重复诊断旧报错）；命令结束该气泡自动收起。
  - **PowerShell、cmd、bash 都会追加退出码探针**，完成后解析退出码：`0` 记 `outcome=success`，非 `0` 记 `outcome=failed` 并在旧报错气泡显示「退出码 N」。探针会显示在终端回显里，输出行会被过滤。
  - 完成后若出现新报错：本地规则优先自动弹泡；本地未命中但有严格报错信号且已配置 AI 时，自动调用 AI 兜底弹泡（AI 命令仍强制二次确认）。修复成功且能从提示符后认出原来失败的命令时，会再提示重新运行该命令，用来确认原报错是否消失。`pip install` 失败等场景会带着 `exit_code`/`outcome` 落盘并提示下一条修复建议。
- **本地优先**：内置 69 条本地规则（由 69 条常见报错样例覆盖验证），覆盖 Python/pip、端口、PowerShell、cmd、git、npm/Node、Docker、Go、C++ 等；无网络、无 API Key 也能用。诊断时会读取提示符里的 shell、目录和虚拟环境；目录中有 `.venv` 但当前未激活时，pip 命令会改用该虚拟环境的 Python。
- **可选 AI 兜底**：本地未命中时才请求 OpenAI 兼容接口；AI 生成的命令强制二次确认。
- **安全门禁**：单行校验、控制字符拒绝、命令风险扫描（safe / confirm / blocked）、仅向受支持终端自动输入、危险命令禁止自动执行。
- **终端与 IDE 窗口**：Windows Terminal（UI Automation 读取 `TermControl`）与传统 conhost / cmd（读取控制台屏幕缓冲区）；VS Code / Cursor / Trae 等 IDE 会先定位集成终端，再读无障碍文本或只 OCR 终端区域。截图文字必须同时像终端表面和终端报错，聊天和编辑器内容不会进入诊断。读取失败时可用剪贴板里的报错兜底。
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
python -m fixbubble --selftest      # 运行内置 69 条报错样例并打印命中率与耗时
python -m fixbubble --diagnose "ModuleNotFoundError: No module named 'cv2'"
python -m fixbubble --diagnose-file err.txt --json
python -m fixbubble --trigger       # 让正在运行的实例立即诊断当前终端（等价于按 Alt+E）
python -m fixbubble --quit          # 让正在运行的实例退出
python -m unittest discover -s tests
```

0.1.5 修正了虚拟环境提示符识别、PowerShell 长命令退出码探针被长度校验拒绝、配置里字符串 `false` 被当成开启 AI、标准库缺失被误建议 `pip install`、以及非 package.json / 非 Docker 报错误匹配等问题。`git init` 改为需要二次确认。

0.1.6 默认读取最后 20 行，并补上 IDE / 普通窗口的报错截取。IDE 里只有焦点已经在集成终端时才会自动输入命令；否则命令只复制到剪贴板，避免敲进编辑器或聊天框。

0.1.7 继续收紧 IDE 捕获：优先定位集成终端，只识别终端区域；无障碍树能找到终端时会先把焦点放过去再输入。命令会按提示符里的虚拟环境改写。cmd 与 bash 也追加退出码探针。修复成功后可提示重跑原命令。日志和发给 AI 的文本会脱敏。

## 交互说明

| 操作 | 效果 |
| --- | --- |
| `Alt+E`（可配置） | 读取当前终端最后 20 行，或截取窗口里的报错区域 → 显示诊断气泡 |
| `Enter` | 执行气泡里的修复命令（安全命令直接执行；需确认命令第一次按只进入确认态，再按一次才执行） |
| `Esc` | 关闭气泡并把焦点还给原终端 |
| `R`（仅旧报错气泡） | 还原并重新执行上次命令：`safe` 直接进入结果气泡，`confirm` 仍需再按一次 Enter，`blocked` 仍禁止执行 |
| `Alt+E`（命令执行中） | 显示「修复命令正在执行中」气泡（含已等待秒数）；命令结束自动收起，失败或有新报错时自动弹下一条修复提示 |
| 点击气泡 | 复制当前修复命令到剪贴板（1.6 秒提示） |
| 无操作 30 秒 | 自动隐藏 |
| `Ctrl+Alt+Q` | 退出 FixBubble |

## 配置

`%APPDATA%\FixBubble\config.json`：

```json
{
  "hotkey": "alt+e",
  "quit_hotkey": "ctrl+alt+q",
  "capture_lines": 20,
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
- 其它环境变量：`FIXBUBBLE_CONFIG`（配置文件路径）、`FIXBUBBLE_HOTKEY`、`FIXBUBBLE_LOG_FILE`、`FIXBUBBLE_HANDLED_FILE`（旧报错去重加密记录路径，默认 `%LOCALAPPDATA%\FixBubble\handled.json`，内容为用户 DPAPI 加密的 JSON 信封）。
- 注意：`Alt+E` 是 Chrome/Edge 的菜单快捷键，FixBubble 注册后会全局占用它；介意的话在配置里改成 `ctrl+alt+e` 等组合。

## 安全模型

1. **基础校验**：只接受单行、≤512 字符、无控制字符的命令，拒绝多行命令；
2. **风险扫描**：正则扫描 `rm -rf`、`format`、强制推送、管道执行远程脚本、`Invoke-Expression`、`-EncodedCommand`、`DROP TABLE`、`shutdown`、删除系统目录等；命中 `blocked` 时只能点击复制，`confirm` 时必须二次按 Enter；
3. **只向终端注入**：目标窗口必须是 Windows Terminal 或 conhost；若是 IDE，还要求当前焦点在集成终端里。注入前会重新切前台并校验焦点；
4. **不覆盖剪贴板**：用 `SendInput` + `KEYEVENTF_UNICODE` 逐字符输入，再单独发 Enter；
5. **AI 命令最低 confirm**：无论模型自称多安全，AI 生成的命令永远需要二次确认，并再次经过同样的校验和风险扫描。

## 项目结构

```
fixbubble/
  rules.py     本地规则库（69 条规则、多模式与动态 builder）
  samples.py   内置报错样例集与自检统计（69 条）
  capture.py   Windows Terminal（UIA）/ conhost / IDE 终端捕获、剪贴板兜底
  ocr.py       窗口截图与 Windows 系统 OCR
  context.py   从提示符识别 shell、目录、虚拟环境，并改写修复命令
  privacy.py   日志与 AI 外发文本脱敏
  injector.py  单行校验、风险扫描、Unicode 注入 + Enter、退出码探针
  stale.py     旧报错去重（行哈希快照重叠判定、噪声过滤、R 重试还原、DPAPI 加密落盘、窗口重绑定与内容兜底匹配、结果归类）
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

- 单元测试：`115 tests OK`（规则、样例、风险扫描、AI 解析与 mock 服务、配置、捕获清洗、OCR 文本纠错与误报拒绝、提示符环境识别、虚拟环境命令改写、脱敏、旧报错去重、噪声过滤、严格新报错判定、退出码探针解析与结果归类、DPAPI 加密落盘/防篡改/不保存明文、HandledStore 限额/容错/窗口重绑定/内容兜底匹配、R 重试还原、单实例互斥）
- 内置样例自检：`69/69 通过`，单条规则判定平均 `0.11ms`、P50 `0.09ms`、最大 `0.56ms`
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
- 0.1.4 增强验证（真实桌面，全部 PASS）：
  - 退出码探针：`pip install wcwidth` → `monitor ... completed=True had_error=False exit_code=0 outcome=success`，记录 `handled saved ... outcome=success`；`pip install missing_pkg_zzz9` → `monitor ... had_error=True exit_code=1 outcome=failed` → 本地 `followup ... source=rule rule=pip_no_matching_version`
  - AI followup 真实桌面 E2E（mock OpenAI）：AI 返回会失败的命令（stderr 输出 `ZzzFluxError`、退出码 1）→ 两次 Enter 执行 → `monitor ... exit_code=1 outcome=failed` → 自动发起第 2 次 AI 请求 → `followup sid=1 source=ai command='echo fixbubble_ai_followup_ok' risk=confirm` 且气泡自动弹出（请求数 1→2）
  - 静默长命令（`python -c "import time; time.sleep(7)"`）：注入 1.5 秒后仍无 `handled saved`/`monitor`；执行中按 `Alt+E` → `running sid=3 ... elapsed=2.0s` 气泡出现；7.1 秒结束后 `monitor ... exit_code=0 outcome=success` 才写记录，执行中气泡自动收起
  - 加密落盘：`handled.e2e.json` 为 `{"version": 3, "protected": "dpapi", "blob": ...}`，不含命令/标题/行哈希/终端文本，同用户重新加载可恢复记录并命中旧报错判定

## 已知限制与不足

- **IDE 注入仍受焦点限制**：无障碍树能找到集成终端时，Enter 会先把焦点放进终端再输入。Trae 等窗口若关闭了无障碍树，读不到终端控件，Alt+E 仍可用截图 OCR 诊断，但 Enter 不会自动敲命令，只会把命令复制到剪贴板。请先点进集成终端再粘贴。tmux/mintty、WSL 独立窗口仍不直接读缓冲区，同样走截图 OCR。
- **OCR 不是终端原文**：系统 OCR 会把中文拆开、把相近字符认错，规则因此可能漏匹配；截图也只能看到窗口当前可见区域，滚出屏幕的报错读不到。
- **读的是屏幕文本，不是结构化的"最后 N 行输出"**：依赖 UIA 文本 / 控制台缓冲区；小窗口、进度条、全屏 TUI（vim/htop）或清屏会影响判断；窗口太小时可读行数受实际屏幕限制。
- **"80% 基础报错"尚未被真实世界数据证明**：69/69 是精选的常见报错模板；真实项目里的长尾错误、框架专属错误、业务逻辑错误大多需要 AI 或人工。信息型规则（语法错误、None 调用、KeyError 等）只能解释，不能一键修复。
- **退出码探针依赖提示符识别**：PowerShell、cmd、bash 会在修复命令后追加退出码探针；提示符认不出来时不追加，只能按“返回提示符 + 严格报错信号 + 常见成功输出”推断。探针会显示在终端回显里，输出行会被过滤。若原命令有语法错误导致探针没执行，则退回严格报错/成功输出归类。命令退出码为 0 仍不等于原报错已经消失，因此成功后如果能认出原来的命令，会再提示重跑。新增输出的严格报错信号是固定正则集（traceback、`ERROR:`、异常类名、`command not found`、`npm ERR!`、`FAILED` 等），不符合形态的自定义业务报错仍会被忽略，需要自行看终端。
- **容量、隐私与自动提示边界**：每个终端最多保留 10 条已处理记录、最多 32 个终端，超出按时间淘汰；记录文件为 `version: 3` 的 DPAPI 加密信封（绑定当前 Windows 用户，换用户/换机器无法解密，加载结果为 0，旧版 v1/v2 文件会被忽略），**磁盘上不含任何明文命令、标题、摘要、行哈希或终端文本**；但程序日志仍会记录捕获预览（见下条隐私）。终端窗口重建时按「同 hwnd → 同标题 → 纯内容高重叠（≥60% 且 ≥4 行）」重绑定；纯内容兜底可能把另一个终端里几乎一样的旧报错也认成同一条（此时按 `R` 重试或刷新屏幕即可，不会自动执行）。命令执行中按 `Esc` 收起了「执行中」气泡后，若随后失败不会自动弹 followup（记录仍会落盘，下次 `Alt+E` 按 `fresh_after_exec` 诊断）；未配置 AI 且本地未命中时不会自动弹窗。Acrylic/DPAPI 之外的降级路径（非 Windows）会把哈希 JSON 退回明文包裹（本工具仅支持 Windows）。若注入后 1.2 秒内屏幕完全无变化，去重记录不会写入（下次按热键会重新诊断旧报错）；单条命令后台观察硬上限 180 秒，超时记 `outcome=timeout` 并提示「尚未确认完成」。
- **单实例作用域**：互斥量只在同一 Windows 登录会话内生效（不同用户/RDP 会话各自可运行一个实例）；旧版本残留的无窗口僵尸进程会占住互斥量，需要手动结束 pythonw.exe（0.1.1 已修复 `--quit` 后残留僵尸进程的问题）。
- **多错误并存时按"优先级 + 最靠后匹配"选取**：同时出现多种报错时，可能命中较早但优先级更高的那一条。
- **端口占用只给定位命令**：`netstat -ano | findstr :PORT | findstr LISTENING` 需要用户再手动 `taskkill`，没有自动杀进程（避免误杀和 PowerShell/cmd 语法差异）。
- **命令执行结果判定边界**：Enter 注入后会由后台监控等待命令结束，PowerShell 下解析退出码探针，非 PowerShell 环境只能按提示符返回 + 报错信号/成功输出推断（见上一条）。
- **AI 通路**：需要自备 OpenAI 兼容 API Key；会把脱敏后的最后 20 行终端文本发给第三方（路径和代码片段仍可能发出，常见密钥和令牌会替换成 `***`）；真实云端延迟通常 1–5 秒；模型可能幻觉出错误的包名/命令（因此强制二次确认 + 风险扫描）。AI 首发与 AI followup 均已在真实桌面用本地 mock OpenAI 服务端到端验证（请求计数、强制 confirm、自动弹泡），但**没有用真实商业模型 Key 实测**——需要你提供/配置真实 Key 才能验证云端模型的实际返回质量与延迟；另外 AI followup 仅在“本地规则未命中的新报错 + 已配置 AI”时自动触发，默认关闭。
- **包名映射不完整**：未收录映射的模块按同名包尝试安装；模块名与 PyPI 包名不一致时会装错或失败；常见的本地模块名启发式可能误判。
- **权限与注入限制**：普通权限的 FixBubble 无法向"以管理员身份运行"的终端注入命令（UIPI），需以管理员身份启动；安全软件可能拦截全局热键/低级键盘钩子/`SendInput`；钩子安装失败时会降级为气泡抢焦点监听按键。
- **热键冲突**：`Alt+E` 会抢占 Chrome/Edge 的菜单快捷键，也可能与输入法/其他软件冲突；注册失败时只能改配置重启。
- **单行命令限制**：多行脚本、需要交互输入（密码/确认）的命令、依赖特定 shell 语法的命令（cmd 与 PowerShell 的 `;`/`&&` 差异）无法可靠支持；含 Tab 等控制字符的命令会被拒绝。
- **气泡细节**：没有历史记录、设置界面、主题切换、多语言；无边框圆角依赖 Windows 的 `-transparentcolor` 方案，极少数系统/主题下可能显示为直角深色窗口；`alpha 0.95` 在浅色壁纸下略偏灰；点击气泡会激活窗口。
- **工程化不足**：未打包 `.exe`（需要用户装 Python 与依赖），无代码签名（SmartScreen 可能提示），仅支持 Windows，无自动更新/安装器/CI；E2E 验证依赖本机桌面环境的手工脚本，未纳入仓库自动化。
- **竞争风险**：Windows Terminal 自带 AI 补全、Trae/Cursor 等 IDE 已内建终端报错修复；FixBubble 的差异点只在"本地毫秒级 + 不切窗口 + 低打扰"，护城河不深。
- **隐私**：本地日志会记录捕获文本末尾约 120 字符用于调试，写入前会脱敏常见密钥和令牌（`%LOCALAPPDATA%\FixBubble\fixbubble.log`）。脱敏覆盖不了所有自定义密钥格式，终端里打印过敏感信息时仍应清理日志。
