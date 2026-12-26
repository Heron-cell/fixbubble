"""命令行入口：启动服务、触发/退出、离线诊断、自检与环境体检。"""

from __future__ import annotations

import argparse
import json
import platform
import sys
import time
from pathlib import Path

from . import __version__
from .config import default_config_path, load_config
from .models import RISK_LABELS, SOURCE_LABELS
from .context import adapt_diagnosis
from .rules import diagnose
from .samples import selftest_summary
from .winutil import is_admin, parse_hotkey


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="fixbubble",
        description="FixBubble：终端报错就地诊断与一键修复（默认启动后台气泡服务）",
    )
    parser.add_argument("--version", action="version", version=f"FixBubble {__version__}")
    parser.add_argument("--config", metavar="PATH", help=r"配置文件路径（默认 %APPDATA%\FixBubble\config.json）")
    parser.add_argument("--log", metavar="PATH", help="日志文件路径（覆盖配置）")
    parser.add_argument("--no-tray", action="store_true", help="不启动系统托盘图标")

    group = parser.add_mutually_exclusive_group()
    group.add_argument("--trigger", action="store_true", help="让已运行的 FixBubble 立即诊断当前终端")
    group.add_argument("--quit", action="store_true", help="退出已运行的 FixBubble")
    group.add_argument("--diagnose", metavar="TEXT", help="离线诊断一段报错文本（不启动气泡）")
    group.add_argument("--diagnose-file", metavar="PATH", help="离线诊断文件里的报错文本")
    group.add_argument("--selftest", action="store_true", help="运行内置报错样例集自检")
    group.add_argument("--doctor", action="store_true", help="检查运行环境与配置")

    parser.add_argument("--json", action="store_true", help="配合 --diagnose 输出 JSON")
    parser.add_argument("--verbose", action="store_true", help="配合 --selftest 打印全部样例")
    return parser


def _print_diagnosis(text: str, as_json: bool, config_path: str | None) -> int:
    cfg = load_config(config_path)
    diag = adapt_diagnosis(diagnose(text, max_lines=cfg.capture_lines), text)
    if as_json:
        print(json.dumps(diag.to_dict(), ensure_ascii=False, indent=2))
        return 0 if diag.matched else 2

    if diag.matched:
        source = SOURCE_LABELS.get(diag.source, diag.source)
        print(f"[{source}] {diag.title} ({diag.rule_id or diag.source}) · 置信度 {diag.confidence:.2f} · 规则耗时 {diag.latency_ms:.2f}ms")
        print(f"原因：{diag.summary}")
        if diag.command:
            print(f"命令：{diag.command}")
            print(f"风险：{diag.risk}（{RISK_LABELS.get(diag.risk, diag.risk)}）")
        else:
            print("命令：无（这类报错需要手动修改代码，见上方原因）")
        if diag.note:
            print(f"备注：{diag.note}")
        if diag.matched_text:
            print(f"命中：{diag.matched_text}")
    else:
        print(f"[未命中] {diag.summary} · 规则耗时 {diag.latency_ms:.2f}ms")
        if diag.error_line:
            print(f"最后一行：{diag.error_line}")
    return 0 if diag.matched else 2


def _cmd_selftest(verbose: bool) -> int:
    summary = selftest_summary()
    for r in summary["results"]:
        if verbose or not r.passed:
            status = "PASS" if r.passed else "FAIL"
            print(f"[{status}] {r.name} -> {r.got_rule or '-'} | cmd={r.got_command!r} | risk={r.got_risk} | {r.latency_ms:.2f}ms")
            if not r.passed:
                print(f"       {r.detail}")
    print(
        f"\n自检结果：{summary['passed']}/{summary['total']} 通过（{summary['pass_rate'] * 100:.1f}%）"
    )
    print(
        f"规则判定耗时：平均 {summary['avg_ms']:.2f}ms · P50 {summary['p50_ms']:.2f}ms · 最大 {summary['max_ms']:.2f}ms"
    )
    print(f"样例总耗时：{summary['total_ms']:.1f}ms")
    return 0 if summary["passed"] == summary["total"] else 1


def _cmd_doctor(config_path: str | None) -> int:
    cfg = load_config(config_path)
    cfg_file = Path(config_path) if config_path else default_config_path()
    print(f"FixBubble {__version__}")
    print(f"Python: {platform.python_version()} | OS: {platform.platform()}")
    print(f"管理员权限: {'是' if is_admin() else '否（普通权限无法向管理员终端注入命令）'}")
    print(f"配置文件: {cfg_file}（{'存在' if cfg_file.exists() else '不存在，将使用默认值'}）")
    print(f"日志文件: {cfg.resolved_log_file()}")
    try:
        mods, vk = parse_hotkey(cfg.hotkey)
        print(f"主热键: {cfg.hotkey}（modifiers=0x{mods:x}, vk=0x{vk:x}）")
    except ValueError as exc:
        print(f"主热键配置错误: {exc}")
    try:
        qmods, qvk = parse_hotkey(cfg.quit_hotkey)
        print(f"退出热键: {cfg.quit_hotkey}（modifiers=0x{qmods:x}, vk=0x{qvk:x}）")
    except ValueError as exc:
        print(f"退出热键配置错误: {exc}")
    if cfg.ai_ready():
        print(f"AI 兜底: 已启用 | base_url={cfg.ai.base_url} | model={cfg.ai.model} | key={'已填写' if cfg.ai.api_key else '未填写'}")
    else:
        print(f"AI 兜底: 未启用（enabled={cfg.ai.enabled}, key={'已填写' if cfg.ai.api_key else '未填写'}）")
    for module in ("tkinter", "uiautomation", "pystray", "PIL"):
        try:
            __import__(module)
            print(f"依赖 {module}: 可用")
        except Exception as exc:
            print(f"依赖 {module}: 不可用（{exc}）")
    from .ocr import ocr_available

    print(f"窗口 OCR: {'可用' if ocr_available() else '不可用（IDE/普通窗口将只能靠剪贴板兜底）'}")
    from .control import control_instance_pids, list_control_windows

    hwnds = list_control_windows()
    if hwnds:
        pids = control_instance_pids()
        pid_text = f"PID {', '.join(str(p) for p in pids)}" if pids else "PID 未知"
        print(f"运行状态: 正在运行 {len(hwnds)} 个实例（{pid_text}）")
        if len(hwnds) > 1:
            print("提示: 存在多个实例，可执行 python -m fixbubble --quit 一次性全部退出")
    else:
        print("运行状态: 未运行")
    return 0


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    if args.trigger or args.quit:
        from .control import list_control_windows, post_control
        from .winutil import WM_APP_QUIT, WM_APP_TRIGGER

        if args.trigger:
            if post_control(WM_APP_TRIGGER):
                print("已向运行中的 FixBubble 发送诊断请求。")
                return 0
            print("没有找到正在运行的 FixBubble。请先运行：python -m fixbubble")
            return 1
        count = post_control(WM_APP_QUIT)
        if not count:
            print("没有找到正在运行的 FixBubble。")
            return 1
        deadline = time.monotonic() + 3.0
        remaining = list_control_windows()
        while remaining and time.monotonic() < deadline:
            time.sleep(0.1)
            remaining = list_control_windows()
        if remaining:
            print(f"已向 {count} 个 FixBubble 实例发送退出请求，但仍有 {len(remaining)} 个未响应（可能正在执行命令），请稍后重试或在任务管理器结束 pythonw.exe。")
            return 1
        print(f"已退出 {count} 个 FixBubble 实例。")
        return 0

    if args.diagnose is not None:
        return _print_diagnosis(args.diagnose, args.json, args.config)
    if args.diagnose_file:
        try:
            text = Path(args.diagnose_file).read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            print(f"读取文件失败：{exc}", file=sys.stderr)
            return 1
        return _print_diagnosis(text, args.json, args.config)
    if args.selftest:
        return _cmd_selftest(args.verbose)
    if args.doctor:
        return _cmd_doctor(args.config)

    # 默认：启动后台常驻服务（先做单实例检查，避免重复启动互抢热键/托盘）
    from .control import SingleInstance, control_instance_pids, list_control_windows

    guard = SingleInstance()
    if not guard.acquire():
        pids = control_instance_pids()
        who = f"（PID {', '.join(str(p) for p in pids)}）" if pids else ""
        print(f"FixBubble 已在运行{who}，本次启动已取消。")
        if pids:
            print("可用 --trigger 让已运行实例立即诊断，或用 --quit 退出已运行实例。")
        else:
            print("未发现它的控制窗口，可能上次退出时残留了后台进程，请在任务管理器结束 pythonw.exe 后重试。")
        return 0
    if list_control_windows():
        # 兼容旧版本没有互斥量保护的残留实例：同样不允许重复启动
        guard.release()
        pids = control_instance_pids()
        who = f"（PID {', '.join(str(p) for p in pids)}）" if pids else ""
        print(f"检测到已有 FixBubble 实例在运行{who}，本次启动已取消。")
        print("可执行 python -m fixbubble --quit 先退出旧实例，再重新启动。")
        return 0
    try:
        cfg = load_config(args.config)
        if args.log:
            cfg.log_file = args.log
        from .app import FixBubbleApp

        app = FixBubbleApp(cfg, tray_enabled=not args.no_tray)
        app.run()
    finally:
        guard.release()
    return 0
