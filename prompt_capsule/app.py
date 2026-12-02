"""纯 Win32 提示词胶囊和分层改动说明浮层。"""

import ctypes
import hashlib
import os
import queue
import threading
import time
from ctypes import wintypes

from . import autostart, backend, bookmarks, glass_ui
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
        if not milliseconds:
            self.start = self.target = target
            self.since, self.duration = now, 0
        elif self.target != target:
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
        self.test_results = queue.SimpleQueue()
        self.settings_test = None
        self.presses = {name: Motion() for name in ("optimize", "mode", "bookmarks", "settings", "undo", "close")}
        self.hover = {name: Motion() for name in ("drag", *self.presses)}
        self.undo_motion = Motion()
        self.foreground_matches = win.is_antigravity_foreground(self.pid) if self.follow else True
        self.visibility = Motion(int(not self.follow or self.foreground_matches))
        self.dark = win.is_system_dark_mode()
        self.frame = self.frame_key = self.drag = self.pressed = self.hovered = None
        self.toast = self.toast_window = self.toast_frame = self.toast_key = None
        self.toast_hover = self.toast_pressed = None
        self.toast_template = None
        self.toast_motion = Motion()
        self.panel = self.panel_window = self.panel_frame = self.panel_key = None
        self.panel_target = self.panel_hover = self.panel_pressed = None
        self.clarify_context = None
        self.panel_focused = False
        self.panel_wheel = 0
        self.panel_surrogate = ""
        self.panel_motion = Motion()
        self.animating = False
        self.tracking = set()
        self.dock_probe = None
        self.dock_rel: tuple[int, int] | None = None
        self.tray = self.win_hook = self.tracked_hwnd = None
        self.hidden_to_tray = self.tray_hint_shown = self.tray_settings = False
        self._tray_double_click = False
        self.window = win.LayeredWindow("提示词胶囊", self._message)
        try:
            self._initial_position()
            self.dock_center, self.dock_top = Motion(self.center), Motion(self.top)
            self.dock_probe = win.InputBoxDockProbe(self.window.hwnd)
            self.tray = win.TrayIcon(self.window.hwnd)
            self.tray.add()
            self.win_hook = win.WindowEventHook(on_foreground=self._on_foreground,
                                                on_window_event=self._on_window_event)
            self._tick(time.monotonic())
            win.set_clipboard_owner(self.window.hwnd)
            self.window.timer(POLL, 350)
            if not self.window.register_hotkey():
                self._notice("无法注册 Alt+P，仍可使用托盘图标切换显隐。")
            self._request_dock_sync()
        except Exception:
            self.close()
            raise

    @property
    def follow(self):
        return self.config["only_in_antigravity"] is True

    @property
    def dock_to_input(self):
        return self.config.get("dock_to_input", True) is True

    @property
    def style_mode(self):
        return "detailed" if self.config["style_mode"] == "detailed" else "concise"

    @property
    def prompt_scene(self):
        return self.config.get("prompt_scene", "general")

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
        work_area = win.monitor_work_area(self.center, self.top)
        center, top = self._clip_capsule_position(
            self.center, self.top, scale, work_area, docked=self.dock_to_input,
        )
        base_width = round(glass_ui.CAPSULE_WIDTH * scale)
        x = center + (base_width + 1) // 2 - width if self.dock_to_input else center - width // 2
        left, _, right, _ = work_area
        return min(max(left, x), max(left, right - width)) - pad, top - pad

    @staticmethod
    def _clip_capsule_position(center, top, scale, work_area, *, docked=False):
        height = round(glass_ui.CAPSULE_HEIGHT * scale)
        left, work_top, right, bottom = work_area
        margin = round((glass_ui.CAPSULE_WIDTH + glass_ui.UNDO_WIDTH) * scale / 2)
        if docked:
            right_margin = (round(glass_ui.CAPSULE_WIDTH * scale) + 1) // 2
            left_margin = round((glass_ui.CAPSULE_WIDTH + glass_ui.UNDO_WIDTH) * scale) - right_margin
        else:
            left_margin = right_margin = margin
        if left + left_margin <= right - right_margin:
            center = min(max(left + left_margin, center), right - right_margin)
        else:
            center = (left + right) // 2
        return center, min(max(work_top, top), max(work_top, bottom - height))

    @staticmethod
    def _present(window, frame, x, y, alpha):
        if not window.present(frame.image, x, y, alpha):
            raise ctypes.WinError(ctypes.get_last_error())

    def _tick(self, now):
        docking = False
        if self.drag is None and self.dock_to_input:
            self.center = round(self.dock_center.value(now))
            self.top = round(self.dock_top.value(now))
            docking = self.dock_center.active(now) or self.dock_top.active(now)
        visibility = self.visibility.value(now)
        if visibility > 0 or self.visibility.active(now) or self.frame is None:
            active = self.optimizing_since is not None
            phase = ((now - self.optimizing_since) % 1.6) / 1.6 if active else None
            dpi = self.window.dpi
            undo = self.undo_motion.value(now)
            hover = tuple(motion.value(now) for motion in self.hover.values())
            press = tuple(motion.value(now) for motion in self.presses.values())
            bookmarks_open = isinstance(self.panel, glass_ui.BookmarkPanel)
            settings_open = isinstance(self.panel, glass_ui.SettingsPanel)
            key = dpi, self.dark, undo, hover, press, phase, self.style_mode, bookmarks_open, settings_open
            if key != self.frame_key:
                self.frame = glass_ui.render_capsule(
                    dpi, self.dark, undo_progress=undo, hover=dict(zip(self.hover, hover)),
                    pressed=dict(zip(self.presses, press)), optimizing_phase=phase,
                    style_mode=self.style_mode, bookmarks_open=bookmarks_open, settings_open=settings_open,
                )
                self.frame_key = key
            x, y = self._position(self.frame)
            self._present(self.window, self.frame, x, y, round(255 * visibility))
            self.window.show(visibility > 0)
        else:
            self.window.show(False)
        self._tick_toast(now, visibility)
        self._tick_panel(now, visibility)
        moving = (
            docking or self.visibility.active(now) or self.toast_motion.active(now)
            or self.panel_motion.active(now)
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
        key = dpi, self.dark, self.toast_hover, self.toast.copy_label, self.toast.bookmarked
        if key != self.toast_key:
            self.toast_frame = self.toast.render(dpi, self.dark, hover=self.toast_hover)
            self.toast_key = key
        self._present_popup(self.toast_window, self.toast_frame, progress, visibility)

    def _present_popup(self, window, frame, progress, visibility):
        scale = glass_ui.dpi_scale(frame.dpi)
        pad = round(glass_ui.SHADOW * scale)
        main_x, main_y = self.window.position
        center = main_x + self.frame.image.width // 2
        capsule_top = main_y + pad
        capsule_bottom = main_y + self.frame.image.height - pad
        left, top, right, bottom = win.monitor_work_area(center, capsule_top)
        width, height = frame.image.width - 2 * pad, frame.image.height - 2 * pad
        gap = round(10 * scale)
        x = min(max(left, center - width // 2), max(left, right - width)) - pad
        shift = round(6 * scale * (1 - progress))
        if capsule_top - top >= height + gap:
            y = capsule_top - height - gap + shift
        else:
            y = min(bottom - height, capsule_bottom + gap) - shift
        y = min(max(top, y), max(top, bottom - height)) - pad
        alpha = round(255 * progress * visibility)
        self._present(window, frame, x, y, alpha)
        window.show(alpha > 0)

    def _tick_panel(self, now, visibility):
        if self.panel is None:
            return
        dpi = self.frame.dpi
        key = dpi, self.dark, self.panel_hover, self.panel_focused
        if key != self.panel_key:
            self.panel_frame = self.panel.render(dpi, self.dark, hover=self.panel_hover,
                                                 focused=self.panel_focused)
            self.panel_key = key
        progress = max(1 / 255, self.panel_motion.value(now))
        self._present_popup(self.panel_window, self.panel_frame, progress, 1 if self.tray_settings else visibility)
        self.panel_window.set_ime_anchor(*(self.panel_frame.ime_anchor or ()))

    def _poll(self):
        self._poll_foreground_and_dock()
        dark = win.is_system_dark_mode()
        if self.dark != dark:
            self.dark = dark
            if self.visibility.target:
                self._animate()

    def _poll_foreground_and_dock(self, *, immediate=False):
        self.focus.record_foreground(self.pid)
        self._update_visibility(immediate=immediate)
        self._request_dock_sync()

    def _on_foreground(self):
        self._poll_foreground_and_dock(immediate=True)

    def _on_window_event(self, event, hwnd):
        if event == win.EVENT_OBJECT_LOCATIONCHANGE:
            if (self.dock_to_input and self.dock_rel is not None and self.drag is None
                    and (rect := win.window_rect(hwnd)) is not None):
                self._move_capsule(rect[2] + self.dock_rel[0], rect[3] + self.dock_rel[1], animate_ms=0)
        elif event in (win.EVENT_SYSTEM_MOVESIZEEND, win.EVENT_SYSTEM_MINIMIZEEND):
            if event == win.EVENT_SYSTEM_MINIMIZEEND:
                self._update_visibility(immediate=True)
            self._request_dock_sync(allow_settings=True, fallback_hwnd=hwnd)
        elif event == win.EVENT_SYSTEM_MINIMIZESTART and self.follow:
            self._update_visibility(immediate=True, foreground_matches=False)

    def _move_capsule(self, center, top, *, animate_ms=110):
        now = time.monotonic()
        self.dock_center.go(center, animate_ms, now)
        self.dock_top.go(top, animate_ms, now)
        if animate_ms:
            self._animate()
        else:
            self._tick(now)

    def _track_window(self, hwnd):
        if self.tracked_hwnd != hwnd:
            self.tracked_hwnd = hwnd
            self.dock_rel = None
            self.dock_probe.clear()
            self.win_hook.set_tracked_hwnd(hwnd)

    def _request_dock_sync(self, *, allow_settings=False, fallback_hwnd=None):
        hwnd = win.active_antigravity_hwnd(self.pid, self.focus.last_hwnd) or fallback_hwnd
        if hwnd:
            self._track_window(hwnd)
        if not self.dock_to_input or self.drag is not None or self.pending is not None:
            return
        if self.panel is not None and not (allow_settings and isinstance(self.panel, glass_ui.SettingsPanel)):
            return
        if hwnd and (wrect := win.window_rect(hwnd)) is not None:
            self.dock_probe.request(hwnd, wrect)

    def _finish_dock_probe(self):
        result = self.dock_probe.pop_result()
        if result is None or not self.dock_to_input or self.drag is not None or self.pending is not None:
            return
        if isinstance(self.panel, (glass_ui.ClarifyPanel, glass_ui.BookmarkPanel)):
            return
        hwnd, wrect, input_rect = result
        active_hwnd = win.active_antigravity_hwnd(self.pid, self.focus.last_hwnd)
        if hwnd != (active_hwnd or self.tracked_hwnd):
            return
        self._track_window(hwnd)
        current_rect = win.window_rect(hwnd)
        if current_rect is None:
            return
        dpi = win.window_dpi(hwnd)
        _, _, right, bottom = current_rect
        if input_rect is not None and current_rect == wrect:
            work_area = win.monitor_work_area((input_rect[0] + input_rect[2]) // 2, input_rect[1])
            if work_area is None:
                return
            center, top = win.compute_dock_position(input_rect, dpi, work_area)
            self.dock_rel = center - right, top - bottom
        elif self.dock_rel is not None:
            center, top = right + self.dock_rel[0], bottom + self.dock_rel[1]
            work_area = win.monitor_work_area(center, top)
            if work_area is None:
                return
            center, top = self._clip_capsule_position(center, top, glass_ui.dpi_scale(dpi), work_area, docked=True)
        else:
            return
        if max(abs(center - self.dock_center.target), abs(top - self.dock_top.target)) >= 2:
            self._move_capsule(center, top)

    def _update_visibility(self, *, immediate=False, foreground_matches=None):
        if self.follow:
            if foreground_matches is None:
                foreground_matches = win.is_antigravity_foreground(self.pid, self.foreground_matches)
            self.foreground_matches = foreground_matches
        else:
            self.foreground_matches = True
        visible = not self.hidden_to_tray and self.foreground_matches
        now = time.monotonic()
        changed = self.visibility.target != visible
        if changed or (immediate and self.visibility.active(now)):
            self.visibility.go(int(visible), 0 if immediate else FOLLOW_MS, now)
            if changed and not visible:
                self._set_hover(None)
                self._cancel_press()
                self.toast_hover = self.toast_pressed = None
                if not self.tray_settings:
                    self._close_panel()
            if immediate:
                self._tick(now)
            else:
                self._animate()

    def _window_frame(self, window):
        if window is self.window:
            return self.frame
        if window is self.panel_window:
            return self.panel_frame
        return self.toast_frame

    def _local_hit(self, window, screen_x, screen_y):
        frame = self._window_frame(window)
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
            hover = hit if hit in ("close", "copy", "bookmark") and self.visibility.target else None
            if hover != self.toast_hover:
                self.toast_hover = hover
                self._animate()
        elif window is self.panel_window:
            if hit != self.panel_hover:
                self.panel_hover = hit
                self._animate()
        elif self.drag is not None:
            x, y = win.cursor_position()
            offset_x, offset_y = self.drag
            self.center, self.top = x + offset_x, y + offset_y
            self._animate()
        else:
            self._set_hover(hit if hit in self.hover and self.visibility.target else None)

    def _mouse_down(self, window, hit):
        if not self.visibility.target and not (self.tray_settings and window is self.panel_window):
            return
        if window is self.toast_window:
            if hit in ("close", "copy", "bookmark"):
                self.toast_pressed = hit
                window.capture_mouse()
        elif window is self.panel_window:
            if hit not in (None, "panel"):
                self.panel_pressed = hit
                window.capture_mouse()
        elif hit == "drag":
            if self.dock_to_input:
                self._notice("当前为「吸附输入框」模式，如需手动拖动请在「设置」中切换为「自由移动」。", timeout=2800)
                return
            x, y = win.cursor_position()
            frame = self.frame
            draw_x, draw_y = self.window.position
            pad = round(glass_ui.SHADOW * glass_ui.dpi_scale(frame.dpi))
            self.drag = draw_x + frame.image.width // 2 - x, draw_y + pad - y
            window.capture_mouse()
        elif hit in self.presses and (hit in ("close", "mode") or self.pending is None):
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
            elif hit == pressed and hit == "bookmark":
                self._bookmark_result()
        elif window is self.panel_window:
            pressed, self.panel_pressed = self.panel_pressed, None
            window.release_mouse()
            if pressed is not None and pressed == hit:
                self._panel_click(hit)
        else:
            pressed, dragging = self.pressed, self.drag is not None
            self._cancel_press()
            if dragging:
                self._save_position()
            elif pressed and pressed == hit:
                {"optimize": self.optimize, "mode": self._toggle_mode, "bookmarks": self._toggle_panel,
                 "settings": self._toggle_settings, "undo": self.undo_optimize, "close": self._hide_to_tray}[hit]()

    def _message(self, window, message, wparam, lparam):
        if message == win.WM_NCHITTEST:
            hit = self._local_hit(window, *win.signed_point(lparam))
            return win.HTCLIENT if hit is not None else win.HTTRANSPARENT
        if message == win.WM_SETCURSOR and (lparam & 0xFFFF) == win.HTCLIENT:
            hit = self._local_hit(window, *win.cursor_position())
            cursor = {"drag": "drag", "search": "text", "panel": "arrow", None: "arrow"}
            window.set_cursor("text" if hit and hit.startswith("field:") else cursor.get(hit, "button"))
            return 1
        if message in (win.WM_MOUSEMOVE, win.WM_LBUTTONDOWN, win.WM_LBUTTONUP):
            x, y = win.signed_point(lparam)
            frame = self._window_frame(window)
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
            elif window is self.panel_window:
                self.panel_pressed = None
            else:
                self.toast_pressed = None
            return 0
        if message == win.WM_CLOSE:
            if window is self.window:
                self.close()
            elif window is self.panel_window:
                self._close_panel(restore=True)
            else:
                self._dismiss_toast()
            return 0
        if message == win.WM_DPICHANGED:
            self._animate()
            return 0
        if window is self.panel_window:
            return self._panel_message(message, wparam)
        if window is not self.window:
            return None
        if message == win.WM_TIMER:
            self._on_timer(wparam)
        elif message == win.WM_HOTKEY and wparam == 1:
            if self.hidden_to_tray:
                self._toggle_tray_restore()
            else:
                self.optimize()
        elif message == win.WM_TRAY_ICON:
            self._tray_message(lparam)
        elif message == win.WM_MODEL_RESULT:
            self._finish_optimize(self.results.get_nowait())
        elif message == win.WM_TEST_RESULT:
            self._finish_settings_test(*self.test_results.get_nowait())
        elif message == win.WM_DOCK_RESULT:
            self._finish_dock_probe()
        else:
            return None
        return 0

    def _hide_to_tray(self):
        self.hidden_to_tray = True
        self._close_panel(restore=True)
        self._destroy_toast()
        self._update_visibility(immediate=True)
        if not self.tray_hint_shown:
            self.tray.notify("提示词胶囊已收起到托盘", "左键点击托盘图标可恢复，右键可彻底退出。")
            self.tray_hint_shown = True

    def _toggle_tray_restore(self):
        if self.hidden_to_tray:
            self.hidden_to_tray = False
            self._poll_foreground_and_dock(immediate=True)
        elif self.visibility.target:
            self._hide_to_tray()

    def _tray_message(self, event):
        if event == win.WM_LBUTTONDBLCLK:
            self._tray_double_click = True
        elif event == win.WM_LBUTTONUP:
            if not self._tray_double_click:
                self._toggle_tray_restore()
            self._tray_double_click = False
        elif event == win.WM_RBUTTONUP:
            self.focus.record_foreground(self.pid)
            command = win.popup_menu(self.window.hwnd, (
                (1, "显示/隐藏胶囊"), (2, "打开设置"), (3, "彻底退出"),
            ))
            if command == 1:
                self._toggle_tray_restore()
            elif command == 2:
                self._open_settings(from_tray=True)
            elif command == 3:
                self.close()

    def _mouse_move_out(self, window):
        if window is self.window:
            self._set_hover(None)
        elif window is self.panel_window:
            self.panel_hover = None
            self._animate()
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
            if self.toast is None and self.panel is None and self.hovered == "close":
                self._notice("点击 × 收起到系统托盘。", "收起")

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

    def _notice(self, text, title="提示词胶囊", *, copy_text=None, template=None, timeout=14_000):
        self._close_panel(restore=True)
        self._destroy_toast()
        self.toast_window = win.LayeredWindow(title, self._message, owner=self.window.hwnd)
        self.toast_template = template
        self.toast = glass_ui.ToastBubble(text, title, copy_text, can_bookmark=template is not None)
        if template is not None:
            try:
                self.toast.bookmarked = any(item.content.strip() == template[0].strip()
                                            for item in bookmarks.load_bookmarks())
            except RuntimeError:
                pass
        self.toast_motion = Motion()
        self.toast_motion.go(1, 200, time.monotonic())
        if copy_text is None:
            self.window.timer(TOAST_TIMEOUT, timeout)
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
            self.toast_template = None

    def _copy_result(self):
        try:
            win.set_clipboard_text(self.toast.copy_text)
        except (OSError, RuntimeError):
            self.toast.copy_label = "[复制失败，点此重试]"
        else:
            self.toast.copy_label = "[已复制]"
        self._animate()

    def _toggle_mode(self):
        mode = "concise" if self.style_mode == "detailed" else "detailed"
        self._close_panel(restore=True)
        try:
            self._save_config_field("style_mode", mode)
        except (OSError, RuntimeError):
            self._notice("无法保存提示词档位，请检查配置文件。")
            return
        text = "已切换为简洁档，保留核心诉求。" if mode == "concise" else "已切换为详细档，补充要求与输出结构。"
        self._notice(text, "提示词档位", timeout=2400)

    def _bookmark_result(self):
        if self.toast.bookmarked:
            return
        content, mode = self.toast_template
        try:
            bookmarks.add_bookmark(content, style_mode=mode)
        except (OSError, RuntimeError, ValueError) as error:
            self._notice(f"收藏失败，点击收藏模板可重试。\n{error}",
                         copy_text=self.toast.copy_text, template=self.toast_template)
            return
        self.toast.bookmarked = True
        self._animate()

    def _toggle_panel(self):
        if isinstance(self.panel, glass_ui.BookmarkPanel):
            self._close_panel(restore=True)
            return
        if self.pending is not None or not self.visibility.target:
            return
        try:
            panel = glass_ui.BookmarkPanel(bookmarks.load_bookmarks())
            self._open_panel(panel, "提示词书签", self._capture_panel_target())
        except (OSError, RuntimeError) as error:
            self._notice(str(error))

    def _capture_panel_target(self):
        self._close_panel(restore=True)
        self.focus.record_foreground(self.pid)
        try:
            self.focus.restore_foreground(self.pid)
        except RuntimeError:
            return None
        return win.get_input_target()

    def _open_panel(self, panel, title, target):
        self._close_panel(restore=True)
        self._destroy_toast()
        self.dock_probe.clear()
        window = win.LayeredWindow(title, self._message, owner=self.window.hwnd, activatable=True)
        self.panel_window, self.panel, self.panel_target = window, panel, target
        self.panel_motion = Motion()
        now = time.monotonic()
        self.panel_motion.go(1, 200, now)
        self._tick_panel(now, 1)
        window.focus()
        self._animate()

    def _close_panel(self, *, restore=False):
        if self.panel_window is None:
            return
        window, target, focused = self.panel_window, self.panel_target, self.panel_focused
        self.tracking.discard(window.hwnd)
        self.panel = self.panel_window = self.panel_frame = self.panel_key = None
        self.panel_target = self.panel_hover = self.panel_pressed = None
        self.clarify_context = self.settings_test = None
        self.panel_focused = False
        self.tray_settings = False
        self.panel_wheel = 0
        self.panel_surrogate = ""
        self.panel_motion = Motion()
        window.close()
        self._animate()
        if restore and focused and target is not None:
            try:
                win.restore_input_target(target)
            except (OSError, RuntimeError) as error:
                self._notice(str(error))

    def _refresh_panel(self):
        self.panel_key = None
        self._animate()

    def _panel_query(self, text):
        self.panel.set_query(text)
        self.panel.status = ""
        self.panel_wheel = 0
        self.panel_hover = None
        self._refresh_panel()

    def _panel_message(self, message, wparam):
        if message in (win.WM_SETFOCUS, win.WM_KILLFOCUS):
            self.panel_focused = message == win.WM_SETFOCUS
            self.panel_surrogate = ""
            self._refresh_panel()
        elif message == win.WM_KEYDOWN:
            if self._panel_keydown(wparam):
                return 0
        elif (message == win.WM_MOUSEWHEEL and isinstance(self.panel, glass_ui.BookmarkPanel)
              and self.panel.tab == "bookmarks"):
            delta = ctypes.c_short((wparam >> 16) & 0xFFFF).value
            self.panel_wheel += delta
            rows = abs(self.panel_wheel) // 120
            if rows:
                rows = rows if self.panel_wheel > 0 else -rows
                self.panel_wheel -= rows * 120
                self.panel.scroll(-rows)
                self.panel_hover = None
                self._refresh_panel()
            return 0
        elif message == win.WM_CHAR:
            self._panel_char(wparam)
            return 0
        return None

    def _panel_keydown(self, key):
        if key == win.VK_ESCAPE:
            self._close_panel(restore=True)
        elif key == ord("V") and win.key_down(win.VK_CONTROL):
            try:
                text = win.get_clipboard_text()
            except (OSError, RuntimeError):
                return True
            if text:
                self._edit_panel_text(" ".join("".join(c for c in line if c.isprintable())
                                               for line in text.replace("\t", " ").splitlines()))
        elif key == win.VK_TAB and not isinstance(self.panel, glass_ui.BookmarkPanel):
            fields = self.panel.fields
            if fields:
                current = fields.index(self.panel.active_field)
                step = -1 if win.key_down(win.VK_SHIFT) else 1
                self._focus_field(fields[(current + step) % len(fields)])
        elif key == win.VK_RETURN and isinstance(self.panel, glass_ui.ClarifyPanel):
            self._submit_clarification()
        elif (key == win.VK_RETURN and isinstance(self.panel, glass_ui.SettingsPanel)
              and self.panel.page == "models"):
            self._save_settings()
        else:
            return False
        return True

    def _panel_char(self, code):
        if 0xD800 <= code <= 0xDBFF:
            self.panel_surrogate = chr(code)
            return
        previous, self.panel_surrogate = self.panel_surrogate, ""
        if code == 8:
            self._edit_panel_text(backspace=True)
        elif 0xDC00 <= code <= 0xDFFF:
            if previous:
                text = (previous + chr(code)).encode("utf-16-le", "surrogatepass").decode("utf-16-le")
                self._edit_panel_text(text)
        elif 32 <= code <= 0x10FFFF and chr(code).isprintable():
            self._edit_panel_text(chr(code))

    def _edit_panel_text(self, text="", *, backspace=False):
        if isinstance(self.panel, glass_ui.BookmarkPanel):
            if self.panel.tab != "bookmarks":
                return
            value = self.panel.query
            self._panel_query(value[:-1] if backspace else value + text)
        elif self.panel.active_field is not None:
            field = self.panel.active_field
            value = self.panel.values[field]
            self.panel.values[field] = value[:-1] if backspace else value + text
            self._panel_edited()

    def _panel_edited(self):
        if isinstance(self.panel, glass_ui.SettingsPanel):
            self.panel.status = ""
            self.panel.status_failed = False
            if self.settings_test is not None:
                self.settings_test = self.settings_test[0], False
        self._refresh_panel()

    def _focus_field(self, field):
        self.panel.active_field = field
        self.panel_surrogate = ""
        self._refresh_panel()
        # Publish the new IME coordinates before the next keyboard message.
        now = time.monotonic()
        self._tick_panel(now, self.visibility.value(now))
        self.panel_window.focus()

    def _panel_click(self, hit):
        if hit == "close":
            self._close_panel(restore=True)
        elif hit.startswith("field:"):
            field = hit.partition(":")[2]
            if field in self.panel.fields:
                self._focus_field(field)
        elif isinstance(self.panel, glass_ui.ClarifyPanel):
            if hit in ("submit", "skip"):
                self._submit_clarification(skip=hit == "skip")
        elif isinstance(self.panel, glass_ui.SettingsPanel):
            self._settings_click(hit)
        elif hit.startswith("tab:"):
            self._select_bookmark_tab(hit[4:])
        elif self.panel.tab == "history" and hit != "save":
            self._history_click(hit)
        elif hit == "search":
            self.panel_window.focus()
        elif hit == "clear_search":
            self.panel_window.focus()
            self._panel_query("")
        elif hit == "save":
            self._save_draft()
        elif hit.startswith("del:"):
            try:
                bookmarks.delete_bookmark(hit[4:])
                self.panel.set_items(bookmarks.load_bookmarks())
                self.panel.status = ""
            except (OSError, RuntimeError) as error:
                self.panel.status = str(error)
            self.panel_hover = None
            self._refresh_panel()
        elif hit.startswith("item:"):
            item = next((item for item in self.panel.matches if item.id == hit[5:]), None)
            if item is not None:
                self._apply_bookmark(item)

    def _select_bookmark_tab(self, tab):
        panel = self.panel
        if panel.tab == tab:
            return
        panel.tab = tab
        panel.status = ""
        if tab == "history":
            try:
                panel.history = bookmarks.load_history()
            except RuntimeError as error:
                panel.history = []
                panel.status = str(error)
        self.panel_hover = None
        self.panel_wheel = 0
        self.panel_surrogate = ""
        self._refresh_panel()
        now = time.monotonic()
        self._tick_panel(now, self.visibility.value(now))

    def _history_click(self, hit):
        kind, _, item_id = hit.partition(":")
        panel = self.panel
        item = next((item for item in panel.history if item.id == item_id), None)
        if item is None:
            return
        if kind == "hist":
            self._fill_template(item.optimized, "改写结果")
            return
        try:
            if kind == "hcopy":
                win.set_clipboard_text(item.optimized)
                panel.status = "已复制改写结果。"
            elif kind == "hsave":
                bookmarks.add_bookmark(item.optimized, style_mode=item.style_mode)
                panel.set_items(bookmarks.load_bookmarks())
                panel.status = "已转存到收藏模板。"
            elif kind == "hdel":
                bookmarks.delete_history(item.id)
                panel.history = bookmarks.load_history()
                panel.status = "已删除改写记录。"
        except (OSError, RuntimeError, ValueError) as error:
            panel.status = str(error)
        self.panel_hover = None
        self._refresh_panel()

    def _toggle_settings(self):
        if isinstance(self.panel, glass_ui.SettingsPanel):
            self._close_panel(restore=True)
            return
        self._open_settings()

    def _open_settings(self, *, from_tray=False):
        if self.pending is not None or not (self.visibility.target or from_tray):
            return
        if isinstance(self.panel, glass_ui.SettingsPanel):
            self.panel_window.focus()
            return
        panel = glass_ui.SettingsPanel(
            backend.load_config(),
            saved_key=backend.has_api_key(),
            autostart_enabled=autostart.is_autostart_enabled(),
        )
        if from_tray and self.hidden_to_tray:
            self.hidden_to_tray = False
            self._poll_foreground_and_dock(immediate=True)
        self._open_panel(panel, "设置", self._capture_panel_target())
        self.tray_settings = from_tray

    def _settings_click(self, hit):
        panel = self.panel
        kind, _, value = hit.partition(":")
        if kind == "nav":
            panel.page = value
            panel.status = ""
            panel.status_failed = False
            self.panel_hover = None
            self._focus_field(next(iter(panel.fields), None))
        elif kind == "scene":
            try:
                self._save_config_field("prompt_scene", value)
            except (OSError, RuntimeError):
                panel.status = "无法保存提示词场景，请检查配置文件。"
                panel.status_failed = True
            else:
                panel.prompt_scene = value
                panel.status = f"已切换到{dict(backend.PROMPT_SCENES)[value]}场景。"
                panel.status_failed = False
            self._refresh_panel()
        elif kind == "provider" and value != panel.provider:
            panel.provider = value
            self._panel_edited()
            self._focus_field(next(iter(panel.fields), None))
        elif kind == "builtin":
            panel.builtin_model = value
            self._panel_edited()
        elif kind == "preset":
            _, _, base, model = next(preset for preset in backend.API_PRESETS if preset[0] == value)
            panel.values.update(api_base_url=base, model=model)
            self._panel_edited()
        elif hit == "clear_key":
            panel.values["api_key"] = ""
            panel.clear_key = panel.saved_key
            self._panel_edited()
            panel.status = "保存设置后清除已存密钥。" if panel.clear_key else "已清空密钥输入。"
        elif hit == "autostart":
            try:
                enabled = autostart.toggle_autostart()
                panel.autostart_enabled = enabled
                panel.status_failed = False
                panel.status = "已开启开机自动启动。" if enabled else "已关闭开机自动启动。"
            except OSError:
                panel.status_failed = True
                panel.status = "无法更改开机自动启动，请检查启动文件夹权限。"
            self._refresh_panel()
        elif hit == "only_in_antigravity":
            follow = not self.follow
            try:
                self._save_config_field("only_in_antigravity", follow)
                panel.only_in_antigravity = follow
                panel.status_failed = False
                panel.status = "已开启仅在 Antigravity 窗口显示。" if follow else "已切换为全局悬浮显示。"
                self._update_visibility()
            except (OSError, RuntimeError):
                panel.status_failed = True
                panel.status = "无法保存窗口显示设置，请检查配置文件。"
            self._refresh_panel()
        elif kind == "dock" and value in ("input", "free"):
            dock = value == "input"
            if dock == self.dock_to_input:
                return
            try:
                self._save_config_field("dock_to_input", dock)
            except (OSError, RuntimeError):
                panel.status_failed = True
                panel.status = "无法保存位置模式，请检查配置文件。"
            else:
                panel.dock_to_input = dock
                panel.status_failed = False
                self.dock_probe.clear()
                self.dock_rel = None
                if dock:
                    self.dock_center, self.dock_top = Motion(self.center), Motion(self.top)
                    self._request_dock_sync(allow_settings=True)
                    panel.status = "已开启自动吸附到输入框上方。"
                else:
                    self._save_position()
                    panel.status = "已切换为自由移动，可拖动胶囊左侧手柄调整位置。"
            self._refresh_panel()
        elif hit == "open_rules":
            try:
                os.startfile(str(backend.ensure_rules_file()), "open")
                panel.status_failed = False
                panel.status = "已打开提示词规则文件 (prompt_rules.md)。"
            except OSError:
                panel.status_failed = True
                panel.status = "无法打开 prompt_rules.md，请用记事本打开该文件。"
            self._refresh_panel()
        elif hit == "test":
            self._test_settings()
        elif hit == "save_settings":
            self._save_settings()

    def _test_settings(self):
        panel = self.panel
        if panel.testing:
            return
        key = panel.values["api_key"].strip() if panel.fields else ""
        if panel.fields and panel.clear_key and not key:
            panel.status = "请先保存密钥清除操作，或输入新密钥再测试。"
            panel.status_failed = True
            self._refresh_panel()
            return
        token = object()
        self.settings_test = token, True
        panel.testing = True
        panel.status = ""
        panel.status_failed = False
        self._refresh_panel()
        threading.Thread(target=self._request_settings_test,
                         args=(self.window.hwnd, token, panel.settings(), key), daemon=True).start()

    def _request_settings_test(self, hwnd, token, config, key):
        try:
            ok, message, _ = backend.test_connection(config, key or None)
        except Exception:
            ok, message = False, "无法连接，请检查配置和网络。"
        self.test_results.put((token, ok, message))
        win.post_message(hwnd, win.WM_TEST_RESULT)

    def _finish_settings_test(self, token, ok, message):
        if self.settings_test is None or token != self.settings_test[0]:
            return
        _, current = self.settings_test
        self.settings_test = None
        self.panel.testing = False
        if current:
            self.panel.status = message
            self.panel.status_failed = not ok
        self._refresh_panel()

    def _save_settings(self):
        panel = self.panel
        if self.settings_test is not None:
            self.settings_test = self.settings_test[0], False
        try:
            previous = backend.load_config()
            config = {**previous, **panel.settings()}
            backend.save_config(config)
            try:
                key = panel.values["api_key"].strip()
                if key:
                    backend.save_api_key(key)
                elif panel.clear_key:
                    backend.delete_api_key()
            except (OSError, RuntimeError):
                backend.save_config(previous)
                raise
        except (OSError, RuntimeError):
            panel.status = "无法保存设置，请检查配置与密钥存储权限后重试。"
            panel.status_failed = True
        else:
            self.config = config
            panel.saved_key = backend.has_api_key()
            panel.clear_key = False
            panel.values["api_key"] = ""
            panel.status = "已保存设置。"
            panel.status_failed = False
        self._refresh_panel()

    def _save_draft(self):
        try:
            if self.panel_target is None:
                raise RuntimeError("请先点击要收藏的聊天输入框。")
            win.restore_input_target(self.panel_target)
            draft = win.capture_input_box_text(target=self.panel_target)
            bookmarks.add_bookmark(draft, style_mode=self.style_mode)
            self.panel.set_items(bookmarks.load_bookmarks())
            self.panel.status = "已收藏当前草稿"
        except (OSError, RuntimeError, ValueError) as error:
            self.panel.status = str(error)
        finally:
            self.panel_window.focus()
            self._refresh_panel()

    def _apply_bookmark(self, item):
        self._fill_template(item.content, "模板")

    def _fill_template(self, content, label):
        target = self.panel_target
        self._close_panel()
        try:
            if target is None:
                raise RuntimeError("请先点击要填入提示词的聊天输入框。")
            win.restore_input_target(target)
            original = win.capture_input_box_text(target=target)
            win.replace_input_box_text(content, target=target)
        except (OSError, RuntimeError) as error:
            self._notice(f"{error}\n可以复制{label}并手动粘贴。", copy_text=content)
            return
        self._save_undo(original, target)

    def _save_undo(self, original, target):
        self.undo.save(original)
        self.undo_target = target
        self.undo_motion.go(1, UNDO_MS, time.monotonic())
        self._animate()

    def optimize(self):
        self._update_visibility()
        if self.pending is not None or self.panel is not None or not self.visibility.target:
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
        self.pending = target, original, self.style_mode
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
        target, original, style = self.pending
        self.pending = self.optimizing_since = None
        self._animate()
        if isinstance(result, str):
            self._notice(result)
            return
        if result.action_type == "rewrite" and result.optimized_prompt.strip() == original.strip():
            self._notice(result.explanation, "无需优化")
            return
        if result.action_type == "clarify" and result.questions:
            if not self.visibility.target:
                self._notice("可以复制改写初稿并手动粘贴。", copy_text=result.optimized_prompt,
                             template=(result.optimized_prompt, style))
                return
            try:
                panel = glass_ui.ClarifyPanel(result.questions, result.explanation)
                self._open_panel(panel, "补充关键信息", target)
            except (OSError, RuntimeError) as error:
                self._notice(str(error), copy_text=result.optimized_prompt,
                             template=(result.optimized_prompt, style))
            else:
                self.clarify_context = target, original, result, style
            return
        self._fill_optimized(target, original, result.optimized_prompt, result.explanation, style)

    def _submit_clarification(self, *, skip=False):
        target, original, result, style = self.clarify_context
        prompt = result.optimized_prompt if skip else backend.compose_clarified_prompt(
            result.optimized_prompt, result.questions, self.panel.values)
        self._close_panel()
        self._fill_optimized(target, original, prompt, result.explanation, style, restore_target=True)

    def _fill_optimized(self, target, original, prompt, explanation, style, *, restore_target=False):
        template = prompt, style
        if not restore_target:
            try:
                self.focus.restore_foreground(self.pid)
            except RuntimeError:
                pass
        try:
            if restore_target and target is not None:
                win.restore_input_target(target)
            if not target or win.get_input_target() != target:
                self._notice("当前窗口或输入焦点已切换，请复制改写结果并手动粘贴。",
                             copy_text=prompt, template=template)
                return
            win.replace_input_box_text(prompt, target=target)
        except (OSError, RuntimeError) as error:
            self._notice(f"{error}\n可以复制改写结果并手动粘贴。", copy_text=prompt,
                         template=template)
            return
        self._save_undo(original, target)
        try:
            bookmarks.add_history(original, prompt, style_mode=style, prompt_scene=self.prompt_scene)
        except (OSError, RuntimeError) as error:
            explanation = f"{explanation}\n未能保存最近改写。{error}"
        self._notice(explanation, "改动说明", template=template)

    def undo_optimize(self):
        if self.pending is not None or self.panel is not None or not self.undo.can_undo or not self.visibility.target:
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
            if self.win_hook is not None:
                self.win_hook.close()
            if self.tray is not None:
                self.tray.close()
            if self.dock_probe is not None:
                self.dock_probe.close()
            self._close_panel()
            self._destroy_toast()
            self.window.unregister_hotkey()
            win.set_clipboard_owner(None)
            self.window.close()
            win.post_quit(0)


def main():
    if os.name != "nt":
        raise SystemExit("提示词胶囊需要 Windows。")
    win.enable_dpi_awareness()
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
