import ctypes
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from ctypes import wintypes
from pathlib import Path
from unittest.mock import patch

from PIL import Image

from prompt_capsule import autostart, backend, glass_ui, win_bridge
from prompt_capsule.app import CapsuleApp, Motion
from prompt_capsule.win_bridge import UndoBuffer


RESULT = {
    "optimized_prompt": "请拟写小红书文案。待补充：主题、目标读者。",
    "explanation": "补充了文案任务结构。主题和读者需要你确认。",
    "action_type": "clarify",
}


def agy_output(**values):
    return json.dumps(values, ensure_ascii=False).encode("utf-8")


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
                       "concise", "detailed"):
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
            cfg["window_pos"] = [123, 456]
            backend.save_config(cfg)
            self.assertEqual(backend.load_config(), cfg)

    def test_legacy_config_defaults_to_global_visibility(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(backend, "CONFIG_DIR", Path(directory)):
            (Path(directory) / "config.json").write_text('{"window_pos": [-50, 20]}', encoding="utf-8")
            cfg = backend.load_config()
            self.assertFalse(cfg["only_in_antigravity"])
            self.assertEqual(cfg["window_pos"], [-50, 20])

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
            self.assertEqual(result, backend.OptimizeResult(**RESULT))
            self.assertEqual(json.loads(schema.read_text(encoding="utf-8")), backend.SCHEMA)
            command = run.call_args.args[0]
            self.assertEqual(command[:-1], [
                str(installed), "--model", "gemini-3.8-flash-low", "--output-format", "json",
                "--json-schema", str(schema), "--disable-slash-commands", "--print-timeout", "60s",
            ])
            self.assertTrue(command[-1].startswith("-p="))
            self.assertIn("当前档位：concise", command[-1])
            self.assertTrue(command[-1].endswith("【用户原始输入】\n帮我写个小红书文案"))
            self.assertEqual(run.call_args.kwargs, {
                "stdin": subprocess.DEVNULL, "capture_output": True, "cwd": str(isolated),
                "timeout": 70, "creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0),
            })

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
                "text", "muted", "star", "close_hover", "close_ink", "divider", "ambient", "contact"}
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
                    self.assertEqual(frame.image.size, (round(274 * scale), round(68 * scale)))
                    self.assertEqual(frame.image.mode, "RGBA")
                    self.assertLess(frame.image.getpixel((0, 0))[3], 12)
                    for x, region in ((29, "drag"), (90, "optimize"), (187, "undo"), (242, "close")):
                        self.assertEqual(frame.hit_test(x * scale, 34 * scale), region)
                    self.assertIsNone(frame.hit_test(14 * scale, 14 * scale))
        collapsed = glass_ui.render_capsule()
        partial = glass_ui.render_capsule(undo_progress=.5)
        self.assertNotIn("undo", collapsed.hitboxes)
        self.assertEqual(collapsed.image.size, (208, 68))
        self.assertEqual(partial.image.width - collapsed.image.width, 33)
        self.assertEqual(partial.hit_test(180, 34), "undo")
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

        def resources():
            count = wintypes.DWORD()
            self.assertTrue(process_handles(process(), ctypes.byref(count)))
            return gui_resources(process(), 0), gui_resources(process(), 1), count.value

        win_bridge.enable_dpi_awareness()
        frames = [glass_ui.render_capsule(dpi, dark, undo_progress=undo, optimizing_phase=phase)
                  for dpi in (96, 144) for dark in (False, True)
                  for undo, phase in ((0, None), (0, .4), (.5, .6), (1, None))]
        frames.append(glass_ui.ToastBubble("改动说明", copy_text="编辑后的内容").render(96, True))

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

        exercise()  # Warm the Win32 class and first-use GDI paths before measuring resources.
        baseline = resources()
        for _ in range(3):
            exercise()
        self.assertEqual(resources(), baseline)
        print(f"\nOffscreen layered smoke: {len(frames)} frames, GDI/USER/kernel handles {baseline}")

    @unittest.skipUnless(os.name == "nt", "requires Win32")
    def test_follow_switch_fades_and_keeps_undo_center(self):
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
                original_center = app.window.position[0] + app.frame.image.width // 2
                app.undo_motion.go(1, 220, app.visibility.since)
                app._tick(app.visibility.since + .25)
                self.assertEqual(app.window.position[0] + app.frame.image.width // 2, original_center)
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
