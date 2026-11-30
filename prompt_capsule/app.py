"""纯 Win32 提示词胶囊和分层改动说明浮层。"""

import ctypes
import hashlib
import os
import queue
import threading
import time
from ctypes import wintypes

from . import autostart, backend, glass_ui
from . import win_bridge as win


ANIMATE, POLL, TOAST_TIMEOUT, CLOSE_HINT = 1, 2, 3, 4
HOVER_MS, PRESS_MS, RELEASE_MS, UNDO_MS, FOLLOW_MS = 160, 90, 180, 220, 180


class Motion:
    def __init__(self, value=0):
        self.start = self.target = value
        self.since = self.duration = 0

    def value(self, now):
        if not self.active(now):
            return self.target
        progress = glass_ui.ease_out_cubic(max(0, (now - self.since) / self.duration))
        return self.start + (self.target - self.start) * progress

    def active(self, now):
        return self.start != self.target and now < self.since + self.duration

    def go(self, target, milliseconds, now):
        if self.target != target:
            self.start, self.target = self.value(now), target
            self.since, self.duration = now, milliseconds / 1000


class CapsuleApp:
    def __init__(self, config):
        self.config = config
        self.pid = os.getpid()
        self.focus = win.FocusTracker()
        self.focus.record_foreground(self.pid)
        self.undo = win.UndoBuffer()
        self.undo_target = self.pending = self.optimizing_since = None
        self.results = queue.SimpleQueue()
        self.hover = {name: Motion() for name in ("drag", "optimize", "undo", "close")}
        self.presses = {name: Motion() for name in ("optimize", "undo", "close")}
        self.undo_motion = Motion()
        self.foreground_matches = win.is_antigravity_foreground(self.pid) if self.follow else True
        self.visibility = Motion(int(not self.follow or self.foreground_matches))
        self.dark = win.is_system_dark_mode()
        self.frame = self.frame_key = self.drag = self.pressed = self.hovered = None
        self.toast = self.toast_window = self.toast_frame = self.toast_key = None
        self.toast_hover = self.toast_pressed = None
        self.toast_motion = Motion()
        self.animating = False
        self.tracking = set()
        self.window = win.LayeredWindow("提示词胶囊", self._message)
        try:
            self._initial_position()
            self._tick(time.monotonic())
            win.set_clipboard_owner(self.window.hwnd)
            self.window.timer(POLL, 350)
            if not self.window.register_hotkey():
                self._notice("无法注册 Alt+P，仍可点击按钮优化提示词。")
        except Exception:
            self.close()
            raise

    @property
    def follow(self):
        return self.config["only_in_antigravity"] is True

    def _initial_position(self):
        position = self.config["window_pos"]
        width = round(glass_ui.CAPSULE_WIDTH * glass_ui.dpi_scale(self.window.dpi))
        if (isinstance(position, list) and len(position) == 2
                and all(type(coordinate) is int for coordinate in position)
                and win.monitor_work_area(position[0] + width // 2, position[1], nearest=False)):
            self.center, self.top = position[0] + width // 2, position[1]
        else:
            left, top, right, bottom = win.monitor_work_area(0, 0)
            self.center, self.top = (left + right) // 2, max(top, bottom - 100)

    def _animate(self):
        if not self.animating:
            self.window.timer(ANIMATE, 16)
            self.animating = True

    def _position(self, frame):
        scale = glass_ui.dpi_scale(frame.dpi)
        pad = round(glass_ui.SHADOW * scale)
        width = frame.image.width - 2 * pad
        height = round(glass_ui.CAPSULE_HEIGHT * scale)
        left, top, right, bottom = win.monitor_work_area(self.center, self.top)
        # Reserve expanded width when clamping so the center cannot shift during undo animation.
        margin = round((glass_ui.CAPSULE_WIDTH + glass_ui.UNDO_WIDTH) * scale / 2)
        center = min(max(left + margin, self.center), right - margin) if right - left >= 2 * margin else (left + right) // 2
        return center - width // 2 - pad, min(max(top, self.top), bottom - height) - pad

    @staticmethod
    def _present(window, frame, x, y, alpha):
        if not window.present(frame.image, x, y, alpha):
            raise ctypes.WinError(ctypes.get_last_error())

    def _tick(self, now):
        visibility = self.visibility.value(now)
        if visibility > 0 or self.visibility.active(now) or self.frame is None:
            active = self.optimizing_since is not None
            phase = ((now - self.optimizing_since) % 1.6) / 1.6 if active else None
            dpi = self.window.dpi
            undo = self.undo_motion.value(now)
            hover = tuple(motion.value(now) for motion in self.hover.values())
            press = tuple(motion.value(now) for motion in self.presses.values())
            key = dpi, self.dark, undo, hover, press, phase
            if key != self.frame_key:
                self.frame = glass_ui.render_capsule(
                    dpi, self.dark, undo_progress=undo, hover=dict(zip(self.hover, hover)),
                    pressed=dict(zip(self.presses, press)), optimizing_phase=phase,
                )
                self.frame_key = key
            x, y = self._position(self.frame)
            self._present(self.window, self.frame, x, y, round(255 * visibility))
            self.window.show(visibility > 0)
        else:
            self.window.show(False)
        self._tick_toast(now, visibility)
        moving = (
            self.visibility.active(now) or self.toast_motion.active(now)
            or (visibility > 0 and (self.window.dpi != self.frame.dpi
                or self.optimizing_since is not None or self.undo_motion.active(now)
                or any(m.active(now) for m in (*self.hover.values(), *self.presses.values()))))
        )
        if moving:
            self._animate()
        elif self.animating:
            self.window.timer(ANIMATE)
            self.animating = False

    def _tick_toast(self, now, visibility):
        if self.toast is None:
            return
        progress = self.toast_motion.value(now)
        if progress == 0 and self.toast_motion.target == 0:
            self._destroy_toast()
            return
        if visibility == 0:
            self.toast_window.show(False)
            return
        dpi = self.frame.dpi
        key = dpi, self.dark, self.toast_hover, self.toast.copy_label
        if key != self.toast_key:
            self.toast_frame = self.toast.render(dpi, self.dark, hover=self.toast_hover)
            self.toast_key = key
        frame = self.toast_frame
        scale = glass_ui.dpi_scale(dpi)
        pad = round(glass_ui.SHADOW * scale)
        main_x, main_y = self.window.position
        center = main_x + self.frame.image.width // 2
        left, top, right, _ = win.monitor_work_area(center, main_y + pad)
        width = round(glass_ui.TOAST_WIDTH * scale)
        x = min(max(left, center - width // 2), max(left, right - width)) - pad
        y = max(top - pad, main_y - (frame.image.height - 2 * pad) - round(10 * scale))
        y += round(6 * scale * (1 - progress))
        alpha = round(255 * progress * visibility)
        self._present(self.toast_window, frame, x, y, alpha)
        self.toast_window.show(alpha > 0)

    def _poll(self):
        self.focus.record_foreground(self.pid)
        self._update_visibility()
        dark = win.is_system_dark_mode()
        if self.dark != dark:
            self.dark = dark
            if self.visibility.target:
                self._animate()

    def _update_visibility(self):
        if self.follow:
            self.foreground_matches = win.is_antigravity_foreground(self.pid, self.foreground_matches)
        else:
            self.foreground_matches = True
        if self.visibility.target != self.foreground_matches:
            now = time.monotonic()
            self.visibility.go(int(self.foreground_matches), FOLLOW_MS, now)
            if not self.foreground_matches:
                self._set_hover(None)
                self._cancel_press()
                self.toast_hover = self.toast_pressed = None
            self._animate()

    def _local_hit(self, window, screen_x, screen_y):
        frame = self.frame if window is self.window else self.toast_frame
        if frame is not None:
            x, y = window.position
            return frame.hit_test(screen_x - x, screen_y - y)
        return None

    def _set_hover(self, region):
        if region == self.hovered:
            return
        self.hovered = region
        now = time.monotonic()
        for name, motion in self.hover.items():
            motion.go(int(name == region), HOVER_MS, now)
        self.window.timer(CLOSE_HINT, 700 if region == "close" else None)
        self._animate()

    def _cancel_press(self):
        if self.pressed in self.presses:
            self.presses[self.pressed].go(0, RELEASE_MS, time.monotonic())
            self._animate()
        self.pressed = self.drag = None
        self.window.release_mouse()

    def _mouse_move(self, window, hit):
        if window.hwnd not in self.tracking and window.track_mouse_leave():
            self.tracking.add(window.hwnd)
        if window is self.toast_window:
            hover = hit if hit in ("close", "copy") and self.visibility.target else None
            if hover != self.toast_hover:
                self.toast_hover = hover
                self._animate()
        elif self.drag is not None:
            x, y = win.cursor_position()
            offset_x, offset_y = self.drag
            self.center, self.top = x + offset_x, y + offset_y
            self._animate()
        else:
            self._set_hover(hit if hit in self.hover and self.visibility.target else None)

    def _mouse_down(self, window, hit):
        if not self.visibility.target:
            return
        if window is self.toast_window:
            if hit in ("close", "copy"):
                self.toast_pressed = hit
                window.capture_mouse()
        elif hit == "drag":
            x, y = win.cursor_position()
            frame = self.frame
            draw_x, draw_y = self.window.position
            pad = round(glass_ui.SHADOW * glass_ui.dpi_scale(frame.dpi))
            self.drag = draw_x + frame.image.width // 2 - x, draw_y + pad - y
            window.capture_mouse()
        elif hit in self.presses and (hit == "close" or self.pending is None):
            self.pressed = hit
            self.presses[hit].go(1, PRESS_MS, time.monotonic())
            window.capture_mouse()
            self._animate()

    def _mouse_up(self, window, hit):
        if window is self.toast_window:
            pressed, self.toast_pressed = self.toast_pressed, None
            window.release_mouse()
            if hit == pressed and hit == "close":
                self._dismiss_toast()
            elif hit == pressed and hit == "copy":
                self._copy_result()
        else:
            pressed, dragging = self.pressed, self.drag is not None
            self._cancel_press()
            if dragging:
                self._save_position()
            elif pressed and pressed == hit:
                {"optimize": self.optimize, "undo": self.undo_optimize, "close": self.close}[hit]()

    def _message(self, window, message, wparam, lparam):
        if message == win.WM_NCHITTEST:
            hit = self._local_hit(window, *win.signed_point(lparam))
            return win.HTCLIENT if hit is not None else win.HTTRANSPARENT
        if message == win.WM_SETCURSOR and (lparam & 0xFFFF) == win.HTCLIENT:
            hit = self._local_hit(window, *win.cursor_position())
            window.set_cursor("drag" if hit == "drag" else "button" if hit not in (None, "panel") else "arrow")
            return 1
        if message in (win.WM_MOUSEMOVE, win.WM_LBUTTONDOWN, win.WM_LBUTTONUP):
            x, y = win.signed_point(lparam)
            frame = self.frame if window is self.window else self.toast_frame
            hit = frame.hit_test(x, y) if frame is not None else None
            callbacks = {
                win.WM_MOUSEMOVE: self._mouse_move, win.WM_LBUTTONDOWN: self._mouse_down,
                win.WM_LBUTTONUP: self._mouse_up,
            }
            callbacks[message](window, hit)
            return 0
        if message == win.WM_MOUSELEAVE:
            self.tracking.discard(window.hwnd)
            self._mouse_move_out(window)
            return 0
        if message == win.WM_CAPTURECHANGED:
            if window is self.window:
                self._cancel_press()
            else:
                self.toast_pressed = None
            return 0
        if message == win.WM_CLOSE:
            self.close() if window is self.window else self._dismiss_toast()
            return 0
        if message == win.WM_DPICHANGED:
            self._animate()
            return 0
        if window is not self.window:
            return None
        if message == win.WM_TIMER:
            self._on_timer(wparam)
        elif message == win.WM_RBUTTONUP and self.visibility.target:
            self._context_menu()
        elif message == win.WM_HOTKEY and wparam == 1:
            self.optimize()
        elif message == win.WM_MODEL_RESULT:
            self._finish_optimize(self.results.get_nowait())
        else:
            return None
        return 0

    def _mouse_move_out(self, window):
        if window is self.window:
            self._set_hover(None)
        elif self.toast_hover is not None:
            self.toast_hover = None
            self._animate()

    def _on_timer(self, identifier):
        if identifier == ANIMATE:
            self._tick(time.monotonic())
        elif identifier == POLL:
            self._poll()
        elif identifier == TOAST_TIMEOUT:
            self._dismiss_toast()
        elif identifier == CLOSE_HINT:
            self.window.timer(CLOSE_HINT)
            if self.toast is None and self.hovered == "close":
                self._notice("点击 × 退出提示词胶囊。", "关闭")

    def _save_config_field(self, key, value):
        config = backend.load_config()
        config[key] = value
        backend.save_config(config)
        self.config = config

    def _save_position(self):
        dpi = self.frame.dpi
        x, y = self._position(self.frame)
        scale = glass_ui.dpi_scale(dpi)
        center = x + self.frame.image.width // 2
        left = center - round(glass_ui.CAPSULE_WIDTH * scale) // 2
        try:
            self._save_config_field("window_pos", [left, y + round(glass_ui.SHADOW * scale)])
        except (OSError, RuntimeError):
            self._notice("无法保存胶囊位置，请检查配置文件。")

    def _context_menu(self):
        self.focus.record_foreground(self.pid)
        try:
            command = self.window.menu([
                (1, "开机自动启动", autostart.is_autostart_enabled()),
                (2, "仅在 Antigravity 窗口显示", self.follow),
                (0, None, False),
                (3, "打开提示词规则文件 (prompt_rules.md)", False),
                (4, "退出", False),
            ])
            if command == 1:
                autostart.toggle_autostart()
            elif command == 2:
                self._save_config_field("only_in_antigravity", not self.follow)
                self._update_visibility()
            elif command == 3:
                self._open_rules()
            elif command == 4:
                self.close()
        except (OSError, RuntimeError) as error:
            self._notice(f"无法完成菜单操作。\n{error}")

    def _open_rules(self):
        try:
            os.startfile(str(backend.ensure_rules_file()), "open")
        except OSError:
            self._notice("无法打开 prompt_rules.md，请用记事本打开该文件。")

    def _notice(self, text, title="提示词胶囊", *, copy_text=None):
        self._destroy_toast()
        self.toast_window = win.LayeredWindow(title, self._message, owner=self.window.hwnd)
        self.toast = glass_ui.ToastBubble(text, title, copy_text)
        self.toast_motion = Motion()
        self.toast_motion.go(1, 200, time.monotonic())
        if copy_text is None:
            self.window.timer(TOAST_TIMEOUT, 14_000)
        self._animate()

    def _dismiss_toast(self):
        self.window.timer(TOAST_TIMEOUT)
        if self.toast is not None:
            self.toast_motion.go(0, 160, time.monotonic())
            self._animate()

    def _destroy_toast(self):
        if self.toast_window is not None:
            self.window.timer(TOAST_TIMEOUT)
            self.tracking.discard(self.toast_window.hwnd)
            self.toast_window.close()
            self.toast = self.toast_window = self.toast_frame = self.toast_key = None
            self.toast_hover = self.toast_pressed = None

    def _copy_result(self):
        try:
            win.set_clipboard_text(self.toast.copy_text)
        except (OSError, RuntimeError):
            self.toast.copy_label = "[复制失败，点此重试]"
        else:
            self.toast.copy_label = "[已复制]"
        self._animate()

    def optimize(self):
        self._update_visibility()
        if self.pending is not None or not self.visibility.target:
            return
        try:
            self.focus.restore_foreground(self.pid)
            target = win.get_input_target()
            original = win.capture_input_box_text(target=target)
        except (OSError, RuntimeError) as error:
            self._notice(str(error))
            return
        if not original.strip():
            self._notice("输入框还是空的哦～请先在聊天框里打一句话再点我！")
            return
        self.pending = target, original
        self.optimizing_since = time.monotonic()
        self._animate()
        threading.Thread(target=self._request_model, args=(original, self.window.hwnd), daemon=True).start()

    def _request_model(self, original, hwnd):
        try:
            result = backend.optimize_text(original)
        except Exception as error:
            reason = "请检查本地配置或网络后重试。"
            if isinstance(error, RuntimeError):
                reason = str(error)
                if reason == "authentication failed or timed out":
                    reason = "Antigravity 登录验证失败或超时，请检查登录状态和网络后重试。"
            result = f"优化失败。{reason}"
        self.results.put(result)
        win.post_message(hwnd, win.WM_MODEL_RESULT)

    def _finish_optimize(self, result):
        target, original = self.pending
        self.pending = self.optimizing_since = None
        self._animate()
        if isinstance(result, str):
            self._notice(result)
            return
        try:
            self.focus.restore_foreground(self.pid)
        except RuntimeError:
            pass
        try:
            if not target or win.get_input_target() != target:
                self._notice("当前窗口或输入焦点已切换，请复制改写结果并手动粘贴。",
                             copy_text=result.optimized_prompt)
                return
            win.replace_input_box_text(result.optimized_prompt, target=target)
        except (OSError, RuntimeError) as error:
            self._notice(f"{error}\n可以复制改写结果并手动粘贴。", copy_text=result.optimized_prompt)
            return
        self.undo.save(original)
        self.undo_target = target
        self.undo_motion.go(1, UNDO_MS, time.monotonic())
        self._notice(result.explanation, "改动说明")

    def undo_optimize(self):
        if self.pending is not None or not self.undo.can_undo or not self.visibility.target:
            return
        try:
            self.focus.restore_foreground(self.pid)
            if win.get_input_target() != self.undo_target:
                self._notice("请回到刚才改写的窗口和输入框，再点击撤销。")
                return
            win.replace_input_box_text(self.undo.original_text, target=self.undo_target)
        except (OSError, RuntimeError) as error:
            self._notice(str(error))
            return
        self.undo.pop()
        self.undo_target = None
        self.undo_motion.go(0, UNDO_MS, time.monotonic())
        self._notice("已恢复刚才的原文")

    def close(self):
        if self.window.hwnd:
            self._destroy_toast()
            self.window.unregister_hotkey()
            win.set_clipboard_owner(None)
            self.window.close()
            win.post_quit(0)


def main():
    if os.name != "nt":
        raise SystemExit("提示词胶囊需要 Windows。")
    win.enable_dpi_awareness()
    win.enable_menu_theme()
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    create_mutex = kernel32.CreateMutexW
    create_mutex.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
    create_mutex.restype = wintypes.HANDLE
    close_handle = kernel32.CloseHandle
    close_handle.argtypes = [wintypes.HANDLE]
    close_handle.restype = wintypes.BOOL
    profile = os.path.normcase(str(backend.CONFIG_DIR.resolve()))
    profile_id = hashlib.sha256(profile.encode("utf-8")).hexdigest()[:24]
    mutex = create_mutex(None, False, f"Local\\AntigravityPromptCapsule-{profile_id}")
    already_running = ctypes.get_last_error() == 183
    try:
        if not mutex or already_running:
            message = "提示词胶囊已在运行。" if already_running else "无法启动提示词胶囊。"
            win.message_box(None, message, "提示词胶囊", 0x40)
            return
        try:
            backend.ensure_rules_file()
            app = CapsuleApp(backend.load_config())
            try:
                win.message_loop()
            finally:
                app.close()
        except (OSError, RuntimeError) as error:
            win.message_box(None, str(error), "提示词胶囊", 0x10)
    finally:
        if mutex:
            close_handle(mutex)


if __name__ == "__main__":
    main()
