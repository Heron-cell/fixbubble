"""FixBubble 主应用：串联热键、终端捕获、本地诊断、AI 兜底、气泡与终端注入。"""

from __future__ import annotations

import logging
import queue
import threading
import time
import tkinter as tk
from typing import Any

from . import __version__
from .ai import AIError
from .ai import analyze as ai_analyze
from .bubble import BubbleView, BubbleWindow
from .capture import CaptureResult, capture_from_window, capture_terminal, warmup_uia
from .config import Config
from .context import adapt_diagnosis, extract_failed_command, rerun_diagnosis
from .privacy import redact_secrets
from .control import ControlThread
from .injector import (
    EXIT_PROBE_MARKER,
    execute_in_terminal,
    finalize_risk,
    parse_exit_probe,
    wrap_with_exit_probe,
)
from .models import RISK_BLOCKED, RISK_CONFIRM, Diagnosis
from .rules import diagnose, is_prompt_line, looks_like_fresh_error
from .stale import (
    HandledRecord,
    HandledStore,
    check_stale,
    classify_outcome,
    diagnosis_from_record,
    find_overlap,
    make_handled,
    snapshot_lines,
    strip_noise_lines,
)

VERIFY_CHANGED_TIMEOUT = 1.2  # 注入后等待终端文本出现变化（命令回显）的最长时间
MONITOR_MAX_SEC = 180.0       # 后台等待命令结束（返回提示符）的硬上限，覆盖慢命令 / 长构建
STABLE_POLLS = 8              # 没有等到提示符但有真实输出且连续稳定这么多次，也视为命令结束
POLL_SEC = 0.15
from .winutil import (
    enable_dpi_awareness,
    force_foreground,
    get_cursor_pos,
    get_foreground_window,
    get_window_info,
    is_admin,
    is_window,
    set_clipboard_text,
)


def setup_logger(cfg: Config) -> logging.Logger:
    logger = logging.getLogger("fixbubble")
    logger.setLevel(logging.INFO)
    logger.handlers.clear()
    logger.propagate = False
    path = cfg.resolved_log_file()
    handler: logging.Handler
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        handler = logging.FileHandler(path, encoding="utf-8")
    except OSError:
        handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter("%(asctime)s | %(levelname)s | %(message)s"))
    logger.addHandler(handler)
    return logger


class FixBubbleApp:
    def __init__(self, config: Config, logger: logging.Logger | None = None, tray_enabled: bool = True) -> None:
        self.cfg = config
        self.log = logger or setup_logger(config)
        self.tray_enabled = tray_enabled

        self.events: queue.Queue[tuple[Any, ...]] = queue.Queue()
        self.root: tk.Tk | None = None
        self.bubble: BubbleWindow | None = None
        self.control: ControlThread | None = None
        self._tray_icon = None

        self.session_id = 0
        self.target_hwnd = 0
        self.capture_result: CaptureResult | None = None
        self.diagnosis: Diagnosis | None = None
        self.phase = "idle"  # idle / loading / ai_loading / result / stale / not_found / notice / executing / running
        self.confirm_armed = False
        self.last_total_ms = 0.0
        # 旧报错去重：按终端窗口保存已处理记录（落盘，重启可恢复）
        self.stale_record: HandledRecord | None = None
        self.handled_store = HandledStore()
        self._pending_exec: dict[str, Any] | None = None
        # 正在后台等待结束的修复命令（非阻塞：执行期间仍可 Alt+E 查看进度）
        self.running: dict[str, Any] | None = None
        self._run_seq = 0
        self._anchor = (0, 0)
        self._last_trigger_ts = 0.0
        self._last_key_ts = 0.0
        self._auto_hide_job: str | None = None
        self._flash_job: str | None = None
        self._flash_text = ""
        self._flash_until = 0.0

    # ------------------------------------------------------------------ 启动 / 退出
    def run(self) -> None:
        enable_dpi_awareness()
        self.root = tk.Tk()
        self.root.withdraw()
        self.root.title("FixBubble")
        self.bubble = BubbleWindow(
            self.root,
            on_enter=lambda: self._handle_key("enter"),
            on_escape=lambda: self._handle_key("escape"),
            on_copy=self._copy_command,
        )
        self.control = ControlThread(
            hotkey=self.cfg.hotkey,
            quit_hotkey=self.cfg.quit_hotkey,
            on_trigger=lambda: self.events.put(("trigger",)),
            on_key=lambda key: self.events.put(("key", key)),
            on_quit=lambda: self.events.put(("quit",)),
            logger=lambda msg: self.log.info("control: %s", msg),
        )
        self.control.start()
        if self.control.start_error:
            self.log.error("控制线程：%s", self.control.start_error)
            # 气泡里的 Esc 依然可用（钩子已装好），这里给用户一个明确提示
            self.root.after(150, lambda: self._show_notice("FixBubble 启动提示", self.control.start_error, badge="热键不可用", badge_kind="error"))

        if self.cfg.ai_ready():
            self.log.info("AI 兜底已启用：%s / %s", self.cfg.ai.base_url, self.cfg.ai.model)
        else:
            self.log.info("AI 兜底未启用（纯本地规则模式）")

        loaded = self.handled_store.load()
        if loaded:
            self.log.info("旧报错去重：已从 %s 恢复 %d 条记录", self.handled_store.path, loaded)

        threading.Thread(target=warmup_uia, name="fixbubble-warmup", daemon=True).start()

        if self.tray_enabled:
            self._start_tray()

        self.log.info(
            "FixBubble %s 启动完成 | 热键=%s 退出热键=%s | 管理员=%s | 日志=%s",
            __version__,
            self.cfg.hotkey,
            self.cfg.quit_hotkey,
            is_admin(),
            self.cfg.resolved_log_file(),
        )

        self.root.after(15, self._pump)
        try:
            self.root.mainloop()
        finally:
            self._shutdown()

    def quit(self) -> None:
        self.log.info("收到退出请求")
        self._cancel_auto_hide()
        if self.control:
            self.control.set_key_active(False)
        if self.bubble:
            self.bubble.hide()
        if self._tray_icon is not None:
            try:
                self._tray_icon.stop()
            except Exception:
                pass
        if self.root is not None:
            try:
                self.root.quit()
            except tk.TclError:
                pass

    def _shutdown(self) -> None:
        try:
            if self.control:
                self.control.set_key_active(False)
                self.control.stop()
        except Exception:
            pass
        if self._tray_icon is not None:
            try:
                self._tray_icon.stop()
            except Exception:
                pass
        try:
            if self.bubble:
                self.bubble.destroy()
        except Exception:
            pass
        try:
            if self.root is not None:
                self.root.destroy()
        except Exception:
            pass

    def _start_tray(self) -> None:
        try:
            from .tray import create_tray

            icon = create_tray(
                on_trigger=lambda: self.events.put(("tray_trigger",)),
                on_quit=lambda: self.events.put(("tray_quit",)),
                tooltip=f"FixBubble · {self.cfg.hotkey} 一键诊断修复",
            )
            self._tray_icon = icon
            threading.Thread(target=icon.run, name="fixbubble-tray", daemon=True).start()
            self.log.info("系统托盘已启动")
        except Exception as exc:
            self.log.info("系统托盘不可用（不影响主功能）：%s", exc)

    # ------------------------------------------------------------------ UI 事件泵
    def _pump(self) -> None:
        try:
            while True:
                ev = self.events.get_nowait()
                kind = ev[0]
                if kind == "trigger" or kind == "tray_trigger":
                    self.trigger()
                elif kind == "key":
                    self._handle_key(ev[1])
                elif kind == "quit" or kind == "tray_quit":
                    self.quit()
                    return
                elif kind == "capture_done":
                    self._on_capture_done(ev[1], ev[2])
                elif kind == "ai_done":
                    self._on_ai_done(ev[1], ev[2])
                elif kind == "ai_error":
                    self._on_ai_error(ev[1], ev[2])
                elif kind == "inject_done":
                    self._on_inject_done(ev[1], ev[2])
                elif kind == "monitor_done":
                    self._on_monitor_done(ev[1], ev[2], ev[3], ev[4])
                elif kind == "followup":
                    self._on_followup(ev[1], ev[2], ev[3])
        except queue.Empty:
            pass
        except Exception as exc:  # 防御：单个事件异常不能拖垮 UI 线程
            self.log.exception("事件处理异常：%s", exc)
        if self.root is not None:
            self.root.after(15, self._pump)

    # ------------------------------------------------------------------ 触发与捕获
    def trigger(self) -> None:
        now = time.perf_counter()
        if now - self._last_trigger_ts < 0.2:
            return
        if self.phase == "executing":
            return
        self._last_trigger_ts = now
        if self.running is not None:
            # 修复命令仍在后台执行：不重复诊断旧报错，改为显示执行中提示
            self._show_running_bubble()
            return

        self.session_id += 1
        sid = self.session_id
        self.diagnosis = None
        self.capture_result = None
        self.stale_record = None
        self.confirm_armed = False
        self.phase = "loading"
        self._clear_flash_state()

        fg = get_foreground_window()
        info = get_window_info(fg)
        if info.is_own_process and self.target_hwnd and is_window(self.target_hwnd):
            hwnd = self.target_hwnd
        else:
            hwnd = fg
            self.target_hwnd = hwnd

        mx, my = get_cursor_pos()
        self._anchor = (mx, my)
        self.log.info(
            "trigger sid=%d hwnd=%s class=%s exe=%s own=%s cursor=(%d,%d)",
            sid, hwnd, info.class_name or "-", info.exe_name or "-", info.is_own_process, mx, my,
        )

        assert self.control is not None
        self.control.set_key_active(True)
        self._show_view(self._loading_view(), focus_fallback=not self.control.hook_installed)
        self._reset_auto_hide()

        threading.Thread(target=self._capture_worker, args=(sid, hwnd), name=f"fixbubble-capture-{sid}", daemon=True).start()

    def _capture_worker(self, sid: int, hwnd: int) -> None:
        t0 = time.perf_counter()
        try:
            cap = capture_terminal(hwnd, max_lines=self.cfg.capture_lines, allow_clipboard=True)
        except Exception as exc:  # 捕获线程绝不向外抛
            cap = CaptureResult(hwnd=hwnd, note=f"捕获异常：{exc}")
        capture_ms = (time.perf_counter() - t0) * 1000
        self.events.put(("capture_done", sid, (cap, capture_ms)))

    def _on_capture_done(self, sid: int, payload: tuple[CaptureResult, float]) -> None:
        if sid != self.session_id:
            return
        cap, capture_ms = payload
        self.capture_result = cap
        self.log.info(
            "capture sid=%d source=%s chars=%d took=%.1fms fallback=%s note=%s preview=%r",
            sid, cap.source or "-", cap.chars, capture_ms, cap.fallback, cap.note or "-", redact_secrets(cap.text[-120:]),
        )
        if not cap.ok:
            self.phase = "not_found"
            self._show_view(self._not_found_view(cap), focus_fallback=not self.control.hook_installed)
            return

        diag = diagnose(cap.text, max_lines=self.cfg.capture_lines)
        diag = adapt_diagnosis(diag, cap.text)
        if diag.error_line == "":
            diag.error_line = cap.error_line
        if diag.command:
            diag.risk = finalize_risk(diag.command, diag.risk)
        self.diagnosis = diag
        self.last_total_ms = capture_ms + diag.latency_ms
        self.log.info(
            "diagnose sid=%d rule=%s matched=%s command=%r risk=%s confidence=%.2f rule_ms=%.2f total_ms=%.1f",
            sid, diag.rule_id or "-", diag.matched, diag.command, diag.risk, diag.confidence, diag.latency_ms, self.last_total_ms,
        )

        # 旧报错去重：如果这个终端刚执行过修复命令，先判断本次命中是不是执行前的残留旧报错
        analysis_text = cap.text
        stale_pair: tuple[Diagnosis, HandledRecord] | None = None
        if cap.hwnd and not cap.fallback:
            dirty = False
            match_source = "hwnd"
            records = self.handled_store.for_hwnd(cap.hwnd)
            if not records and cap.window_title:
                # 终端窗口重建后 hwnd 会变：按窗口标题找到旧记录，再用快照重叠确认是否是同一终端
                records = self.handled_store.for_window_title(cap.window_title)
                match_source = "title"
            if not records:
                # 窗口重建且标题也改了：再按"内容高度重叠 + 旧报错仍在"兜底
                found = self.handled_store.find_content_match(cap.text)
                if found is not None:
                    records = [found[0]]
                    match_source = "content"
            for handled in records:
                check = check_stale(handled, cap.text)
                if check.record_gone:
                    self.handled_store.remove(handled)
                    dirty = True
                    self.log.info(
                        "stale_clear sid=%d hwnd=%s rule=%s reason=snapshot_changed",
                        sid, cap.hwnd, handled.rule_id or handled.source,
                    )
                    continue
                if handled.hwnd != cap.hwnd:
                    old_hwnd = handled.hwnd
                    self.handled_store.rebind(handled, cap.hwnd)
                    handled.window_title = (cap.window_title or "").strip() or handled.window_title
                    dirty = True
                    self.log.info(
                        "stale_rebind sid=%d old_hwnd=%s new_hwnd=%s via=%s title=%r rule=%s",
                        sid, old_hwnd, cap.hwnd, match_source, cap.window_title, handled.rule_id or handled.source,
                    )
                appended = check.appended_text
                # 先剔除提示符行和注入命令回显行，避免路径/命令里的 error/failed 被误判为新报错
                cleaned = strip_noise_lines(appended, handled.command)
                fresh_diag = diagnose(cleaned, max_lines=self.cfg.capture_lines) if cleaned.strip() else None
                if fresh_diag is not None:
                    fresh_diag = adapt_diagnosis(fresh_diag, cleaned)
                if fresh_diag is not None and fresh_diag.matched:
                    # 修复命令之后出现了新的报错：只按新增输出诊断，不再回落到旧报错
                    if fresh_diag.command:
                        fresh_diag.risk = finalize_risk(fresh_diag.command, fresh_diag.risk)
                    self.log.info(
                        "fresh_after_exec sid=%d rule=%s command=%r risk=%s override_rule=%s",
                        sid, fresh_diag.rule_id or "-", fresh_diag.command, fresh_diag.risk, diag.rule_id or "-",
                    )
                    diag = fresh_diag
                    self.diagnosis = diag
                    self.last_total_ms = capture_ms + diag.latency_ms
                    analysis_text = cleaned
                elif cleaned.strip() and looks_like_fresh_error(cleaned):
                    # 新增输出里出现真正的报错信号但本地规则没命中：交给 AI / 未命中提示，同样不再回落到旧报错
                    if fresh_diag is None:
                        fresh_diag = adapt_diagnosis(diagnose(cleaned, max_lines=self.cfg.capture_lines), cleaned)
                    self.log.info("fresh_after_exec sid=%d matched=False error_line=%r", sid, fresh_diag.error_line)
                    diag = fresh_diag
                    self.diagnosis = diag
                    self.last_total_ms = capture_ms + diag.latency_ms
                    analysis_text = cleaned
                else:
                    self.log.info(
                        "stale sid=%d rule=%s handled_command=%r overlap=%d/%d appended_chars=%d noise_chars=%d",
                        sid, diag.rule_id or "-", handled.command, check.overlap, len(handled.line_hashes), len(appended), len(appended) - len(cleaned),
                    )
                    stale_pair = (diag, handled)
                break
            if dirty:
                self.handled_store.save()
        if stale_pair is not None:
            old_diag, record = stale_pair
            self.stale_record = record
            self.diagnosis = None
            self.phase = "stale"
            assert self.control is not None
            self.control.set_key_active(True, retry=True)  # 旧报错气泡额外拦截 R 键用于重试
            self._show_view(self._stale_view(old_diag, record), focus_fallback=not self.control.hook_installed)
            return

        if diag.matched:
            self.phase = "result"
            self.confirm_armed = False
            self._show_view(self._result_view(), focus_fallback=not self.control.hook_installed)
        elif self.cfg.ai_ready():
            self.phase = "ai_loading"
            self._show_view(self._ai_loading_view(cap, diag), focus_fallback=not self.control.hook_installed)
            threading.Thread(target=self._ai_worker, args=(sid, analysis_text), name=f"fixbubble-ai-{sid}", daemon=True).start()
        else:
            self.phase = "not_found"
            self._show_view(self._not_found_view(cap, diag), focus_fallback=not self.control.hook_installed)

    # ------------------------------------------------------------------ AI 兜底
    def _ai_worker(self, sid: int, text: str) -> None:
        try:
            diag = ai_analyze(text, self.cfg.ai, max_lines=self.cfg.capture_lines)
            self.events.put(("ai_done", sid, diag))
        except AIError as exc:
            self.events.put(("ai_error", sid, str(exc)))
        except Exception as exc:
            self.events.put(("ai_error", sid, f"AI 请求异常：{exc}"))

    def _on_ai_done(self, sid: int, diag: Diagnosis) -> None:
        if sid != self.session_id or self.phase != "ai_loading":
            return
        if diag.command:
            diag.risk = finalize_risk(diag.command, diag.risk)
            if diag.risk == "safe":
                diag.risk = RISK_CONFIRM  # AI 生成的命令永远需要二次确认
        self.diagnosis = diag
        self.confirm_armed = False
        self.phase = "result"
        self.log.info(
            "ai_done sid=%d rule=%s command=%r risk=%s ai_ms=%.1f",
            sid, "ai", diag.command, diag.risk, diag.latency_ms,
        )
        self._show_view(self._result_view(), focus_fallback=not self.control.hook_installed)

    def _on_ai_error(self, sid: int, message: str) -> None:
        if sid != self.session_id or self.phase != "ai_loading":
            return
        self.log.warning("ai_error sid=%d %s", sid, message)
        self.phase = "not_found"
        cap = self.capture_result or CaptureResult()
        self._show_view(self._not_found_view(cap, self.diagnosis, ai_error=message), focus_fallback=not self.control.hook_installed)

    # ------------------------------------------------------------------ 视图
    def _show_view(self, view: BubbleView, focus_fallback: bool = False) -> None:
        assert self.bubble is not None
        if self.bubble.visible:
            self.bubble.update(view)
        else:
            self.bubble.show(view, self._anchor)
        if focus_fallback:
            self.bubble.focus_force()

    def _loading_view(self) -> BubbleView:
        return BubbleView(
            title="正在读取报错",
            badge="读取中",
            badge_kind="pending",
            hint="Esc 取消",
            hint_kind="normal",
            loading=True,
        )

    def _ai_loading_view(self, cap: CaptureResult, diag: Diagnosis | None) -> BubbleView:
        last = cap.error_line or (diag.error_line if diag else "")
        summary = f"最后一行：{last[:150]}" if last else "本地规则库没有命中这条报错，正在请求 AI 分析。"
        return BubbleView(
            title="本地规则未命中 · AI 分析中",
            summary=summary,
            badge="AI 分析中",
            badge_kind="ai",
            hint="Esc 关闭",
            hint_kind="normal",
            extra=f"来源：{cap.source_label} · 已读取 {cap.chars} 字符",
            loading=True,
        )

    def _result_view(self) -> BubbleView:
        diag = self.diagnosis
        if diag is None:
            return self._loading_view()

        if diag.source == "ai":
            badge = f"AI 分析 · {diag.latency_ms / 1000:.1f}s"
            badge_kind = "ai"
        else:
            badge = f"本地规则 · {self.last_total_ms:.0f}ms"
            badge_kind = "rule"
        if diag.risk == RISK_CONFIRM:
            badge += " · 需确认"
            badge_kind = "warn"
        elif diag.risk == RISK_BLOCKED:
            badge += " · 已拦截"
            badge_kind = "error"

        extra_parts: list[str] = []
        if diag.note:
            extra_parts.append(diag.note)
        if diag.matched_text and diag.source == "rule":
            extra_parts.append(f"命中：{diag.matched_text[:110]}")
        cap = self.capture_result
        if cap is not None:
            if cap.source == "clipboard":
                extra_parts.append("来源：剪贴板兜底")
            elif cap.source in ("screen-ocr", "ide-uia") or (cap.source and diag.source == "ai"):
                extra_parts.append(f"来源：{cap.source_label}")
        extra = " · ".join(extra_parts)
        if len(extra) > 220:
            extra = extra[:217] + "..."

        flash = ""
        if self._flash_text and time.perf_counter() < self._flash_until:
            flash = self._flash_text

        if flash:
            hint, hint_kind = flash, "normal"
        elif not diag.command:
            hint, hint_kind = "Esc 关闭", "normal"
        elif diag.risk == RISK_BLOCKED:
            hint = "该命令风险过高，已禁止自动执行 · 点击复制 · Esc 关闭"
            hint_kind = "error"
        elif diag.risk == RISK_CONFIRM:
            if self.confirm_armed:
                hint, hint_kind = "再次按 Enter 立即执行 · Esc 取消", "warn"
            elif diag.source == "ai":
                hint, hint_kind = "AI 生成的命令 · 再按一次 Enter 确认执行 · Esc 取消", "warn"
            else:
                hint, hint_kind = "该命令有一定风险 · 再按一次 Enter 确认执行 · Esc 取消", "warn"
        else:
            if cap is not None and cap.source in ("ide-uia", "screen-ocr"):
                hint, hint_kind = "先点进集成终端再按 Enter 执行 · Esc 关闭 · 点击复制", "normal"
            else:
                hint, hint_kind = "Enter 执行 · Esc 关闭 · 点击复制", "normal"

        return BubbleView(
            title=diag.title,
            summary=diag.summary,
            command=diag.command,
            badge=badge,
            badge_kind=badge_kind,
            hint=hint,
            hint_kind=hint_kind,
            extra=extra,
            loading=False,
        )

    def _stale_view(self, diag: Diagnosis | None, handled: HandledRecord) -> BubbleView:
        """执行过修复命令后再次命中同一段旧报错时的提示（不提供自动执行）。"""
        outcome = handled.outcome or ("timeout" if not handled.completed else ("failed" if handled.had_error else "completed"))
        code_note = ""
        if handled.exit_code is not None:
            code_note = f"（退出码 {handled.exit_code}）"
        if outcome == "timeout" or not handled.completed:
            title = "上次命令尚未确认完成"
            badge, badge_kind = "未确认完成", "warn"
            summary = (
                "上次已在此终端输入修复命令，但等待超时仍没看到命令返回提示符（可能仍在执行，或命令卡住了）。"
                "当前命中的仍是执行前的旧报错：若命令还在跑请稍候；需要重试可按 R，"
                f"或按 Esc 关闭后稍等再按 {self.cfg.hotkey}。"
            )
        elif outcome == "failed" or handled.had_error:
            title = "上次修复命令报错了"
            badge, badge_kind = f"命令失败{code_note}", "warn"
            summary = (
                f"上次已在此终端执行修复命令，但命令失败{code_note}；当前命中的仍是执行前的旧报错。"
                "请先看终端里的新报错；也可以按 R 重新执行上次命令，"
                f"或按 Esc 关闭后再按 {self.cfg.hotkey} 诊断。"
            )
        elif outcome == "success":
            title = "这条报错已经处理过"
            badge, badge_kind = f"旧报错 · 已验证成功{code_note}", "info"
            summary = (
                f"上次修复命令已成功完成{code_note}，当前命中的仍是执行前的同一段旧报错。"
                "命令已生效，忽略即可；如果问题仍在，按 R 可重新执行上次命令，"
                f"或重新运行你的程序刷新输出后再按 {self.cfg.hotkey}。"
            )
        else:
            title = "这条报错已经处理过"
            badge, badge_kind = "旧报错 · 已处理", "info"
            summary = (
                "上次已在此终端执行过修复命令（命令已完成，未发现新报错），当前命中的仍是执行前的同一段旧报错。"
                "如果命令已生效，忽略即可；如果问题仍在，按 R 可重新执行上次命令，"
                f"或重新运行你的程序刷新输出后再按 {self.cfg.hotkey}。"
            )
        extra_parts = [f"上次执行：{handled.command}"]
        if diag is not None and diag.title:
            extra_parts.append(f"原诊断：{diag.title}")
        extra = " · ".join(extra_parts)
        if len(extra) > 220:
            extra = extra[:217] + "..."
        return BubbleView(
            title=title,
            summary=summary,
            command=None,
            badge=badge,
            badge_kind=badge_kind,
            hint="按 R 重试上次命令 · Esc 关闭",
            hint_kind="normal",
            extra=extra,
            loading=False,
        )

    def _running_view(self, running: dict[str, Any]) -> BubbleView:
        elapsed = max(0.0, time.perf_counter() - float(running.get("started", time.perf_counter())))
        cmd = str(running.get("command") or "")
        summary = (
            f"修复命令正在终端里执行（已等待 {elapsed:.0f} 秒）。命令结束前不会写入旧报错记录；"
            "如果执行失败或出现新报错，完成后会自动弹出下一条修复提示；现在可以按 Esc 关闭气泡，稍后再看终端。"
        )
        extra = f"正在执行：{cmd}"
        if len(extra) > 220:
            extra = extra[:217] + "..."
        return BubbleView(
            title="修复命令正在执行中",
            summary=summary,
            command=None,
            badge="执行中 · 等待完成",
            badge_kind="info",
            hint="Esc 关闭（完成后有新报错会自动提示）",
            hint_kind="normal",
            extra=extra,
            loading=False,
        )

    def _show_running_bubble(self) -> None:
        running = self.running
        if running is None or self.control is None:
            return
        self.phase = "running"
        self.diagnosis = None
        self.capture_result = None
        self.stale_record = None
        self.confirm_armed = False
        self._last_key_ts = 0.0
        self.log.info(
            "running sid=%d hwnd=%s command=%r elapsed=%.1fs",
            self.session_id, running.get("hwnd"), running.get("command"),
            max(0.0, time.perf_counter() - float(running.get("started", time.perf_counter()))),
        )
        self._anchor = get_cursor_pos()
        self.control.set_key_active(True)
        self._show_view(self._running_view(running), focus_fallback=not self.control.hook_installed)
        self._reset_auto_hide()

    def _not_found_view(self, cap: CaptureResult, diag: Diagnosis | None = None, ai_error: str = "") -> BubbleView:
        if not cap.ok:
            title = "没有读到终端报错"
            badge, badge_kind = "读取失败", "error"
            summary = cap.note or "未能读取当前窗口的终端内容。"
            summary += " 请把焦点切到报错所在的终端或 IDE 窗口；也可以先复制报错文本再按热键（剪贴板兜底）。"
            extra = ""
        elif ai_error:
            title = "本地规则未命中 · AI 分析失败"
            badge, badge_kind = "AI 失败", "warn"
            base = diag.summary if (diag and diag.summary and diag.summary != "本地规则库未命中。") else "本地规则库未识别这条报错。"
            summary = f"{base} AI 分析失败：{ai_error}"
            last = cap.error_line or (diag.error_line if diag else "")
            extra = f"最后一行：{last[:170]}" if last else ""
        else:
            title = "本地规则未命中"
            badge, badge_kind = "未命中", "warn"
            base = diag.summary if (diag and diag.summary and diag.summary != "本地规则库未命中。") else ""
            parts = [base] if base else []
            if self.cfg.ai_ready():
                parts.append("本地规则未命中，AI 兜底没有返回可用结果。")
            else:
                parts.append("这条报错不在本地规则库中，且 AI 兜底未启用。可在配置文件 ai 段填写 API Key 并设 enabled=true，或手动排查。")
            summary = " ".join(parts)
            last = cap.error_line or (diag.error_line if diag else "")
            extra = f"最后一行：{last[:170]}" if last else ""

        return BubbleView(
            title=title,
            summary=summary,
            command=None,
            badge=badge,
            badge_kind=badge_kind,
            hint="Esc 关闭",
            hint_kind="normal",
            extra=extra,
            loading=False,
        )

    def _show_notice(self, title: str, summary: str, badge: str = "", badge_kind: str = "info", command: str | None = None, extra: str = "") -> None:
        if self.control is None:
            return
        self.phase = "notice"
        self.diagnosis = None
        self._anchor = get_cursor_pos()
        self.control.set_key_active(True)
        view = BubbleView(
            title=title,
            summary=summary,
            command=command,
            badge=badge,
            badge_kind=badge_kind,
            hint="Esc 关闭",
            hint_kind="normal",
            extra=extra,
            loading=False,
        )
        self._show_view(view, focus_fallback=not self.control.hook_installed)
        self._reset_auto_hide()

    # ------------------------------------------------------------------ 按键处理
    def _handle_key(self, key: str) -> None:
        now = time.perf_counter()
        if now - self._last_key_ts < 0.08:
            return
        self._last_key_ts = now
        if self.bubble is None or not self.bubble.visible:
            return

        if key == "escape":
            self.log.info("key escape -> close (phase=%s)", self.phase)
            self._close_bubble(restore_focus=True)
        elif key == "enter":
            self._on_enter()
        elif key == "retry":
            self._on_retry()

    def _on_retry(self) -> None:
        """旧报错气泡里按 R：把上次命令还原成诊断结果，按原风险等级重新走执行流程。"""
        if self.phase != "stale" or self.stale_record is None:
            return
        record = self.stale_record
        if not record.command:
            return
        diag = diagnosis_from_record(record)
        self.log.info(
            "retry -> result sid=%d source=%s rule=%s risk=%s command=%r",
            self.session_id, diag.source, diag.rule_id or "-", diag.risk, diag.command,
        )
        self.stale_record = None
        self.diagnosis = diag
        self.confirm_armed = False
        self.phase = "result"
        assert self.control is not None
        self.control.set_key_active(True)  # 收回 R 拦截，只保留 Enter/Esc
        self._show_view(self._result_view(), focus_fallback=not self.control.hook_installed)
        self._reset_auto_hide()

    def _on_enter(self) -> None:
        if self.phase in ("loading", "ai_loading", "notice", "not_found", "idle", "executing", "running"):
            return
        if self.phase != "result" or self.diagnosis is None or not self.diagnosis.matched:
            return
        diag = self.diagnosis
        if not diag.command:
            return
        if diag.risk == RISK_BLOCKED:
            self._flash("该命令风险过高，已禁止自动执行，请点击气泡复制")
            self.log.info("enter blocked rule=%s command=%r", diag.rule_id, diag.command)
            return
        if diag.risk == RISK_CONFIRM and not self.confirm_armed:
            self.confirm_armed = True
            self.log.info("enter -> confirm armed rule=%s risk=%s", diag.rule_id or diag.source, diag.risk)
            self._show_view(self._result_view())
            self._reset_auto_hide()
            return

        self.log.info(
            "enter -> execute sid=%d source=%s rule=%s risk=%s command=%r",
            self.session_id, diag.source, diag.rule_id or "-", diag.risk, diag.command,
        )
        self._execute_current()

    def _execute_current(self) -> None:
        if self.diagnosis is None or not self.diagnosis.command:
            return
        sid = self.session_id
        cmd = self.diagnosis.command
        hwnd = self.target_hwnd
        # 记下执行前的屏幕快照与诊断，命令完成后再写入旧报错去重记录
        snapshot = self.capture_result.text if self.capture_result is not None else ""
        window_title = self.capture_result.window_title if self.capture_result is not None else ""
        self._run_seq += 1
        run_id = self._run_seq
        actual_cmd, wrapped = wrap_with_exit_probe(cmd, snapshot)
        self._pending_exec = {
            "run_id": run_id,
            "sid": sid,
            "hwnd": hwnd,
            "command": cmd,
            "actual_command": actual_cmd,
            "wrapped": wrapped,
            "snapshot": snapshot,
            "window_title": window_title,
            "diag": self.diagnosis,
        }
        self.phase = "executing"
        self._cancel_auto_hide()
        if self.control:
            self.control.set_key_active(False)  # 关键：先关钩子，否则会吞掉我们自己注入的 Enter
        if self.bubble:
            self.bubble.hide()
        threading.Thread(
            target=self._exec_worker,
            args=(sid, hwnd, cmd, snapshot, actual_cmd, dict(self._pending_exec)),
            name="fixbubble-exec",
            daemon=True,
        ).start()

    def _wait_echo(self, hwnd: int, baseline: str) -> bool:
        """注入后回读终端：1.2 秒内出现新增文本（命令回显/输出）即认为按键进了终端。"""
        base_lines = snapshot_lines(baseline)
        timeout = VERIFY_CHANGED_TIMEOUT
        if self.capture_result is not None and self.capture_result.source in ("screen-ocr", "ide-uia"):
            timeout = 4.0
        deadline = time.perf_counter() + timeout
        while time.perf_counter() < deadline:
            time.sleep(POLL_SEC)
            cap = capture_from_window(hwnd, max_lines=self.cfg.capture_lines)
            if not cap.ok:
                continue
            new_lines = snapshot_lines(cap.text)
            k = find_overlap(base_lines, new_lines)
            if "\n".join(new_lines[k:]).strip():
                return True
        return False

    def _exec_worker(
        self, sid: int, hwnd: int, cmd: str, baseline: str, actual_cmd: str, pending: dict[str, Any]
    ) -> None:
        try:
            res = execute_in_terminal(hwnd, cmd, payload=actual_cmd if actual_cmd != cmd else None)
        except Exception as exc:
            from .injector import ExecResult

            res = ExecResult(False, "none", f"注入异常：{exc}")
        echoed = False
        if res.ok:
            if baseline:
                try:
                    echoed = self._wait_echo(hwnd, baseline)
                except Exception:
                    echoed = False
            else:
                echoed = True
        self.events.put(("inject_done", sid, (res, cmd, echoed, actual_cmd, pending)))

    def _on_inject_done(self, sid: int, payload: tuple[Any, ...]) -> None:
        res, cmd, echoed, actual_cmd, pending = payload
        self.log.info(
            "inject sid=%d ok=%s method=%s message=%s command=%r wrapped=%s echoed=%s",
            sid, res.ok, res.method, res.message, cmd, bool(pending.get("wrapped")), echoed,
        )
        if not res.ok:
            self._on_exec_failed(sid, res, cmd)
            return
        if not echoed:
            self.log.info("verify sid=%d echoed=False -> handled not saved (terminal text unchanged after inject)", sid)
            self._pending_exec = None
            if sid == self.session_id:
                self.phase = "idle"
                self.diagnosis = None
                self.capture_result = None
                self._clear_flash_state()
            return
        diag = pending.get("diag")
        if diag is None or not pending.get("snapshot"):
            self._pending_exec = None
            if sid == self.session_id:
                self.phase = "idle"
                self.diagnosis = None
                self.capture_result = None
            return
        run_id = int(pending.get("run_id") or 0)
        run_sid = int(pending.get("sid") or sid)
        self._pending_exec = None
        self.running = {
            "run_id": run_id,
            "sid": run_sid,
            "hwnd": pending["hwnd"],
            "command": pending["command"],
            "started": time.perf_counter(),
            "diag": diag,
        }
        if sid == self.session_id:
            self.phase = "idle"
            self.diagnosis = None
            self.capture_result = None
            self.stale_record = None
            self._clear_flash_state()
        threading.Thread(
            target=self._command_monitor,
            args=(
                run_id,
                run_sid,
                pending["hwnd"],
                pending["snapshot"],
                pending["command"],
                diag,
                pending.get("window_title", ""),
            ),
            name=f"fixbubble-monitor-{run_id}",
            daemon=True,
        ).start()

    def _on_exec_failed(self, sid: int, res: Any, cmd: str) -> None:
        if sid != self.session_id:
            return
        self._pending_exec = None
        # 失败：气泡重新出现，提示原因（命令已复制到剪贴板由 injector 负责）
        self.phase = "notice"
        if self.control and self.bubble:
            self.control.set_key_active(True)
            view = BubbleView(
                title="未能自动输入命令" if res.method == "copied" else "执行失败",
                summary=res.message,
                command=cmd,
                badge="已复制到剪贴板" if res.method == "copied" else "失败",
                badge_kind="warn" if res.method == "copied" else "error",
                hint="Esc 关闭",
                hint_kind="warn",
                loading=False,
            )
            self._show_view(view, focus_fallback=not self.control.hook_installed)
            self._reset_auto_hide()

    def _on_monitor_done(
        self, run_id: int, sid: int, record: HandledRecord | None, info: dict[str, Any]
    ) -> None:
        if self.running is not None and self.running.get("run_id") == run_id:
            self.running = None
        self.log.info(
            "monitor sid=%d run=%d completed=%s had_error=%s exit_code=%s outcome=%s elapsed=%.1fs prompt_back=%s",
            sid, run_id, info.get("completed"), info.get("had_error"), info.get("exit_code"),
            info.get("outcome"), float(info.get("elapsed") or 0.0), info.get("prompt_back"),
        )
        if record is not None and record.line_hashes:
            self._remember_handled(record)
            self.log.info(
                "handled saved hwnd=%s lines=%d rule=%s command=%r completed=%s had_error=%s exit_code=%s outcome=%s",
                record.hwnd, len(record.line_hashes), record.rule_id or record.source, record.command,
                record.completed, record.had_error, record.exit_code, record.outcome,
            )
        # 用户正开着"命令执行中"气泡且命令刚结束：先收起它（不递增 session，便于紧随其后的 followup 自动弹出）
        if self.phase == "running":
            self.phase = "idle"
            self._cancel_auto_hide()
            if self.control:
                self.control.set_key_active(False)
            if self.bubble and self.bubble.visible:
                self.bubble.hide()

    def _command_monitor(
        self,
        run_id: int,
        sid: int,
        hwnd: int,
        baseline: str,
        command: str,
        diag: Diagnosis,
        window_title: str,
    ) -> None:
        """后台等待修复命令结束（不阻塞 UI，也不阻止用户按 Alt+E 查看进度）。

        - 回到提示符才算完成（静默长命令不会被误判为已完成，也不会提前写记录）；
        - 没有提示符但有真实输出且连续稳定 STABLE_POLLS 次也视为完成；
        - 硬上限 MONITOR_MAX_SEC，超时记 outcome=timeout；
        - 完成后解析 PowerShell 退出码探针并生成去重记录；本地规则/AI 生成下一步 followup。
        """
        base_lines = snapshot_lines(baseline)
        start = time.perf_counter()
        last_text = ""
        stable = 0
        completed = False
        prompt_back = False
        appended = ""
        cap: CaptureResult | None = None
        while time.perf_counter() - start < MONITOR_MAX_SEC:
            time.sleep(0.7 if (cap is not None and cap.source == "screen-ocr") else POLL_SEC)
            try:
                cap = capture_from_window(hwnd, max_lines=self.cfg.capture_lines)
            except Exception:
                continue
            if not cap.ok:
                continue
            new_lines = snapshot_lines(cap.text)
            k = find_overlap(base_lines, new_lines)
            appended = "\n".join(new_lines[k:])
            if not appended.strip():
                continue
            if cap.text == last_text:
                stable += 1
            else:
                last_text = cap.text
                stable = 0
            cleaned_now = strip_noise_lines(appended, command)
            raw_tail = snapshot_lines(appended)
            prompt_back = bool(raw_tail) and is_prompt_line(raw_tail[-1])
            if prompt_back or (stable >= STABLE_POLLS and cleaned_now.strip()):
                completed = True
                break
        elapsed = time.perf_counter() - start
        cleaned = strip_noise_lines(appended, command)
        ok_probe, exit_code = parse_exit_probe(appended) if completed else (None, None)
        had_error = bool(completed and cleaned.strip() and looks_like_fresh_error(cleaned))
        outcome = classify_outcome(command, cleaned, completed, had_error, exit_code)
        record: HandledRecord | None = None
        if diag is not None and snapshot_lines(baseline):
            record = make_handled(
                hwnd=hwnd,
                snapshot_text=baseline,
                command=command,
                diag=diag,
                ts=time.time(),
                window_title=window_title,
                completed=completed,
                had_error=had_error,
                exit_code=exit_code,
                outcome=outcome,
            )
        info = {
            "completed": completed,
            "had_error": had_error,
            "exit_code": exit_code,
            "outcome": outcome,
            "elapsed": elapsed,
            "prompt_back": prompt_back,
            "probe_ok": ok_probe,
            "cleaned_chars": len(cleaned),
        }
        self.events.put(("monitor_done", run_id, sid, record, info))
        if not completed or not cleaned.strip() or cap is None:
            return
        fresh = adapt_diagnosis(diagnose(cleaned, max_lines=self.cfg.capture_lines), cleaned)
        if fresh.matched and fresh.command:
            fresh.risk = finalize_risk(fresh.command, fresh.risk)
            self.events.put(("followup", sid, cap, fresh))
            return
        if outcome == "success":
            rerun = rerun_diagnosis(extract_failed_command(baseline), command)
            if rerun is not None and rerun.command:
                rerun.risk = finalize_risk(rerun.command, rerun.risk)
                self.events.put(("followup", sid, cap, rerun))
                return
        if looks_like_fresh_error(cleaned) and self.cfg.ai_ready():
            try:
                ai_diag = ai_analyze(cleaned, self.cfg.ai, max_lines=self.cfg.capture_lines)
            except Exception as exc:
                self.log.info("followup_ai_error sid=%d error=%s", sid, exc)
                ai_diag = None
            if ai_diag is not None and ai_diag.matched and ai_diag.command:
                ai_diag.risk = finalize_risk(ai_diag.command, ai_diag.risk)
                if ai_diag.risk == "safe":
                    ai_diag.risk = RISK_CONFIRM  # 自动 AI followup 同样强制二次确认
                ai_diag.source = "ai"
                self.events.put(("followup", sid, cap, ai_diag))

    def _remember_handled(self, record: HandledRecord) -> None:
        """保存去重记录并落盘（每个终端最多 10 条、最多 32 个终端）。"""
        self.handled_store.add(record)
        self.handled_store.save()

    def _on_followup(self, sid: int, cap: CaptureResult, fresh: Diagnosis) -> None:
        """执行命令后终端里出现了新的可诊断报错：自动弹出下一条修复提示。"""
        if sid != self.session_id or self.phase != "idle":
            return
        if not fresh.matched or not fresh.command:
            return
        self.log.info(
            "followup sid=%d source=%s rule=%s command=%r risk=%s confidence=%.2f",
            sid, fresh.source or "rule", fresh.rule_id or "-", fresh.command, fresh.risk, fresh.confidence,
        )
        self.capture_result = cap
        self.diagnosis = fresh
        self.last_total_ms = fresh.latency_ms
        self.confirm_armed = False
        self.stale_record = None
        self.phase = "result"
        self._anchor = get_cursor_pos()
        assert self.control is not None
        self.control.set_key_active(True)
        self._show_view(self._result_view(), focus_fallback=not self.control.hook_installed)
        self._reset_auto_hide()

    def _copy_command(self) -> None:
        diag = self.diagnosis
        if diag is None or not diag.command:
            self._flash("当前诊断没有可复制的命令")
            return
        ok = set_clipboard_text(diag.command)
        self.log.info("copy command ok=%s command=%r", ok, diag.command)
        self._flash("已复制命令到剪贴板" if ok else "复制失败：剪贴板被占用，请重试")
        self._reset_auto_hide()

    # ------------------------------------------------------------------ 关闭 / 自动隐藏 / 闪显
    def _close_bubble(self, restore_focus: bool = True) -> None:
        self.phase = "idle"
        self.confirm_armed = False
        self._cancel_auto_hide()
        self._clear_flash_state()
        if self.control:
            self.control.set_key_active(False)
        if self.bubble:
            self.bubble.hide()
        self.session_id += 1  # 让还在路上的捕获/AI 结果过期
        self.diagnosis = None
        self.capture_result = None
        self.stale_record = None
        if restore_focus and self.target_hwnd and is_window(self.target_hwnd):
            force_foreground(self.target_hwnd)

    def _reset_auto_hide(self) -> None:
        self._cancel_auto_hide()
        if self.root is None:
            return
        delay = int(max(2.0, self.cfg.auto_hide_sec) * 1000)
        self._auto_hide_job = self.root.after(delay, self._auto_hide)

    def _cancel_auto_hide(self) -> None:
        if self._auto_hide_job is not None and self.root is not None:
            try:
                self.root.after_cancel(self._auto_hide_job)
            except (tk.TclError, ValueError):
                pass
        self._auto_hide_job = None

    def _auto_hide(self) -> None:
        self._auto_hide_job = None
        if self.bubble and self.bubble.visible:
            self.log.info("auto hide bubble (phase=%s)", self.phase)
            self._close_bubble(restore_focus=True)

    def _flash(self, text: str) -> None:
        self._flash_text = text
        self._flash_until = time.perf_counter() + 1.6
        if self.root is None:
            return
        if self._flash_job is not None:
            try:
                self.root.after_cancel(self._flash_job)
            except (tk.TclError, ValueError):
                pass
        if self.phase == "result":
            self._show_view(self._result_view())
        self._flash_job = self.root.after(1700, self._clear_flash)

    def _clear_flash_state(self) -> None:
        if self._flash_job is not None and self.root is not None:
            try:
                self.root.after_cancel(self._flash_job)
            except (tk.TclError, ValueError):
                pass
        self._flash_job = None
        self._flash_text = ""
        self._flash_until = 0.0

    def _clear_flash(self) -> None:
        self._flash_job = None
        self._flash_text = ""
        self._flash_until = 0.0
        if self.phase == "result" and self.bubble and self.bubble.visible:
            self._show_view(self._result_view())
