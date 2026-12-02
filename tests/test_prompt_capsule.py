import ctypes
import gc
import io
import json
import os
import queue
import subprocess
import sys
import tempfile
import threading
import unittest
from contextlib import contextmanager
from ctypes import wintypes
from pathlib import Path
from unittest.mock import Mock, patch

from PIL import Image

from prompt_capsule import autostart, backend, bookmarks, glass_ui, win_bridge
from prompt_capsule.app import CapsuleApp, Motion
from prompt_capsule.win_bridge import UndoBuffer
from scripts import build_release


RESULT = {
    "optimized_prompt": "请拟写小红书文案。待补充：主题、目标读者。",
    "explanation": "补充了文案任务结构。主题和读者需要你确认。",
    "action_type": "clarify",
}


def agy_output(**values):
    return json.dumps(values, ensure_ascii=False).encode("utf-8")


def win32_handle_counts():
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    process = kernel32.GetCurrentProcess
    process.argtypes = []
    process.restype = wintypes.HANDLE
    gui_resources = user32.GetGuiResources
    gui_resources.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    gui_resources.restype = wintypes.DWORD
    process_handles = kernel32.GetProcessHandleCount
    process_handles.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    process_handles.restype = wintypes.BOOL
    gc.collect()
    count = wintypes.DWORD()
    if not process_handles(process(), ctypes.byref(count)):
        raise ctypes.WinError(ctypes.get_last_error())
    return gui_resources(process(), 0), gui_resources(process(), 1), count.value


class ReleaseTests(unittest.TestCase):
    def test_release_source_files_include_all_package_modules(self):
        root = Path(__file__).resolve().parents[1]
        package = root / "prompt_capsule"
        required = {(package / "prompt_rules.md").relative_to(root).as_posix()}
        required.update(path.relative_to(root).as_posix() for path in package.glob("*.py") if path.is_file())
        missing = required.difference(build_release.SOURCE_FILES)
        self.assertFalse(missing, f"Missing from SOURCE_FILES: {', '.join(sorted(missing))}")


class BackendTests(unittest.TestCase):
    def test_frozen_rules_are_restored_beside_exe_and_local_edits_take_priority(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            bundled = root / "bundled.md"
            bundled.write_text("默认规则", encoding="utf-8")
            exe = root / "提示词胶囊.exe"
            path = root / "prompt_rules.md"
            with (
                patch.object(sys, "frozen", True, create=True),
                patch.object(sys, "executable", str(exe)),
                patch.object(backend, "_BUNDLED_RULES_PATH", bundled),
                patch.object(backend, "RULES_PATH", path),
            ):
                self.assertEqual(backend._default_rules_path(), path)
                self.assertEqual(backend.load_rules_text(), "默认规则")
                self.assertEqual(path.read_bytes(), bundled.read_bytes())
                path.write_text("自定义规则", encoding="utf-8")
                self.assertEqual(backend.load_rules_text(), "自定义规则")
                path.unlink()
                with patch.object(backend, "_write_bytes", side_effect=PermissionError):
                    self.assertEqual(backend.load_rules_text(), "默认规则")
                self.assertFalse(path.exists())

    def test_default_rules_cover_five_elements_and_two_styles(self):
        text = backend.load_rules_text()
        for phrase in ("角色/场景", "核心任务", "背景信息", "输出格式要求", "参考示例",
                       "concise", "detailed", "无需优化", "对话中", "先定位原因", "待处理数据", "推断补充",
                       "原封不动保留用户原始输入中的 @引用、/斜杠命令", "{{id}}"):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, text)

    def test_rules_are_read_again_after_edit(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "rules.md"
            path.write_text("第一版", encoding="utf-8")
            self.assertEqual(backend.load_rules_text(path), "第一版")
            path.write_text("第二版", encoding="utf-8")
            self.assertEqual(backend.load_rules_text(path), "第二版")

    def test_config_defaults_and_round_trip(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(backend, "CONFIG_DIR", Path(directory)):
            cfg = backend.load_config()
            self.assertEqual(cfg, backend.DEFAULT_CONFIG)
            self.assertIs(cfg["dock_to_input"], True)
            cfg["window_pos"] = [123, 456]
            cfg["dock_to_input"] = False
            backend.save_config(cfg)
            self.assertEqual(backend.load_config(), cfg)

    def test_legacy_config_defaults_to_global_visibility(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(backend, "CONFIG_DIR", Path(directory)):
            (Path(directory) / "config.json").write_text('{"window_pos": [-50, 20]}', encoding="utf-8")
            cfg = backend.load_config()
            self.assertFalse(cfg["only_in_antigravity"])
            self.assertTrue(cfg["dock_to_input"])
            self.assertEqual(cfg["window_pos"], [-50, 20])

    def test_scene_configuration_and_original_input_in_prompt(self):
        original = "@README /review src/main.py\n```py\nresult_id = run()\n```\nTypeError: invalid"
        with (tempfile.TemporaryDirectory() as directory,
              patch.object(backend, "_optimize_agy") as optimize,
              patch.object(backend, "CONFIG_DIR", Path(directory))):
            for scene, expected in (("general", "通用日常"), ("coding", "编程开发"), ("writing", "内容写作"),
                                    ("invalid", "通用日常"), (["coding"], "通用日常")):
                with self.subTest(scene=scene):
                    backend.save_config({**backend.DEFAULT_CONFIG, "prompt_scene": scene, "style_mode": "detailed"})
                    backend.optimize_text(original)
                    prompt, _ = optimize.call_args.args
                    self.assertIn(f"当前档位：detailed\n当前场景：{expected}。", prompt)
                    self.assertIn("原封不动保留用户原始输入中的 @引用、/斜杠命令", prompt)
                    self.assertTrue(prompt.endswith(f"【用户原始输入】\n{original}"))

    def test_builtin_model_migration_and_automatic_default(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(backend, "CONFIG_DIR", Path(directory)):
            for provider, model, expected in (
                ("antigravity", "gemini-3.8-flash-medium", "gemini-4-hydrogen-low"),
                ("antigravity", "", ""),
                ("openai_compatible", "gemini-3.8-flash-low", "gemini-3.8-flash-low"),
            ):
                with self.subTest(provider=provider, model=model):
                    backend.save_config({"provider": provider, "model": model})
                    cfg = backend.load_config()
                    self.assertEqual(cfg["model"], expected)
                    self.assertEqual(glass_ui.SettingsPanel(cfg).settings()["model"], expected)

    def test_agy_prefers_structured_output(self):
        output = agy_output(status="SUCCESS", structured_output=RESULT, response="ignored")
        self.assertEqual(backend._parse_agy_output(output), backend.OptimizeResult(**RESULT))

    def test_agy_extracts_fenced_response_fallback(self):
        response = "结果如下：\n```json\n" + json.dumps(RESULT, ensure_ascii=False) + "\n```"
        output = agy_output(status="SUCCESS", structured_output={}, response=response)
        self.assertEqual(backend._parse_agy_output(output), backend.OptimizeResult(**RESULT))

    def test_agy_propagates_failure_message(self):
        output = agy_output(status="ERROR", error="请重新登录")
        with self.assertRaisesRegex(RuntimeError, "请重新登录"):
            backend._parse_agy_output(output)

    def test_agy_rejects_invalid_envelope_and_incomplete_result(self):
        for output in (b"not json", agy_output(status="SUCCESS", structured_output={"action_type": "rewrite"})):
            with self.subTest(output=output), self.assertRaises(RuntimeError):
                backend._parse_agy_output(output)

    def test_agy_uses_isolated_directory_schema_and_prompt_argument(self):
        with tempfile.TemporaryDirectory() as directory:
            tmp = Path(directory)
            installed = tmp / "agy.exe"
            isolated = tmp / "prompt_capsule_isolated_ws"
            schema = isolated / "schema.json"
            with (
                patch.object(backend, "CONFIG_DIR", tmp / "config"),
                patch.object(backend.tempfile, "gettempdir", return_value=directory),
                patch.object(backend, "_find_agy", return_value=installed),
                patch.object(backend.subprocess, "run") as run,
            ):
                run.return_value = subprocess.CompletedProcess(
                    [], 0, agy_output(status="SUCCESS", structured_output=RESULT), b""
                )
                result = backend.optimize_text("帮我写个小红书文案")
                default_call = run.call_args
                backend.save_config({"model": ""})
                automatic_result = backend.optimize_text("帮我写个小红书文案")
                automatic_command = run.call_args.args[0]
                connection_ok, _, _ = backend.test_connection(backend.load_config())
                connection_command = run.call_args.args[0]
            self.assertEqual(result, backend.OptimizeResult(**RESULT))
            self.assertEqual(json.loads(schema.read_text(encoding="utf-8")), backend.SCHEMA)
            command = default_call.args[0]
            self.assertEqual(command[:-1], [
                str(installed), "--model", "gemini-4-hydrogen-low", "--output-format", "json",
                "--json-schema", str(schema), "--disable-slash-commands", "--print-timeout", "60s",
            ])
            self.assertTrue(command[-1].startswith("-p="))
            self.assertIn("当前档位：concise", command[-1])
            self.assertTrue(command[-1].endswith("【用户原始输入】\n帮我写个小红书文案"))
            self.assertEqual(default_call.kwargs, {
                "stdin": subprocess.DEVNULL, "capture_output": True, "cwd": str(isolated),
                "timeout": 70, "creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0),
            })
            self.assertEqual(automatic_result, result)
            self.assertEqual(automatic_command, [command[0], *command[3:]])
            self.assertTrue(connection_ok)
            self.assertNotIn("--model", connection_command)

    @unittest.skipUnless(os.name == "nt", "requires Windows DPAPI")
    def test_dpapi_round_trip_without_plaintext_on_disk(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "secret.dpapi"
            self.assertEqual(backend.load_api_key(path), "")
            key = "capsule-test-key-保密"
            try:
                saved = backend.save_api_key(key, path)
            except RuntimeError as error:
                # The restricted executor account lacks an initialized DPAPI user key.
                if "错误码 2" in str(error):
                    account = subprocess.check_output(["whoami.exe"], text=True).strip().casefold()
                    if account.endswith("\\codexsandboxoffline"):
                        self.skipTest("the offline sandbox account has no DPAPI user key (Win32 error 2)")
                raise
            self.assertEqual(saved, path)
            self.assertNotIn(key.encode("utf-8"), path.read_bytes())
            self.assertNotIn(key.encode("utf-16-le"), path.read_bytes())
            self.assertEqual(backend.load_api_key(path), key)
            self.assertEqual(list(Path(directory).iterdir()), [path])


class UndoBufferTests(unittest.TestCase):
    def test_save_and_pop_are_single_use(self):
        undo = UndoBuffer()
        self.assertIsNone(undo.pop())
        undo.save("最早")
        undo.save("最近的原文")
        self.assertTrue(undo.can_undo)
        self.assertEqual(undo.pop(), "最近的原文")
        self.assertFalse(undo.can_undo)
        self.assertIsNone(undo.pop())

    def test_empty_text_can_be_saved_and_cleared(self):
        undo = UndoBuffer()
        undo.save("")
        self.assertTrue(undo.can_undo)
        undo.clear()
        self.assertFalse(undo.can_undo)
        self.assertIsNone(undo.original_text)


class AutostartTests(unittest.TestCase):
    def test_frozen_startup_uses_start_with_the_escaped_exe_path(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            exe = root / "中文 & 100% !/提示词胶囊.exe"
            with (
                patch.object(sys, "frozen", True, create=True),
                patch.object(sys, "executable", str(exe)),
            ):
                entry = autostart.enable_autostart(startup_dir=root)
            escaped = str(exe).replace("%", "%%")
            self.assertIn(f'if exist "{escaped}" start "" "{escaped}"', entry.read_text(encoding="utf-8"))

    def test_enable_detect_toggle_and_disable_in_personal_startup(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, APPDATA=directory):
            root = Path(directory) / "中文项目 & 项目"
            startup = Path(directory) / "Microsoft/Windows/Start Menu/Programs/Startup"
            self.assertEqual(autostart.get_startup_dir(), startup)
            self.assertFalse(autostart.is_autostart_enabled())
            self.assertTrue(autostart.toggle_autostart(root))
            entry = autostart.get_autostart_file()
            self.assertEqual(entry, startup / "AntigravityPromptCapsule.cmd")
            self.assertTrue(autostart.is_autostart_enabled())
            self.assertTrue(entry.read_bytes().startswith(b"@echo off\r\nchcp 65001 >nul\r\n"))
            self.assertIn(f'if exist "{root / "启动提示词胶囊.bat"}"', entry.read_text(encoding="utf-8"))
            self.assertFalse(autostart.toggle_autostart())
            self.assertFalse(entry.exists())
            autostart.disable_autostart()

    @unittest.skipUnless(os.name == "nt", "requires cmd.exe")
    def test_startup_runs_unicode_launcher_and_silently_skips_missing_target(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            root = base / "中文 & %PATH% !"
            root.mkdir()
            launcher = root / "启动提示词胶囊.bat"
            launcher.write_bytes(b"@echo off\r\necho launched>marker.txt\r\n")
            entry = autostart.enable_autostart(root, base)
            command = ["cmd.exe", "/d", "/v:on", "/c", entry.name]
            launch = subprocess.run(command, cwd=base, capture_output=True, check=True)
            self.assertEqual(launch.stderr, b"")
            self.assertEqual((base / "marker.txt").read_bytes().strip(), b"launched")
            (base / "marker.txt").unlink()
            launcher.unlink()
            missing = subprocess.run(command, cwd=base, capture_output=True, check=True)
            self.assertEqual((missing.stdout, missing.stderr), (b"", b""))
            self.assertFalse((base / "marker.txt").exists())


class GlassUiTests(unittest.TestCase):
    def test_design_tokens_and_animation_ease(self):
        keys = {"glass", "gradient", "border", "highlight", "button", "hover", "pressed",
                "text", "muted", "star", "close_hover", "close_ink", "divider", "ambient", "contact",
                "active_pill", "active_border", "input_bg"}
        for tokens in (glass_ui.DARK_TOKENS, glass_ui.LIGHT_TOKENS):
            self.assertEqual(tokens.keys(), keys)
            self.assertTrue(all(len(rgba) == 4 and all(0 <= c <= 255 for c in rgba)
                                for rgba in tokens.values()))
        self.assertEqual(glass_ui.ease_out_cubic(0), 0)
        self.assertEqual(glass_ui.ease_out_cubic(0.5), 0.875)
        self.assertEqual(glass_ui.ease_out_cubic(1), 1)
        motion = Motion(1)
        motion.go(0, 180, 1)
        faded = motion.value(1.09)
        motion.go(1, 180, 1.09)
        self.assertEqual(motion.value(1.09), faded)
        self.assertFalse(motion.active(1.28))
        self.assertEqual(motion.value(1.28), 1)

    def test_supersampling_dpi_transparency_and_capsule_hitboxes(self):
        for dpi in (96, 144, 192):
            for dark in (False, True):
                with self.subTest(dpi=dpi, dark=dark):
                    scale = glass_ui.dpi_scale(dpi)
                    real_resize = Image.Image.resize
                    with patch.object(Image.Image, "resize", autospec=True,
                                      side_effect=real_resize) as resize:
                        frame = glass_ui.render_capsule(dpi, dark, undo_progress=1, optimizing_phase=.5)
                    source, size, resample = next(
                        call.args for call in resize.call_args_list
                        if len(call.args) == 3 and call.args[2] == Image.Resampling.LANCZOS
                    )
                    self.assertEqual(resample, Image.Resampling.LANCZOS)
                    self.assertEqual(source.size, tuple(3 * value for value in size))
                    self.assertEqual(frame.image.size, (round(376 * scale), round(68 * scale)))
                    self.assertEqual(frame.image.mode, "RGBA")
                    self.assertLess(frame.image.getpixel((0, 0))[3], 12)
                    for x, region in ((29, "drag"), (90, "optimize"), (244, "settings"),
                                      (293, "undo"), (342, "close")):
                        self.assertEqual(frame.hit_test(x * scale, 34 * scale), region)
                    self.assertIsNone(frame.hit_test(14 * scale, 14 * scale))
        collapsed = glass_ui.render_capsule()
        partial = glass_ui.render_capsule(undo_progress=.5)
        self.assertNotIn("undo", collapsed.hitboxes)
        self.assertEqual(collapsed.image.size, (310, 68))
        self.assertEqual(partial.image.width - collapsed.image.width, 33)
        self.assertEqual(partial.hit_test(286, 34), "undo")
        self.assertEqual(win_bridge.signed_point((0xFFFB << 16) | 0xFFF6), (-10, -5))

    def test_toast_wrap_fallback_buttons_and_premultiplied_bgra(self):
        text = "这是一段说明" * 20
        notice = glass_ui.ToastBubble(text).render(144)
        toast = glass_ui.ToastBubble(text, copy_text="改写结果").render(144, True)
        self.assertEqual(toast.image.width, 582)
        self.assertEqual(toast.image.height - notice.image.height, 54)
        self.assertEqual(toast.hit_test(325 * 1.5, 41 * 1.5), "close")
        box = toast.hitboxes["copy"]
        self.assertEqual(toast.hit_test(280 * 1.5, (box.top + 12) * 1.5), "copy")
        self.assertNotIn("copy", notice.hitboxes)
        image = Image.new("RGBA", (2, 1))
        image.putdata([(200, 100, 50, 128), (255, 255, 255, 0)])
        self.assertEqual(win_bridge.premultiplied_bgra(image), bytes((25, 50, 100, 128, 0, 0, 0, 0)))

    def test_shimmer_and_press_produce_distinct_frames(self):
        animated = glass_ui.render_capsule(dark=True, optimizing_phase=.45)
        resting = glass_ui.render_capsule(dark=True)
        shimmer = glass_ui.render_capsule(dark=True, optimizing_phase=.65)
        pressed = glass_ui.render_capsule(dark=True, pressed={"optimize": 1})
        self.assertNotEqual(animated.image.tobytes(), shimmer.image.tobytes())
        self.assertNotEqual(resting.image.tobytes(), pressed.image.tobytes())

    @unittest.skipUnless(os.name == "nt" and ctypes.sizeof(ctypes.c_void_p) == 8,
                         "requires a 64-bit Windows desktop")
    def test_offscreen_layered_window_updates_without_handle_leaks(self):
        win_bridge.enable_dpi_awareness()
        frames = [glass_ui.render_capsule(dpi, dark, undo_progress=undo, optimizing_phase=phase)
                  for dpi in (96, 144) for dark in (False, True)
                  for undo, phase in ((0, None), (0, .4), (.5, .6), (1, None))]
        frames.extend(glass_ui.render_capsule(dark=dark, style_mode="detailed", bookmarks_open=opened)
                      for dark in (False, True) for opened in (False, True))
        frames.extend(glass_ui.render_capsule(dark=dark, settings_open=True) for dark in (False, True))
        frames.extend(glass_ui.ToastBubble("改动说明", copy_text="编辑后的内容",
                                           can_bookmark=True, bookmarked=saved).render(96, True)
                      for saved in (False, True))

        items = [bookmarks.BookmarkItem(str(i), f"模板 {i}", f"内容 {i}") for i in range(6)]

        def exercise():
            window = win_bridge.LayeredWindow("Offscreen glass smoke")
            try:
                self.assertEqual(window.send(win_bridge.WM_MOUSEACTIVATE), win_bridge.MA_NOACTIVATE)
                self.assertEqual(win_bridge.MA_NOACTIVATE, 3)
                for frame in frames:
                    self.assertTrue(window.present(frame.image, -10000, -10000, 127))
                    self.assertTrue(window.present(frame.image, -10000, -10000, 255))
            finally:
                window.close()

            with (patch.object(win_bridge, "monitor_work_area", return_value=(-10000, -10000, -9000, -9000)),
                  patch.object(win_bridge, "post_quit"),
                  patch.object(win_bridge.LayeredWindow, "focus", return_value=True),
                  patch.object(win_bridge.FocusTracker, "restore_foreground"),
                  patch.object(win_bridge, "get_input_target", return_value=(10, 11)),
                  patch.object(bookmarks, "load_bookmarks", return_value=items)):
                app = CapsuleApp(backend.DEFAULT_CONFIG.copy())
                try:
                    app._toggle_panel()
                    panel_window = app.panel_window
                    self.assertEqual(panel_window.send(win_bridge.WM_MOUSEACTIVATE), win_bridge.MA_ACTIVATE)
                    now = app.panel_motion.since + .25
                    app._tick(now)
                    scale = glass_ui.dpi_scale(app.panel_frame.dpi)
                    self.assertTrue(panel_window.visible)
                    self.assertEqual(panel_window.position[1] + app.panel_frame.image.height
                                     - 2 * round(14 * scale) + round(10 * scale),
                                     app.window.position[1])
                    panel_window.send(win_bridge.WM_MOUSEWHEEL, ((-120) & 0xFFFF) << 16)
                    app._tick(now)
                    self.assertEqual(app.panel_frame.hit_test(50 * scale, 123 * scale), "item:1")
                    for char in "模板 5":
                        panel_window.send(win_bridge.WM_CHAR, ord(char))
                    app._tick(now)
                    self.assertEqual(app.panel.query, "模板 5")
                    self.assertEqual(app.panel_frame.hit_test(50 * scale, 123 * scale), "item:5")
                    self.assertEqual(len(app.panel.matches), 1)
                    panel_window.send(win_bridge.WM_CLOSE)
                    app._tick(now)
                    self.assertIsNone(panel_window.hwnd)
                    self.assertIsNone(app.panel_window)
                finally:
                    app.close()
            # Dispatch any WinEvent notifications Windows queued while the windows were open.
            win_bridge.post_quit(0)
            win_bridge.message_loop()

        exercise()  # Warm the Win32 class and first-use GDI paths before measuring resources.
        baseline = win32_handle_counts()
        for _ in range(3):
            exercise()
        self.assertEqual(win32_handle_counts(), baseline)
        print(f"\nOffscreen layered smoke: {len(frames)} capsule/toast frames + interactive panel, "
              f"GDI/USER/kernel handles {baseline}")

    @unittest.skipUnless(os.name == "nt", "requires Win32")
    def test_fallback_follow_poll_fades_and_docked_undo_keeps_right_edge(self):
        with (patch.object(win_bridge, "is_antigravity_foreground", return_value=False) as match,
              patch.object(win_bridge, "monitor_work_area", return_value=(-10000, -10000, -9000, -9000)),
              patch("prompt_capsule.app.time.monotonic", return_value=1) as clock,
              patch.object(win_bridge, "post_quit")):
            app = CapsuleApp({**backend.DEFAULT_CONFIG, "only_in_antigravity": True})
            try:
                self.assertFalse(app.window.visible)
                match.return_value = True
                app._poll()
                app._tick(app.visibility.since + .09)
                self.assertTrue(app.window.visible)
                original_right = app.window.position[0] + app.frame.image.width
                app.undo_motion.go(1, 220, app.visibility.since)
                app._tick(app.visibility.since + .25)
                self.assertEqual(app.window.position[0] + app.frame.image.width, original_right)
                self.assertFalse(app.animating)
                clock.return_value = 1.3
                match.return_value = False
                app._poll()
                app._tick(app.visibility.since + .09)
                self.assertTrue(app.window.visible)
                app._tick(app.visibility.since + .181)
                self.assertFalse(app.window.visible)
                self.assertFalse(app.animating)
            finally:
                app.close()

    @unittest.skipUnless(os.name == "nt", "requires Win32")
    def test_foreground_matches_title_or_image_and_retains_own_state(self):
        def write_title(hwnd, buffer, size):
            buffer.value = title

        def write_image(handle, flags, buffer, size):
            buffer.value = image_path
            return True

        title = "Editor"
        image_path = r"C:\Tools\AnTiGrAvItY.exe"
        with (patch.object(win_bridge, "_foreground", return_value=10),
              patch.object(win_bridge, "_window_pid", return_value=20),
              patch.object(win_bridge, "_title_length", return_value=64),
              patch.object(win_bridge, "_get_title", side_effect=write_title),
              patch.object(win_bridge, "_open_process", return_value=30) as open_process,
              patch.object(win_bridge, "_query_image", side_effect=write_image),
              patch.object(win_bridge, "_close_handle") as close_handle):
            self.assertTrue(win_bridge.is_antigravity_foreground(99))
            close_handle.assert_called_once_with(30)
            image_path = r"C:\Antigravity\Browser.exe"
            self.assertFalse(win_bridge.is_antigravity_foreground(99))
            open_process.reset_mock()
            title = "Workspace — Antigravity"
            self.assertTrue(win_bridge.is_antigravity_foreground(99))
            self.assertFalse(win_bridge.is_antigravity_foreground(20, last_state=False))
            open_process.assert_not_called()

    @unittest.skipUnless(os.name == "nt", "requires Win32")
    def test_model_thread_posts_result_to_native_loop_and_preserves_copy_fallback(self):
        result = backend.OptimizeResult("改写结果", "说明", "rewrite")
        with (patch.object(win_bridge, "monitor_work_area", return_value=(-10000, -10000, -9000, -9000)),
              patch.object(win_bridge.FocusTracker, "restore_foreground"),
              patch.object(win_bridge, "get_input_target", side_effect=[(10, 11), (20, 21)]),
              patch.object(win_bridge, "capture_input_box_text", return_value="原文"),
              patch.object(win_bridge, "replace_input_box_text") as replace,
              patch.object(backend, "optimize_text", return_value=result)):
            app = CapsuleApp(backend.DEFAULT_CONFIG.copy())
            hwnd = app.window.hwnd
            finish = app._finish_optimize
            processed = []

            def finish_and_close(value):
                finish(value)
                processed.append(app.toast.copy_text)
                win_bridge.post_message(hwnd, win_bridge.WM_CLOSE)

            # Ensure a missing or misrouted notification fails promptly.
            watchdog = threading.Timer(2, win_bridge.post_message, (hwnd, win_bridge.WM_CLOSE))
            watchdog.start()
            try:
                with patch.object(app, "_finish_optimize", side_effect=finish_and_close):
                    app.optimize()
                    win_bridge.message_loop()
                self.assertEqual(processed, [result.optimized_prompt])
                replace.assert_not_called()
            finally:
                watchdog.cancel()
                watchdog.join()
                app.close()


class DockProbeTests(unittest.TestCase):
    def test_dock_position_at_96_and_144_dpi(self):
        work = (-1000, 30, 1000, 900)
        for dpi, top, gap in ((96, 548, 12), (144, 522, 18)):
            with self.subTest(dpi=dpi):
                center, y = win_bridge.compute_dock_position((-301, 600, 100, 640), dpi, work)
                self.assertEqual((center, y), (-101, top))
                self.assertEqual(y + round(glass_ui.CAPSULE_HEIGHT * dpi / 96) + gap, 600)
                self.assertEqual(win_bridge.compute_dock_position((0, 44, 200, 70), dpi, work), (100, 30))
                height = round(glass_ui.CAPSULE_HEIGHT * dpi / 96)
                self.assertEqual(win_bridge.compute_dock_position((0, 1000, 200, 1030), dpi, work),
                                 (100, 900 - height))

    def test_input_rect_minimum_size_and_window_tolerance(self):
        window = (50, 50, 500, 500)
        self.assertTrue(win_bridge._valid_input_rect((26, 504, 146, 524), window))
        for rect in ((25, 504, 146, 524), (26, 504, 145, 524), (26, 505, 146, 524), (26, 505, 146, 525)):
            with self.subTest(rect=rect):
                self.assertFalse(win_bridge._valid_input_rect(rect, window))

    @unittest.skipUnless(os.name == "nt", "requires Win32")
    def test_active_antigravity_window_and_rect_require_available_window(self):
        rect = (10, 20, 800, 600)

        def get_rect(hwnd, out):
            out._obj.left, out._obj.top, out._obj.right, out._obj.bottom = rect
            return True

        with (patch.object(win_bridge, "_foreground", return_value=11) as foreground,
              patch.object(win_bridge, "_window_pid", side_effect={11: 99, 22: 200, 33: 300}.__getitem__),
              patch.object(win_bridge, "_is_window", return_value=True) as exists,
              patch.object(win_bridge, "_is_visible", return_value=True) as visible,
              patch.object(win_bridge, "_is_iconic", return_value=False) as iconic,
              patch.object(win_bridge, "_matches_antigravity", side_effect=lambda hwnd, pid: hwnd == 22),
              patch.object(win_bridge, "_window_rect", side_effect=get_rect)):
            self.assertEqual(win_bridge.active_antigravity_hwnd(99, 22), 22)
            self.assertEqual(win_bridge.window_rect(22), rect)
            foreground.return_value = 33
            self.assertIsNone(win_bridge.active_antigravity_hwnd(99, 22))
            foreground.return_value = 22
            self.assertEqual(win_bridge.active_antigravity_hwnd(99), 22)
            for check, result in ((exists, False), (visible, False), (iconic, True)):
                with self.subTest(check=check):
                    previous, check.return_value = check.return_value, result
                    self.assertIsNone(win_bridge.active_antigravity_hwnd(99))
                    self.assertIsNone(win_bridge.window_rect(22))
                    check.return_value = previous
            rect = (10, 20, 10, 600)
            self.assertIsNone(win_bridge.window_rect(22))

    def test_probe_uses_latest_pending_request_and_releases_client_on_worker(self):
        window = (0, 0, 800, 600)
        entered, release = threading.Event(), threading.Event()
        calls, lifecycle = [], []
        notifications = queue.Queue()
        client = object()

        @contextmanager
        def uia_client():
            lifecycle.append(threading.get_ident())
            try:
                yield client
            finally:
                lifecycle.append(threading.get_ident())

        def find(opened_client, hwnd, rect):
            calls.append((opened_client, hwnd, rect))
            if hwnd == 10:
                entered.set()
                release.wait(2)
            return 100, 400, 400, 480

        def post(hwnd, message):
            notifications.put((hwnd, message))
            return True

        with (patch.object(win_bridge, "_uia_client", uia_client),
              patch.object(win_bridge, "_find_input_rect", find), patch.object(win_bridge, "post_message", post)):
            probe = win_bridge.InputBoxDockProbe(77)
            try:
                probe.request(10, window)
                self.assertTrue(entered.wait(2))
                probe.clear()
                probe.request(20, window)
                probe.request(30, window)
                release.set()
                self.assertEqual(notifications.get(timeout=2), (77, win_bridge.WM_DOCK_RESULT))
                self.assertEqual(probe.pop_result(), (30, window, (100, 400, 400, 480)))
                self.assertIsNone(probe.pop_result())
            finally:
                release.set()
                probe.close()
            self.assertFalse(probe._thread.is_alive())
        self.assertEqual(calls, [(client, 10, window), (client, 30, window)])
        self.assertEqual(lifecycle, [probe._thread.ident, probe._thread.ident])
        self.assertNotEqual(lifecycle[0], threading.get_ident())


class BookmarksTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "bookmarks.json"

    def test_default_templates_and_persisted_empty_list(self):
        items = bookmarks.load_bookmarks(self.path)
        self.assertEqual([item.title for item in items],
                         ["零基础通俗科普讲解", "杂乱笔记整理为行动清单"])
        self.assertEqual(len({item.id for item in items}), 2)
        self.assertIn("我想了解的内容是：", items[0].content)
        for item in items:
            self.assertTrue(bookmarks.delete_bookmark(item.id, self.path))
        self.assertEqual(json.loads(self.path.read_text("utf-8")), [])
        self.assertEqual(bookmarks.load_bookmarks(self.path), [])

    def test_add_deduplicates_and_delete_is_idempotent(self):
        content = "  草稿提示词\n第二行\n"
        saved = bookmarks.add_bookmark(content, style_mode="detailed", path=self.path)
        self.assertEqual(saved.title, "草稿提示词")
        self.assertEqual(saved.content, content)
        self.assertEqual(saved.style_mode, "detailed")
        self.assertEqual(bookmarks.add_bookmark(content.strip(), "其他标题", path=self.path), saved)
        self.assertEqual(bookmarks.load_bookmarks(self.path).count(saved), 1)
        self.assertTrue(bookmarks.delete_bookmark(saved.id, self.path))
        self.assertFalse(bookmarks.delete_bookmark(saved.id, self.path))
        with self.assertRaises(ValueError):
            bookmarks.add_bookmark("  ", path=self.path)

    def test_search_matches_title_and_content(self):
        extra = bookmarks.add_bookmark("Use JSON", "接口模板", path=self.path)
        items = bookmarks.load_bookmarks(self.path)
        self.assertEqual(bookmarks.search_bookmarks(" 接口 ", items), [extra])
        self.assertEqual(bookmarks.search_bookmarks("json", items), [extra])
        self.assertEqual(bookmarks.search_bookmarks("下一步行动", items), [items[-1]])
        self.assertEqual(bookmarks.search_bookmarks(" ", items), items)
        self.assertEqual(bookmarks.search_bookmarks("no match", items), [])


class HistoryTests(unittest.TestCase):
    def test_history_caps_deduplicates_and_preserves_original_text(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "history.json"
            self.assertEqual(bookmarks.load_history(path), [])
            bookmarks.add_history("空白", " \n ", path=path)
            self.assertFalse(path.exists())
            for i in range(7):
                latest = bookmarks.add_history(f"原文 {i}", f"改写 {i}", path=path)
            updated = bookmarks.add_history("@原始引用\n", " 改写 6\n", style_mode="detailed",
                                            prompt_scene="coding", path=path)
            self.assertEqual(latest.id, updated.id)
            recent = bookmarks.load_history(path)
            self.assertEqual(recent[0], updated)
            self.assertEqual([item.optimized.strip() for item in recent], [f"改写 {i}" for i in (6, 5, 4, 3, 2)])
            self.assertEqual(recent[0].original, "@原始引用\n")
            self.assertTrue(path.read_bytes().startswith(b"["))
            self.assertTrue(bookmarks.delete_history(updated.id, path))
            self.assertFalse(bookmarks.delete_history(updated.id, path))
            self.assertEqual(len(bookmarks.load_history(path)), 4)

    def test_history_load_accepts_valid_fields_and_rejects_invalid_document(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "history.json"
            path.write_text(json.dumps([None, {"id": 1, "original": "", "optimized": "跳过"},
                                        {"id": "ok", "original": "", "optimized": "保留", "extra": True},
                                        {"id": "ok", "original": "", "optimized": "跳过"}]), encoding="utf-8")
            self.assertEqual(bookmarks.load_history(path), [bookmarks.HistoryItem("ok", "", "保留")])
            path.write_text("{}", encoding="utf-8")
            with self.assertRaisesRegex(RuntimeError, r"history\.json"):
                bookmarks.load_history(path)


@unittest.skipUnless(os.name == "nt", "requires Win32")
class NativeIntegrationTests(unittest.TestCase):
    def test_hook_routes_only_expected_window_events_and_unhooks_once(self):
        foreground, geometry = Mock(), Mock()
        with (patch.object(win_bridge, "_set_win_event_hook", side_effect=[11, 12]) as install,
              patch.object(win_bridge, "_unhook_win_event") as remove):
            hook = win_bridge.WindowEventHook(on_foreground=foreground, on_window_event=geometry)
            callback = hook._callback
            self.assertEqual([call.args[:2] for call in install.call_args_list], [
                (win_bridge.EVENT_SYSTEM_FOREGROUND, win_bridge.EVENT_SYSTEM_FOREGROUND),
                (win_bridge.EVENT_SYSTEM_MOVESIZEEND, win_bridge.EVENT_OBJECT_LOCATIONCHANGE),
            ])
            self.assertTrue(all(call.args[3] is callback for call in install.call_args_list))
            hook.set_tracked_hwnd(75)
            callback(11, win_bridge.EVENT_SYSTEM_FOREGROUND, 100, -4, 1, 0, 0)
            foreground.assert_called_once_with()
            location = win_bridge.EVENT_OBJECT_LOCATIONCHANGE
            for event, hwnd, obj, child in ((location, 76, 0, 0), (location, 75, -4, 0),
                                            (location, 75, 0, 1), (0x800A, 75, 0, 0)):
                callback(12, event, hwnd, obj, child, 0, 0)
            geometry.assert_not_called()
            events = (location, win_bridge.EVENT_SYSTEM_MOVESIZEEND,
                      win_bridge.EVENT_SYSTEM_MINIMIZESTART, win_bridge.EVENT_SYSTEM_MINIMIZEEND)
            for event in events:
                callback(12, event, 75, 0, 0, 0, 0)
            self.assertEqual([call.args for call in geometry.call_args_list], [(event, 75) for event in events])
            hook.close()
            hook.close()
            self.assertIsNone(hook._callback)
            self.assertIsNone(hook.tracked_hwnd)
            self.assertEqual([call.args for call in remove.call_args_list], [(11,), (12,)])

    def test_tray_owns_only_file_icon_and_tolerates_unavailable_shell(self):
        events = []

        def notify(command, pointer):
            data = pointer._obj
            events.append((command, data.uFlags, data.uCallbackMessage, data.szInfoTitle))
            return accept

        with (patch.object(Path, "is_file", return_value=True),
              patch.object(win_bridge, "_load_image", return_value=11),
              patch.object(win_bridge, "_destroy_icon") as destroy,
              patch.object(win_bridge, "_shell_notify_icon", side_effect=notify)):
            tray = win_bridge.TrayIcon(20)
            accept = True
            self.assertTrue(tray.add("提示词胶囊"))
            self.assertTrue(tray.add())
            tray.notify("已收起", "双击测试")
            tray.close()
            tray.close()
            self.assertEqual(events, [(0, 7, win_bridge.WM_TRAY_ICON, ""), (1, 16, 0, "已收起"), (2, 0, 0, "")])
            destroy.assert_called_once_with(11)
            accept = False
            self.assertFalse(tray.add())
            self.assertEqual(destroy.call_count, 2)
            tray.close()
            self.assertEqual(destroy.call_count, 2)
        with (patch.object(Path, "is_file", return_value=False),
              patch.object(win_bridge, "_load_icon", return_value=12) as load,
              patch.object(win_bridge, "_destroy_icon") as destroy,
              patch.object(win_bridge, "_shell_notify_icon", return_value=True)):
            self.assertTrue(tray.add())
            load.assert_called_once_with(None, 32512)
            tray.close()
            destroy.assert_not_called()

    def test_native_tray_menu_returns_command_and_releases_menu_on_failure(self):
        with (patch.object(win_bridge, "_create_popup_menu", return_value=8),
              patch.object(win_bridge, "_append_menu", return_value=True) as append,
              patch.object(win_bridge, "_set_foreground") as foreground,
              patch.object(win_bridge, "cursor_position", return_value=(10, 20)),
              patch.object(win_bridge, "_track_popup_menu", return_value=2) as track,
              patch.object(win_bridge, "_destroy_menu") as destroy,
              patch.object(win_bridge, "_post_message") as post):
            self.assertEqual(win_bridge.popup_menu(7, [(2, "打开设置")]), 2)
            append.assert_called_once_with(8, 0, 2, "打开设置")
            foreground.assert_called_once_with(7)
            track.assert_called_once_with(8, 0x0182, 10, 20, 7, None)
            post.assert_called_once_with(7, 0, 0, 0)
            append.return_value = False
            self.assertEqual(win_bridge.popup_menu(7, [(2, "打开设置")]), 0)
            self.assertEqual(destroy.call_count, 2)


class PhaseAGlassTests(unittest.TestCase):
    def test_capsule_mode_bookmarks_and_settings_hitboxes_and_active_states(self):
        for dpi in (96, 144):
            for dark in (False, True):
                with self.subTest(dpi=dpi, dark=dark):
                    scale = glass_ui.dpi_scale(dpi)
                    inactive = glass_ui.render_capsule(dpi, dark)
                    detailed = glass_ui.render_capsule(dpi, dark, style_mode="detailed")
                    active = glass_ui.render_capsule(dpi, dark, style_mode="detailed", bookmarks_open=True)
                    settings_active = glass_ui.render_capsule(dpi, dark, settings_open=True)
                    self.assertEqual(active.hitboxes["mode"], glass_ui.Hitbox(154, 20, 194, 48, 14))
                    self.assertEqual(active.hitboxes["bookmarks"], glass_ui.Hitbox(198, 20, 226, 48, 14))
                    self.assertEqual(settings_active.hitboxes["settings"], glass_ui.Hitbox(230, 20, 258, 48, 14))
                    self.assertEqual(active.hit_test(174 * scale, 34 * scale), "mode")
                    self.assertEqual(active.hit_test(212 * scale, 34 * scale), "bookmarks")
                    self.assertEqual(settings_active.hit_test(244 * scale, 34 * scale), "settings")
                    self.assertNotEqual(inactive.image.tobytes(), detailed.image.tobytes())
                    self.assertNotEqual(detailed.image.tobytes(), active.image.tobytes())
                    self.assertNotEqual(inactive.image.tobytes(), settings_active.image.tobytes())

    def test_toast_bookmark_action_shares_copy_row(self):
        toast = glass_ui.ToastBubble("说明")
        plain = toast.render()
        toast.can_bookmark = True
        available = toast.render()
        button = available.hitboxes["bookmark"]
        self.assertEqual((button.left, button.right, button.bottom - button.top), (30, 138, 28))
        self.assertNotIn("bookmark", plain.hitboxes)
        self.assertEqual(available.image.height - plain.image.height, 36)
        self.assertEqual(available.hit_test(84, button.top + 14), "bookmark")
        toast.bookmarked = True
        saved = toast.render()
        self.assertNotEqual(saved.image.tobytes(), available.image.tobytes())
        toast.copy_text = "改写后的文本"
        both = toast.render()
        self.assertEqual(both.image.size, saved.image.size)
        self.assertEqual(both.hitboxes["copy"].top, button.top)

    def test_panel_scroll_search_and_delete_hit_priority(self):
        items = [bookmarks.BookmarkItem(str(i), f"模板 {i}", f"内容 {i}") for i in range(7)]
        panel = glass_ui.BookmarkPanel(items)
        frame = panel.render()
        self.assertEqual(frame.image.width, 388)
        self.assertEqual(frame.hit_test(254, 39), "save")
        self.assertEqual(frame.hit_test(332, 39), "close")
        self.assertEqual(frame.hit_test(100, 74), "search")
        self.assertEqual(frame.hit_test(50, 123), "item:0")
        self.assertEqual(frame.hit_test(332, 123), "del:0")
        self.assertNotIn("item:4", frame.hitboxes)
        panel.scroll(99)
        frame = panel.render(dark=True, hover="del:3")
        self.assertEqual(panel.scroll_offset, 3)
        self.assertEqual(frame.hit_test(50, 123), "item:3")
        self.assertIn("item:6", frame.hitboxes)
        panel.set_items(items[:5])
        self.assertEqual(panel.scroll_offset, 1)
        panel.set_query("内容 4")
        frame = panel.render(144, True)
        self.assertEqual(panel.scroll_offset, 0)
        self.assertEqual(frame.hit_test(50 * 1.5, 123 * 1.5), "item:4")
        self.assertEqual(frame.hit_test(342 * 1.5, 74 * 1.5), "clear_search")
        panel.set_query("不存在的内容")
        self.assertEqual(panel.matches, [])
        self.assertFalse(any(key.startswith("item:") for key in panel.render().hitboxes))

    @unittest.skipUnless(os.name == "nt", "requires Win32")
    def test_ime_start_passes_client_anchor_to_imm32(self):
        window = win_bridge.LayeredWindow("Offscreen IME anchor", activatable=True)
        self.addCleanup(window.close)
        window.ime_anchor = (93, 135)
        forms = []

        def collect(context, pointer):
            form = pointer._obj
            forms.append((context, form.style, form.point.x, form.point.y))
            return True

        with (patch.object(win_bridge, "_ime_context", return_value=5) as get_context,
              patch.object(win_bridge, "_ime_composition", side_effect=collect),
              patch.object(win_bridge, "_ime_candidate", side_effect=collect),
              patch.object(win_bridge, "_ime_release") as release):
            window.send(win_bridge.WM_IME_STARTCOMPOSITION)
        self.assertEqual(forms, [(5, win_bridge.CFS_POINT, 93, 135),
                                 (5, win_bridge.CFS_CANDIDATEPOS, 93, 135)])
        get_context.assert_called_once_with(window.hwnd)
        release.assert_called_once_with(window.hwnd, 5)

    @unittest.skipUnless(os.name == "nt", "requires Win32")
    def test_mode_toast_draft_and_fill_undo(self):
        target = (10, 11)
        original = "原聊天草稿"
        result = backend.OptimizeResult("改写结果", "说明", "rewrite")
        with (tempfile.TemporaryDirectory() as directory,
              patch.object(backend, "CONFIG_DIR", Path(directory)),
              patch.object(win_bridge, "monitor_work_area", return_value=(-10000, -10000, -9000, -9000)),
              patch.object(win_bridge, "post_quit"),
              patch.object(win_bridge.LayeredWindow, "focus", return_value=True),
              patch.object(win_bridge.FocusTracker, "restore_foreground"),
              patch.object(win_bridge, "restore_input_target") as restore,
              patch.object(win_bridge, "get_input_target", return_value=target),
              patch.object(win_bridge, "capture_input_box_text", return_value=original) as capture,
              patch.object(win_bridge, "replace_input_box_text") as replace):
            app = CapsuleApp(backend.DEFAULT_CONFIG.copy())
            try:
                app._toggle_mode()
                self.assertEqual(backend.load_config()["style_mode"], "detailed")
                app.pending = target, original, "detailed"
                app._finish_optimize(result)
                self.assertTrue(app.toast.can_bookmark)
                app._mouse_down(app.toast_window, "bookmark")
                app._mouse_up(app.toast_window, "bookmark")
                self.assertTrue(app.toast.bookmarked)
                saved = bookmarks.load_bookmarks()[0]
                self.assertEqual((saved.content, saved.style_mode), (result.optimized_prompt, "detailed"))

                app._toggle_panel()
                app._panel_click("save")
                self.assertIn(original, [item.content for item in app.panel.items])
                capture.reset_mock()
                restore.reset_mock()
                replace.reset_mock()
                app._panel_click(f"item:{saved.id}")
                self.assertIsNone(app.panel)
                restore.assert_called_once_with(target)
                capture.assert_called_once_with(target=target)
                replace.assert_called_once_with(saved.content, target=target)
                self.assertEqual(app.undo.original_text, original)
                self.assertEqual(app.undo_target, target)
                self.assertEqual(app.undo_motion.target, 1)
                app.undo_optimize()
                replace.assert_called_with(original, target=target)
                self.assertFalse(app.undo.can_undo)
            finally:
                app.close()


class PhaseBBackendTests(unittest.TestCase):
    def test_parse_questions_and_legacy_responses(self):
        self.assertEqual(backend._result(RESULT), backend.OptimizeResult(**RESULT))
        value = {**RESULT, "action_type": "clarify", "questions": [
            {"id": "theme", "label": "  主题  ", "placeholder": "旅行"},
            {"label": " "}, None, {"label": "受众"}, {"id": "format", "label": "形式"}, {"label": "超出上限"},
        ]}
        self.assertEqual(backend._result(value).questions, (
            backend.ClarifyQuestion("theme", "主题", "旅行"),
            backend.ClarifyQuestion("q4", "受众"),
            backend.ClarifyQuestion("format", "形式"),
        ))
        self.assertEqual(backend._result({**value, "questions": "invalid"}).questions, ())
        self.assertEqual(backend.SCHEMA["properties"]["questions"]["maxItems"], 3)

    def test_compose_placeholders_and_append(self):
        questions = [backend.ClarifyQuestion("theme", "主题"), backend.ClarifyQuestion("reader", "受众")]
        answers = {"theme": " 露营 ", "reader": " "}
        self.assertEqual(backend.compose_clarified_prompt("写 {{theme}}，读者是 {{reader}}。", questions, answers),
                         "写 露营，读者是 （请按通用最佳方案处理）。")
        self.assertEqual(backend.compose_clarified_prompt("写 {{theme}}，{{reader}}", questions,
                                                        {"theme": "{{reader}}", "reader": "学生"}),
                         "写 {{reader}}，学生")
        self.assertEqual(backend.compose_clarified_prompt("写一篇文案\n ", questions, answers),
                         "写一篇文案\n\n【补充关键信息】\n- 主题：露营")
        self.assertEqual(backend.compose_clarified_prompt(" 写一篇文案\n ", questions, {}), "写一篇文案")

    def test_key_presence_and_idempotent_delete(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(backend, "CONFIG_DIR", Path(directory)):
            key_file = Path(directory) / "secret.dpapi"
            self.assertFalse(backend.has_api_key())
            self.assertFalse(backend.delete_api_key(key_file))
            key_file.write_bytes(b"encrypted blob")
            self.assertTrue(backend.has_api_key(key_file))
            self.assertTrue(backend.delete_api_key())
            self.assertFalse(backend.has_api_key())
            self.assertFalse(backend.delete_api_key())

    def test_direct_test_and_optimize_use_the_expected_payload_and_key(self):
        cfg = {"provider": "openai_compatible", "api_base_url": "https://example.invalid/v1/", "model": "test"}

        def completion(content):
            return io.BytesIO(json.dumps({"choices": [{"message": {"content": content}}]}).encode("utf-8"))

        with (patch.object(backend, "load_api_key", return_value="stored-key") as load,
              patch.object(backend.urllib.request, "build_opener") as opener,
              patch.object(backend.time, "monotonic", side_effect=[10.0, 11.2])):
            request = opener.return_value.open
            request.side_effect = [completion("OK"), completion(json.dumps(RESULT))]
            ok, message, elapsed = backend.test_connection(cfg, "temporary-key")
            self.assertTrue(ok)
            self.assertIn("1.2 秒", message)
            self.assertAlmostEqual(elapsed, 1.2)
            self.assertEqual(backend._optimize_api("prompt", cfg, api_key_override="override-key"),
                             backend.OptimizeResult(**RESULT))
            tested, optimized = (call.args[0] for call in request.call_args_list)
            self.assertEqual(tested.full_url, "https://example.invalid/v1/chat/completions")
            self.assertEqual(tested.get_header("Authorization"), "Bearer temporary-key")
            self.assertEqual(json.loads(tested.data)["max_tokens"], 16)
            self.assertEqual(optimized.get_header("Authorization"), "Bearer override-key")
            self.assertEqual(json.loads(optimized.data)["temperature"], .3)
            self.assertNotIn("max_tokens", json.loads(optimized.data))
            load.assert_not_called()

    def test_connection_failures_redact_keys_and_builtin_test_is_bounded(self):
        key = "secret-from-provider-621"
        with (patch.object(backend, "load_api_key", return_value=key),
              patch.object(backend, "_api_completion", side_effect=RuntimeError(f"密钥无效：{key}")) as complete):
            ok, message, elapsed = backend.test_connection({"provider": "openai_compatible"})
            self.assertFalse(ok)
            self.assertIn("密钥无效", message)
            self.assertNotIn(key, message)
            self.assertGreaterEqual(elapsed, 0)
            self.assertEqual(complete.call_args.args[2], key)
        cfg = dict(backend.DEFAULT_CONFIG)
        with patch.object(backend, "_optimize_agy") as optimize:
            self.assertTrue(backend.test_connection(cfg)[0])
            self.assertEqual(optimize.call_args.args[1], cfg["model"])
            self.assertEqual(optimize.call_args.kwargs["timeout"], 30)
            optimize.side_effect = RuntimeError(f"untrusted CLI error: {key}")
            ok, message, _ = backend.test_connection(cfg)
            self.assertFalse(ok)
            self.assertNotIn(key, message)


class PhaseBGlassTests(unittest.TestCase):
    QUESTIONS = (backend.ClarifyQuestion("theme", "主题", "例如露营"),
                 backend.ClarifyQuestion("reader", "受众"),
                 backend.ClarifyQuestion("angle", "卖点"))
    TARGET = (10, 11)

    def _assert_hits(self, frame, *names):
        scale = glass_ui.dpi_scale(frame.dpi)
        for name in names:
            box = frame.hitboxes[name]
            self.assertEqual(frame.hit_test((box.left + box.right) / 2 * scale,
                                            (box.top + box.bottom) / 2 * scale), name)
        self.assertEqual(frame.image.height, round((frame.panel.bottom + glass_ui.SHADOW) * scale))

    def test_clarify_and_settings_layout_hits_and_password_rendering(self):
        clarify = glass_ui.ClarifyPanel(self.QUESTIONS, "请补充关键信息。")
        frame = clarify.render()
        self.assertEqual(frame.image.width, 396 + 28)
        self.assertEqual(frame.panel.radius, 16)
        self._assert_hits(frame, "close", "field:theme", "field:reader", "field:angle", "skip", "submit")
        clarify.active_field = "angle"
        second = clarify.render()
        self.assertGreater(second.ime_anchor[1], frame.ime_anchor[1])
        self.assertNotEqual(frame.image.tobytes(), second.image.tobytes())

        panel = glass_ui.SettingsPanel(backend.DEFAULT_CONFIG)
        main = panel.render()
        general = ("autostart", "only_in_antigravity", "dock:input", "dock:free", "open_rules")
        self.assertEqual(main.image.width, 404 + 28)
        self.assertEqual(main.image.height, 312 + 28)
        self.assertEqual(panel.fields, ())
        self.assertIsNone(main.ime_anchor)
        self._assert_hits(main, "nav:models", "scene:general", "scene:coding", "scene:writing", *general)
        self.assertNotIn("save_settings", main.hitboxes)
        panel.page = "models"
        builtin = panel.render()
        self.assertEqual(builtin.image.height, 261 + 28)
        self.assertIsNone(builtin.ime_anchor)
        self._assert_hits(builtin, "nav:main", "provider:antigravity", "provider:openai_compatible", "test", "save_settings",
                          *(f"builtin:{slug}" for slug, _ in backend.BUILTIN_MODELS))
        self.assertTrue(set(general).isdisjoint(builtin.hitboxes))
        free = glass_ui.SettingsPanel({**backend.DEFAULT_CONFIG, "only_in_antigravity": True, "dock_to_input": False},
                                      autostart_enabled=True)
        self.assertTrue(panel.dock_to_input)
        self.assertFalse(free.dock_to_input)
        self.assertEqual(panel.settings(), free.settings())
        self.assertEqual(set(panel.settings()), {"provider", "model", "api_base_url"})
        active = free.render()
        for name in general[:-1]:
            region = main.hitboxes[name].rect(1)
            self.assertNotEqual(main.image.crop(region).tobytes(), active.image.crop(region).tobytes())
        self.assertEqual(main.hitboxes["dock:input"], glass_ui.Hitbox(30, 163, 213, 195, 8))
        self.assertEqual(main.hitboxes["dock:free"], glass_ui.Hitbox(219, 163, 402, 195, 8))
        panel.provider = "openai_compatible"
        panel.active_field = "api_key"
        self.assertNotIn("clear_key", panel.render().hitboxes)
        secret = "api-key-not-visible"
        panel.values["api_key"] = secret
        texts = []
        original = glass_ui.ImageDraw.ImageDraw.text

        def record_text(draw, xy, value, *args, **kwargs):
            texts.append(value)
            return original(draw, xy, value, *args, **kwargs)

        with patch.object(glass_ui.ImageDraw.ImageDraw, "text", record_text):
            direct = panel.render(144, True)
        self.assertEqual(direct.image.width, round((404 + 28) * 1.5))
        self.assertEqual(direct.image.height, round((351 + 28) * 1.5))
        self._assert_hits(direct, "field:api_base_url", "field:model", "field:api_key", "clear_key",
                          *(f"preset:{key}" for key, _, _, _ in backend.API_PRESETS))
        self.assertFalse(any(secret in label for label in texts))
        self.assertIn("•" * len(secret), texts)

    def _make_app(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(backend, "CONFIG_DIR", Path(directory)))
        self.enterContext(patch.object(win_bridge, "monitor_work_area",
                                       return_value=(-10000, -10000, -9000, -9000)))
        self.enterContext(patch.object(win_bridge, "post_quit"))
        self.enterContext(patch.object(win_bridge.LayeredWindow, "focus", return_value=True))
        self.enterContext(patch.object(win_bridge.FocusTracker, "restore_foreground"))
        self.enterContext(patch.object(win_bridge, "get_input_target", return_value=self.TARGET))
        self.enterContext(patch.object(autostart, "is_autostart_enabled", return_value=False))
        app = CapsuleApp(backend.DEFAULT_CONFIG.copy())
        self.addCleanup(app.close)
        return app

    @unittest.skipUnless(os.name == "nt", "requires Win32")
    def test_hook_tracks_latest_target_and_moves_in_the_same_callback(self):
        app = self._make_app()
        first = (-9900, -9900, -9100, -9100)
        moved = (-9840, -9860, -9040, -9060)
        with (patch.object(win_bridge, "active_antigravity_hwnd", return_value=10) as active,
              patch.object(win_bridge, "window_rect", return_value=first) as rect,
              patch.object(win_bridge, "is_antigravity_foreground", return_value=True) as foreground,
              patch.object(app.dock_probe, "request") as request):
            app._save_config_field("only_in_antigravity", True)
            callback = app.win_hook._callback
            callback(1, win_bridge.EVENT_SYSTEM_FOREGROUND, 10, 0, 0, 0, 0)
            request.assert_called_once_with(10, first)
            self.assertEqual(app.tracked_hwnd, 10)
            app.dock_rel = (-270, -252)
            app._move_capsule(-9370, -9352)
            rect.return_value = moved
            callback(2, win_bridge.EVENT_OBJECT_LOCATIONCHANGE, 10, 0, 0, 0, 0)
            self.assertEqual((app.center, app.top), (-9310, -9312))
            self.assertFalse(app.dock_top.active(app.dock_top.since))
            callback(2, win_bridge.EVENT_SYSTEM_MOVESIZEEND, 10, 0, 0, 0, 0)
            request.assert_called_with(10, moved)
            callback(2, win_bridge.EVENT_SYSTEM_MINIMIZESTART, 10, 0, 0, 0, 0)
            self.assertFalse(app.window.visible)
            callback(2, win_bridge.EVENT_SYSTEM_MINIMIZEEND, 10, 0, 0, 0, 0)
            self.assertTrue(app.window.visible)
            request.assert_called_with(10, moved)
            active.return_value = 20
            foreground.return_value = False
            callback(1, win_bridge.EVENT_SYSTEM_FOREGROUND, 20, 0, 0, 0, 0)
            self.assertEqual(app.win_hook.tracked_hwnd, 20)
            self.assertIsNone(app.dock_rel)
            self.assertFalse(app.window.visible)

    @unittest.skipUnless(os.name == "nt", "requires Win32")
    def test_hotkey_optimizes_when_capsule_is_visible(self):
        app = self._make_app()
        self.assertTrue(app.window.visible)
        with patch.object(app, "optimize") as optimize:
            app.window.send(win_bridge.WM_HOTKEY, 1)
        optimize.assert_called_once_with()
        self.assertFalse(app.hidden_to_tray)
        self.assertTrue(app.window.visible)

    @unittest.skipUnless(os.name == "nt", "requires Win32")
    def test_tray_close_restore_settings_and_exit(self):
        app = self._make_app()
        with patch.object(app.tray, "notify") as notify:
            app._open_settings()
            panel_window = app.panel_window
            app._mouse_down(app.window, "close")
            app._mouse_up(app.window, "close")
            self.assertTrue(app.hidden_to_tray)
            self.assertFalse(app.window.visible)
            self.assertIsNone(panel_window.hwnd)
            app.window.send(win_bridge.WM_HOTKEY, 1)
            self.assertTrue(app.window.visible)
            app.window.send(win_bridge.WM_TRAY_ICON, 1, win_bridge.WM_LBUTTONUP)
            self.assertTrue(app.hidden_to_tray)
            self.assertFalse(app.window.visible)
            notify.assert_called_once()
        app._save_config_field("only_in_antigravity", True)
        with (patch.object(win_bridge, "is_antigravity_foreground", return_value=False),
              patch.object(win_bridge, "popup_menu", side_effect=[2, 3]) as menu):
            app.window.send(win_bridge.WM_TRAY_ICON, 1, win_bridge.WM_RBUTTONUP)
            self.assertEqual([label for _, label in menu.call_args.args[1]], [
                "显示/隐藏胶囊", "打开设置", "彻底退出",
            ])
            self.assertIsInstance(app.panel, glass_ui.SettingsPanel)
            self.assertTrue(app.panel_window.visible)
            self.assertFalse(app.window.visible)
            app.window.send(win_bridge.WM_TRAY_ICON, 1, win_bridge.WM_RBUTTONUP)
        self.assertIsNone(app.window.hwnd)
        self.assertIsNone(app.win_hook._callback)
        self.assertFalse(app.tray.added)
        self.assertFalse(app.dock_probe._thread.is_alive())

    @unittest.skipUnless(os.name == "nt", "requires Win32")
    def test_popup_placement_uses_available_space_and_reverses_entrance(self):
        app = self._make_app()
        monitor = (-1500, -600, -500, 400)
        for dpi in (96, 144):
            scale = glass_ui.dpi_scale(dpi)
            pad, gap = round(14 * scale), round(10 * scale)
            app.frame = glass_ui.render_capsule(dpi)
            frames = [glass_ui.SettingsPanel(app.config).render(dpi), glass_ui.BookmarkPanel([]).render(dpi),
                      glass_ui.ClarifyPanel(self.QUESTIONS, "").render(dpi),
                      glass_ui.ToastBubble("验证弹窗").render(dpi)]
            for frame in frames:
                popup = Mock()
                height = frame.image.height - 2 * pad
                capsule_height = app.frame.image.height - 2 * pad
                with patch.object(win_bridge, "monitor_work_area", return_value=monitor):
                    for top, expected, direction in ((200, 200 - height - gap, 1),
                                                     (-595, -595 + capsule_height + gap, -1)):
                        app.window.position = (-1100, top - pad)
                        for progress in (.5, 1):
                            app._present_popup(popup, frame, progress, 1)
                            _, x, y, _ = popup.present.call_args.args
                            self.assertEqual(y + pad, expected + direction * round(6 * scale * (1 - progress)))
                            self.assertGreaterEqual(x + pad, monitor[0])
                            self.assertGreaterEqual(y + pad, monitor[1])
                            self.assertLessEqual(y + pad + height, monitor[3])

    @unittest.skipUnless(os.name == "nt", "requires Win32")
    def test_scene_navigation_and_successful_history_actions(self):
        app = self._make_app()
        app._open_settings()
        app._panel_click("scene:coding")
        self.assertEqual(backend.load_config()["prompt_scene"], "coding")
        self.assertEqual(app.panel.prompt_scene, "coding")
        self.assertIn("编程", app.panel.status)
        self.assertIsNone(app.panel.active_field)
        app._panel_click("nav:models")
        app._panel_click("provider:openai_compatible")
        self.assertEqual(app.panel.active_field, "api_base_url")
        app._panel_click("nav:main")
        self.assertFalse(app.panel.fields)
        self.assertIsNone(app.panel.active_field)
        app.panel_window.send(win_bridge.WM_CHAR, ord("X"))
        self.assertEqual(app.panel.values["api_base_url"], "")
        app._close_panel()

        with patch.object(win_bridge, "replace_input_box_text") as replace:
            app._fill_optimized(self.TARGET, "初稿", "改写结果", "改动说明", "detailed")
            replace.assert_called_once_with("改写结果", target=self.TARGET)
        item, = bookmarks.load_history()
        self.assertEqual((item.original, item.optimized, item.style_mode, item.prompt_scene),
                         ("初稿", "改写结果", "detailed", "coding"))
        app._toggle_panel()
        app._panel_click("tab:history")
        frame = app.panel.render(144, True)
        self.assertIsNone(frame.ime_anchor)
        self.assertNotIn("search", frame.hitboxes)
        self._assert_hits(frame, "tab:bookmarks", "tab:history", f"hsave:{item.id}",
                          f"hcopy:{item.id}", f"hdel:{item.id}")
        self.assertEqual(frame.hit_test(60 * 1.5, 114 * 1.5), f"hist:{item.id}")
        with patch.object(win_bridge, "set_clipboard_text") as copy:
            app._panel_click(f"hcopy:{item.id}")
            copy.assert_called_once_with("改写结果")
        app._panel_click(f"hsave:{item.id}")
        self.assertIn(("改写结果", "detailed"), [(saved.content, saved.style_mode) for saved in app.panel.items])
        more = bookmarks.add_history("其他", "其他改写结果")
        app._panel_click("tab:bookmarks")
        self.assertEqual(app.panel.render().hitboxes["search"], glass_ui.BookmarkPanel.SEARCH)
        app._panel_click("tab:history")
        app._panel_click(f"hdel:{more.id}")
        self.assertEqual(bookmarks.load_history(), [item])
        with (patch.object(win_bridge, "restore_input_target"),
              patch.object(win_bridge, "capture_input_box_text", return_value="当前草稿"),
              patch.object(win_bridge, "replace_input_box_text") as replace):
            app._panel_click(f"hist:{item.id}")
            replace.assert_called_once_with("改写结果", target=self.TARGET)
        self.assertIsNone(app.panel)
        self.assertEqual(app.undo.original_text, "当前草稿")
        self.assertEqual(bookmarks.load_history(), [item])

    @unittest.skipUnless(os.name == "nt", "requires Win32")
    def test_unchanged_rewrite_shows_notice_without_replacing_input_or_saving_history(self):
        app = self._make_app()
        original = "好的，继续"
        result = backend.OptimizeResult(original, "- 无需优化：这是一条简短确认。", "rewrite")
        for draft in (original, f" {original}\n"):
            with (self.subTest(draft=draft),
                  patch.object(backend, "optimize_text", return_value=result) as optimize,
                  patch.object(win_bridge, "post_message"),
                  patch.object(win_bridge, "replace_input_box_text") as replace):
                app.pending = self.TARGET, draft, "concise"
                app._request_model(draft, app.window.hwnd)
                app._finish_optimize(app.results.get_nowait())

                optimize.assert_called_once_with(draft)
                replace.assert_not_called()
                self.assertEqual(bookmarks.load_history(), [])
                self.assertFalse(app.undo.can_undo)
                self.assertEqual(app.toast.title, "无需优化")
                self.assertEqual(app.toast.text, result.explanation)

    @unittest.skipUnless(os.name == "nt", "requires Win32")
    def test_clarify_native_tab_paste_ime_submit_and_skip(self):
        app = self._make_app()
        result = backend.OptimizeResult("请写一篇小红书文案。", "说明", "clarify", self.QUESTIONS)
        with (patch.object(win_bridge, "restore_input_target") as restore,
              patch.object(win_bridge, "replace_input_box_text") as replace):
            app.pending = self.TARGET, "原文", "detailed"
            app._finish_optimize(result)
            window = app.panel_window
            first = window.ime_anchor
            anchors = []

            def candidate(context, pointer):
                point = pointer._obj.point
                anchors.append((point.x, point.y))
                return True

            with (patch.object(win_bridge, "_ime_context", return_value=5),
                  patch.object(win_bridge, "_ime_composition"),
                  patch.object(win_bridge, "_ime_candidate", side_effect=candidate),
                  patch.object(win_bridge, "_ime_release"),
                  patch.object(win_bridge, "key_down", return_value=False)):
                window.send(win_bridge.WM_IME_STARTCOMPOSITION)
                window.send(win_bridge.WM_KEYDOWN, win_bridge.VK_TAB)
                window.send(win_bridge.WM_IME_STARTCOMPOSITION)
            self.assertEqual(app.panel.active_field, "reader")
            self.assertGreater(window.ime_anchor[1], first[1])
            self.assertEqual(anchors[0], first)
            self.assertEqual(anchors[-1], window.ime_anchor)
            with patch.object(win_bridge, "key_down", side_effect=lambda key: key == win_bridge.VK_SHIFT):
                window.send(win_bridge.WM_KEYDOWN, win_bridge.VK_TAB)
            self.assertEqual(window.ime_anchor, first)
            self.assertEqual(app.panel.active_field, "theme")
            with (patch.object(win_bridge, "get_clipboard_text", return_value="周末\r\n露营\x01"),
                  patch.object(win_bridge, "key_down", side_effect=lambda key: key == win_bridge.VK_CONTROL)):
                window.send(win_bridge.WM_KEYDOWN, ord("V"))
            window.send(win_bridge.WM_CHAR, ord("呀"))
            window.send(win_bridge.WM_CHAR, 8)
            self.assertEqual(app.panel.values["theme"], "周末 露营")
            window.send(win_bridge.WM_KEYDOWN, win_bridge.VK_RETURN)
            expected = result.optimized_prompt + "\n\n【补充关键信息】\n- 主题：周末 露营"
            self.assertIsNone(window.hwnd)
            restore.assert_called_once_with(self.TARGET)
            replace.assert_called_once_with(expected, target=self.TARGET)
            self.assertEqual((app.undo.original_text, app.toast_template), ("原文", (expected, "detailed")))

            app.pending = self.TARGET, "原文", "concise"
            app._finish_optimize(result)
            self.assertIsNone(app.toast)
            app.panel.values["theme"] = "忽略此答案"
            app._panel_click("skip")
            replace.assert_called_with(result.optimized_prompt, target=self.TARGET)

    @unittest.skipUnless(os.name == "nt", "requires Win32")
    def test_settings_capsule_button_toggles_and_switches_panels(self):
        app = self._make_app()

        def click_settings():
            app._mouse_down(app.window, "settings")
            app._mouse_up(app.window, "settings")

        click_settings()
        self.assertIsInstance(app.panel, glass_ui.SettingsPanel)
        app.panel_focused = True
        with patch.object(win_bridge, "restore_input_target") as restore:
            click_settings()
        self.assertIsNone(app.panel)
        restore.assert_called_once_with(self.TARGET)

        app._toggle_panel()
        self.assertIsInstance(app.panel, glass_ui.BookmarkPanel)
        bookmark_window = app.panel_window
        click_settings()
        self.assertIsNone(bookmark_window.hwnd)
        self.assertIsInstance(app.panel, glass_ui.SettingsPanel)

        click_settings()
        self.assertIsNone(app.panel)

        app.pending = self.TARGET, "原文", "concise"
        with patch.object(app, "_open_settings") as open_settings:
            click_settings()
        open_settings.assert_not_called()
        self.assertIsNone(app.panel)

    @unittest.skipUnless(os.name == "nt", "requires Win32")
    def test_settings_native_async_save_clear_and_panel_switch(self):
        app = self._make_app()
        app._toggle_panel()
        bookmark_window = app.panel_window
        app._mouse_down(app.window, "settings")
        app._mouse_up(app.window, "settings")
        self.assertIsNone(bookmark_window.hwnd)
        self.assertIsInstance(app.panel, glass_ui.SettingsPanel)
        self.assertEqual(app.panel.page, "main")
        app.panel_hover = "nav:models"
        app._panel_click("nav:models")
        self.assertEqual(app.panel.page, "models")
        self.assertIsNone(app.panel_hover)
        app._panel_click("builtin:gemini-4-carbon-low")
        app._panel_click("save_settings")
        self.assertEqual(backend.load_config()["model"], "gemini-4-carbon-low")
        app._panel_click("provider:openai_compatible")
        app._panel_click("preset:deepseek")
        self.assertEqual(app.panel.settings(), {"provider": "openai_compatible", "model": "deepseek-chat",
                                               "api_base_url": "https://api.deepseek.com"})
        app._panel_click("field:api_key")
        window = app.panel_window
        with (patch.object(win_bridge, "get_clipboard_text", return_value="phase-b-key"),
              patch.object(win_bridge, "key_down", return_value=True)):
            window.send(win_bridge.WM_KEYDOWN, ord("V"))
        posted = threading.Event()
        unblock = threading.Event()

        def connection(config, key):
            unblock.wait(5)
            return True, "直连 API 畅通（耗时 1.2 秒）", 1.2

        with (patch.object(backend, "test_connection", side_effect=connection) as test,
              patch.object(win_bridge, "post_message", side_effect=lambda *args: posted.set()) as post):
            try:
                app._panel_click("test")
                app._panel_click("test")
                self.assertTrue(app.panel.testing)
            finally:
                unblock.set()
            self.assertTrue(posted.wait(5))
            post.assert_called_once_with(app.window.hwnd, win_bridge.WM_TEST_RESULT)
            app.window.send(win_bridge.WM_TEST_RESULT)
            test.assert_called_once_with(app.panel.settings(), "phase-b-key")
        self.assertFalse(app.panel.testing)
        self.assertIn("1.2 秒", app.panel.status)

        with patch.object(backend, "_dpapi", side_effect=RuntimeError("DPAPI failure")):
            app._panel_click("save_settings")
        self.assertEqual(backend.load_config()["provider"], "antigravity")
        self.assertFalse(backend.has_api_key())
        self.assertIn("无法保存", app.panel.status)

        with patch.object(backend, "_dpapi", return_value=b"test-encrypted-blob") as encrypt:
            window.send(win_bridge.WM_KEYDOWN, win_bridge.VK_RETURN)
            encrypt.assert_called_once_with(b"phase-b-key", protect=True)
        self.assertEqual(app.config["model"], "deepseek-chat")
        self.assertTrue(backend.has_api_key())
        self.assertNotIn("phase-b-key", (backend.CONFIG_DIR / "config.json").read_text(encoding="utf-8"))
        app._panel_click("clear_key")
        self.assertTrue(backend.has_api_key())
        app._panel_click("save_settings")
        self.assertFalse(backend.has_api_key())
        window.send(win_bridge.WM_KEYDOWN, win_bridge.VK_ESCAPE)
        self.assertIsNone(app.panel)

    @unittest.skipUnless(os.name == "nt", "requires Win32")
    def test_settings_autostart_toggle_and_error(self):
        app = self._make_app()
        app._open_settings()
        panel = app.panel
        self.assertFalse(panel.autostart_enabled)
        with patch.object(autostart, "toggle_autostart", return_value=True) as toggle:
            app._panel_click("autostart")
        toggle.assert_called_once_with()
        self.assertTrue(panel.autostart_enabled)
        self.assertFalse(panel.status_failed)
        self.assertEqual(panel.status, "已开启开机自动启动。")
        with patch.object(autostart, "toggle_autostart", side_effect=OSError):
            app._panel_click("autostart")
        self.assertTrue(panel.autostart_enabled)
        self.assertTrue(panel.status_failed)
        self.assertIn("无法更改", panel.status)

    @unittest.skipUnless(os.name == "nt", "requires Win32")
    def test_settings_visibility_toggle_persists_through_model_save(self):
        app = self._make_app()
        app._open_settings()
        with patch.object(win_bridge, "is_antigravity_foreground", return_value=True) as foreground:
            app._panel_click("only_in_antigravity")
            foreground.assert_called()
            self.assertTrue(app.follow)
            self.assertTrue(app.panel.only_in_antigravity)
            self.assertFalse(app.panel.status_failed)
            self.assertTrue(backend.load_config()["only_in_antigravity"])
            app._panel_click("nav:models")
            app._panel_click("builtin:gemini-4-carbon-low")
            app._panel_click("save_settings")
            app._panel_click("nav:main")
            self.assertTrue(backend.load_config()["only_in_antigravity"])
            with patch.object(backend, "save_config", side_effect=RuntimeError):
                app._panel_click("only_in_antigravity")
            self.assertTrue(app.panel.status_failed)
            self.assertTrue(app.panel.only_in_antigravity)
            self.assertTrue(app.follow)
            app._panel_click("only_in_antigravity")
            self.assertFalse(app.panel.status_failed)
            self.assertFalse(app.panel.only_in_antigravity)
            self.assertFalse(app.follow)
            self.assertFalse(backend.load_config()["only_in_antigravity"])

    @unittest.skipUnless(os.name == "nt", "requires Win32")
    def test_docked_drag_shows_notice_and_preserves_position(self):
        app = self._make_app()
        original = app.center, app.top
        with (patch.object(app, "_notice") as notice,
              patch.object(app.window, "capture_mouse") as capture):
            app._mouse_down(app.window, "drag")
            app._mouse_move(app.window, "drag")
            app._mouse_up(app.window, "drag")
        self.assertIsNone(app.drag)
        self.assertEqual((app.center, app.top), original)
        self.assertIsNone(backend.load_config()["window_pos"])
        capture.assert_not_called()
        notice.assert_called_once_with(
            "当前为「吸附输入框」模式，如需手动拖动请在「设置」中切换为「自由移动」。", timeout=2800,
        )

    @unittest.skipUnless(os.name == "nt", "requires Win32")
    def test_settings_dock_mode_saves_position_and_requests_immediate_probe(self):
        app = self._make_app()
        app._open_settings()
        panel = app.panel
        window = (-10000, -10000, -9000, -9000)
        with (patch.object(win_bridge, "active_antigravity_hwnd", return_value=10),
              patch.object(win_bridge, "window_rect", return_value=window),
              patch.object(app.dock_probe, "request") as request,
              patch.object(app.window, "capture_mouse"),
              patch.object(win_bridge, "cursor_position", return_value=(app.center, app.top))):
            app._poll()
            request.assert_not_called()
            app._move_capsule(app.center + 50, app.top - 150)
            app._tick(app.dock_top.since + .05)
            current = app.center, app.top
            app._panel_click("dock:free")
            config = backend.load_config()
            self.assertFalse(config["dock_to_input"])
            width = round(glass_ui.CAPSULE_WIDTH * glass_ui.dpi_scale(app.frame.dpi))
            self.assertEqual(config["window_pos"], [current[0] - width // 2, current[1]])
            app._tick(app.dock_top.since + .2)
            self.assertEqual((app.center, app.top), current)
            self.assertIs(app.panel, panel)
            self.assertFalse(panel.dock_to_input)
            self.assertFalse(panel.status_failed)
            self.assertIn("自由移动", panel.status)
            app._mouse_down(app.window, "drag")
            self.assertIsNotNone(app.drag)
            app._cancel_press()
            app._panel_click("dock:input")
            self.assertTrue(backend.load_config()["dock_to_input"])
            self.assertEqual(backend.load_config()["window_pos"], config["window_pos"])
            self.assertTrue(panel.dock_to_input)
            self.assertFalse(panel.status_failed)
            self.assertIn("已开启自动吸附", panel.status)
            self.assertEqual((app.dock_center.target, app.dock_top.target), current)
            request.assert_called_once_with(10, window)

    @unittest.skipUnless(os.name == "nt", "requires Win32")
    def test_dock_result_animates_and_falls_back_to_window_offset(self):
        app = self._make_app()
        first = (-9900, -9900, -9100, -9100)
        shifted = (-9850, -9880, -9050, -9080)
        composer = (-9570, -9300, -9170, -9220)
        with (patch.object(win_bridge, "active_antigravity_hwnd", return_value=10) as foreground,
              patch.object(win_bridge, "window_rect", return_value=first) as rect,
              patch.object(win_bridge, "window_dpi", return_value=96),
              patch.object(app.dock_probe, "pop_result", return_value=(10, first, composer)) as result):
            original = app.center, app.top
            app.window.send(win_bridge.WM_DOCK_RESULT)
            self.assertEqual((app.center, app.top), original)
            self.assertEqual((app.dock_center.target, app.dock_top.target), (-9370, -9352))
            self.assertEqual(app.dock_rel, (-270, -252))
            app._tick(app.dock_top.since + .03)
            self.assertTrue(app.animating)
            self.assertLess(original[0], app.center)
            self.assertLess(app.center, app.dock_center.target)
            app._tick(app.dock_top.since + .12)
            self.assertEqual((app.center, app.top), (-9370, -9352))

            rect.return_value = shifted
            result.return_value = (10, shifted, None)
            app.window.send(win_bridge.WM_DOCK_RESULT)
            app._tick(app.dock_top.since + .12)
            self.assertEqual((app.center, app.top), (-9320, -9332))
            self.assertEqual(app.dock_rel, (-270, -252))

            offscreen = (-9280, -9700, -8600, -8940)
            rect.return_value = offscreen
            result.return_value = (10, offscreen, None)
            foreground.return_value = 20
            app.window.send(win_bridge.WM_DOCK_RESULT)
            self.assertEqual((app.dock_center.target, app.dock_top.target), (-9320, -9332))
            foreground.return_value = 10
            app.window.send(win_bridge.WM_DOCK_RESULT)
            self.assertEqual((app.dock_center.target, app.dock_top.target), (-9141, -9192))

    @unittest.skipUnless(os.name == "nt", "requires Win32")
    def test_offscreen_dock_probe_and_capsule_close_without_handle_leaks(self):
        target = (-9900, -9900, -9100, -9100)
        composer = (-9570, -9300, -9170, -9220)

        def exercise():
            app = CapsuleApp(backend.DEFAULT_CONFIG.copy())
            probe = app.dock_probe
            results = []
            finish = app._finish_dock_probe

            def finish_and_close():
                finish()
                results.append(app.dock_rel)
                app.close()

            watchdog = threading.Timer(2, win_bridge.post_message, (app.window.hwnd, win_bridge.WM_CLOSE))
            watchdog.start()
            try:
                with patch.object(app, "_finish_dock_probe", side_effect=finish_and_close):
                    app._request_dock_sync()
                    win_bridge.message_loop()
                self.assertEqual(results, [(-270, -252)])
                self.assertFalse(probe._thread.is_alive())
                self.assertIsNone(app.window.hwnd)
            finally:
                watchdog.cancel()
                watchdog.join()
                app.close()

        with (patch.object(win_bridge, "monitor_work_area", return_value=(-10000, -10000, -9000, -9000)),
              patch.object(win_bridge, "active_antigravity_hwnd", return_value=10),
              patch.object(win_bridge, "window_rect", return_value=target),
              patch.object(win_bridge, "window_dpi", return_value=96),
              patch.object(win_bridge, "_find_input_rect", return_value=composer)):
            exercise()  # Warm the native window and COM libraries before counting handles.
            baseline = win32_handle_counts()
            for _ in range(3):
                exercise()
            self.assertEqual(win32_handle_counts(), baseline)

    @unittest.skipUnless(os.name == "nt", "requires Win32")
    def test_settings_open_rules_keeps_panel_open(self):
        app = self._make_app()
        app._open_settings()
        panel = app.panel
        rules = backend.ensure_rules_file()
        with patch.object(os, "startfile") as startfile:
            app._panel_click("open_rules")
        startfile.assert_called_once_with(str(rules), "open")
        self.assertIs(app.panel, panel)
        self.assertFalse(panel.status_failed)
        self.assertIn("已打开", panel.status)
        with patch.object(os, "startfile", side_effect=OSError):
            app._panel_click("open_rules")
        self.assertIs(app.panel, panel)
        self.assertTrue(panel.status_failed)
        self.assertEqual(panel.status, "无法打开 prompt_rules.md，请用记事本打开该文件。")

    @unittest.skipUnless(os.name == "nt", "requires Win32")
    def test_capsule_right_button_release_has_no_menu(self):
        app = self._make_app()
        self.assertFalse(hasattr(CapsuleApp, "_context_menu"))
        self.assertFalse(hasattr(win_bridge.LayeredWindow, "menu"))
        toast = app.toast
        self.assertEqual(app.window.send(0x0205), 0)
        self.assertIsNone(app.panel)
        self.assertIs(app.toast, toast)

    @unittest.skipUnless(os.name == "nt", "requires Win32")
    def test_offscreen_phase_b_panels_update_without_handle_leaks(self):
        win_bridge.enable_dpi_awareness()
        clarify = glass_ui.ClarifyPanel(self.QUESTIONS, "请填写或跳过。")
        settings = glass_ui.SettingsPanel(backend.DEFAULT_CONFIG)
        history = [bookmarks.HistoryItem(str(i), f"原文 {i}", f"改写 {i}") for i in range(5)]
        templates = glass_ui.BookmarkPanel(bookmarks.load_bookmarks(), history)
        frames = []
        for dpi in (96, 144):
            for dark in (False, True):
                for field in clarify.fields:
                    clarify.active_field = field
                    frames.append(clarify.render(dpi, dark))
                for tab in ("bookmarks", "history"):
                    templates.tab = tab
                    frames.append(templates.render(dpi, dark))
                settings.page = "main"
                for enabled in (False, True):
                    settings.autostart_enabled = settings.only_in_antigravity = enabled
                    frames.append(settings.render(dpi, dark))
                settings.page = "models"
                settings.active_field = "api_key"
                settings.values["api_key"] = "masked-key"
                for provider in ("antigravity", "openai_compatible"):
                    settings.provider = provider
                    frames.append(settings.render(dpi, dark))

        def exercise():
            window = win_bridge.LayeredWindow("Offscreen Phase B smoke", activatable=True)
            try:
                self.assertEqual(window.send(win_bridge.WM_MOUSEACTIVATE), win_bridge.MA_ACTIVATE)
                for frame in frames:
                    window.set_ime_anchor(*(frame.ime_anchor or ()))
                    self.assertTrue(window.present(frame.image, -10000, -10000, 127))
                    self.assertTrue(window.present(frame.image, -10000, -10000, 255))
            finally:
                window.close()

        exercise()
        baseline = win32_handle_counts()
        for _ in range(3):
            exercise()
        self.assertEqual(win32_handle_counts(), baseline)
        print(f"\nPhase B offscreen layered smoke: {len(frames)} frames, GDI/USER/kernel handles {baseline}")
