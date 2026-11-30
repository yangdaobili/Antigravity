"""Windows 窗口、剪贴板与前台输入框交互。"""

import ctypes
import os
import time
from ctypes import wintypes


_PTR = ctypes.c_size_t
_LONG_PTR = ctypes.c_ssize_t
_USER32 = ctypes.WinDLL("user32", use_last_error=True) if os.name == "nt" else None
_KERNEL32 = ctypes.WinDLL("kernel32", use_last_error=True) if os.name == "nt" else None
_CF_UNICODETEXT = 13
_VK_CONTROL = 0x11
_VK_SHIFT = 0x10
_VK_MENU = 0x12


class _KeyboardInput(ctypes.Structure):
    _fields_ = [
        ("wVk", wintypes.WORD), ("wScan", wintypes.WORD), ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD), ("dwExtraInfo", _PTR),
    ]


class _MouseInput(ctypes.Structure):
    _fields_ = [
        ("dx", wintypes.LONG), ("dy", wintypes.LONG), ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD), ("time", wintypes.DWORD), ("dwExtraInfo", _PTR),
    ]


class _InputValue(ctypes.Union):
    _fields_ = [("ki", _KeyboardInput), ("mi", _MouseInput)]


class _Input(ctypes.Structure):
    _fields_ = [("type", wintypes.DWORD), ("value", _InputValue)]


class _GuiThreadInfo(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD), ("flags", wintypes.DWORD),
        ("hwndActive", wintypes.HWND), ("hwndFocus", wintypes.HWND),
        ("hwndCapture", wintypes.HWND), ("hwndMenuOwner", wintypes.HWND),
        ("hwndMoveSize", wintypes.HWND), ("hwndCaret", wintypes.HWND),
        ("rcCaret", wintypes.RECT),
    ]


def _bind(dll, name, result, *arguments):
    function = getattr(dll, name)
    function.restype = result
    function.argtypes = arguments
    return function


if _USER32 is not None:
    _HWND = wintypes.HWND
    _BOOL = wintypes.BOOL
    _UINT = wintypes.UINT
    _HANDLE = wintypes.HANDLE
    _foreground = _bind(_USER32, "GetForegroundWindow", _HWND)
    _set_foreground = _bind(_USER32, "SetForegroundWindow", _BOOL, _HWND)
    _window_thread = _bind(
        _USER32, "GetWindowThreadProcessId", wintypes.DWORD, _HWND, ctypes.POINTER(wintypes.DWORD)
    )
    _gui_thread_info = _bind(
        _USER32, "GetGUIThreadInfo", _BOOL, wintypes.DWORD, ctypes.POINTER(_GuiThreadInfo)
    )
    _open_clipboard = _bind(_USER32, "OpenClipboard", _BOOL, _HWND)
    _close_clipboard = _bind(_USER32, "CloseClipboard", _BOOL)
    _empty_clipboard = _bind(_USER32, "EmptyClipboard", _BOOL)
    _clipboard_available = _bind(_USER32, "IsClipboardFormatAvailable", _BOOL, _UINT)
    _get_clipboard = _bind(_USER32, "GetClipboardData", _HANDLE, _UINT)
    _set_clipboard = _bind(_USER32, "SetClipboardData", _HANDLE, _UINT, _HANDLE)
    _active_window = _bind(_USER32, "GetActiveWindow", _HWND)
    _create_window = _bind(
        _USER32, "CreateWindowExW", _HWND, wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR,
        wintypes.DWORD, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        _HWND, wintypes.HMENU, wintypes.HINSTANCE, ctypes.c_void_p,
    )
    _destroy_window = _bind(_USER32, "DestroyWindow", _BOOL, _HWND)
    _global_alloc = _bind(_KERNEL32, "GlobalAlloc", _HANDLE, _UINT, _PTR)
    _global_free = _bind(_KERNEL32, "GlobalFree", _HANDLE, _HANDLE)
    _global_lock = _bind(_KERNEL32, "GlobalLock", ctypes.c_void_p, _HANDLE)
    _global_unlock = _bind(_KERNEL32, "GlobalUnlock", _BOOL, _HANDLE)
    _global_size = _bind(_KERNEL32, "GlobalSize", _PTR, _HANDLE)
    _key_state = _bind(_USER32, "GetAsyncKeyState", ctypes.c_short, ctypes.c_int)
    _send_input = _bind(_USER32, "SendInput", _UINT, _UINT, ctypes.POINTER(_Input), ctypes.c_int)

_clipboard_owner = None


def enable_dpi_awareness() -> None:
    per_monitor = getattr(_USER32, "SetProcessDpiAwarenessContext", None)
    if per_monitor is not None:
        per_monitor.argtypes = [ctypes.c_void_p]
        per_monitor.restype = wintypes.BOOL
        if per_monitor(-4):
            return
    _USER32.SetProcessDPIAware()


def is_system_dark_mode() -> bool:
    try:
        import winreg

        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize"
        ) as key:
            return winreg.QueryValueEx(key, "AppsUseLightTheme")[0] == 0
    except (ImportError, OSError):
        return False


def set_clipboard_owner(hwnd: int | None) -> None:
    global _clipboard_owner
    _clipboard_owner = hwnd


def _window_pid(hwnd: int) -> int:
    pid = wintypes.DWORD()
    _window_thread(hwnd, ctypes.byref(pid))
    return pid.value


def get_input_target() -> tuple[int, int | None] | None:
    hwnd = _foreground()
    if not hwnd:
        return None
    info = _GuiThreadInfo(cbSize=ctypes.sizeof(_GuiThreadInfo))
    thread_id = _window_thread(hwnd, None)
    focused = info.hwndFocus if thread_id and _gui_thread_info(thread_id, ctypes.byref(info)) else None
    return hwnd, focused


class FocusTracker:
    def __init__(self) -> None:
        self.last_hwnd: int | None = None

    def record_foreground(self, own_pid: int) -> None:
        hwnd = _foreground()
        if hwnd and _window_pid(hwnd) != own_pid:
            self.last_hwnd = hwnd

    def restore_foreground(self, own_pid: int) -> None:
        hwnd = _foreground()
        if hwnd and _window_pid(hwnd) != own_pid:
            return
        if self.last_hwnd:
            _set_foreground(self.last_hwnd)
            time.sleep(0.060)
            if _foreground() == self.last_hwnd:
                return
        raise RuntimeError("请先点击要改写的输入框，再试一次。")


def _open_text_clipboard(owner=None) -> None:
    for attempt in range(10):
        if _open_clipboard(owner):
            return
        if attempt < 9:
            time.sleep(0.020)
    raise RuntimeError("剪贴板暂时被占用，请重试。")


def get_clipboard_text() -> str | None:
    _open_text_clipboard()
    try:
        if not _clipboard_available(_CF_UNICODETEXT):
            return None
        handle = _get_clipboard(_CF_UNICODETEXT)
        pointer = _global_lock(handle) if handle else None
        if not pointer:
            raise RuntimeError("无法读取剪贴板文字。")
        try:
            data = ctypes.string_at(pointer, _global_size(handle))
            return data.decode("utf-16-le", errors="surrogatepass").split("\0", 1)[0]
        finally:
            _global_unlock(handle)
    finally:
        _close_clipboard()


def set_clipboard_text(text: str | None) -> None:
    handle = None
    temporary_owner = None
    if text is not None:
        data = (text + "\0").encode("utf-16-le", errors="surrogatepass")
        handle = _global_alloc(0x0002, len(data))
        if not handle:
            raise RuntimeError("无法为剪贴板分配内存。")
    try:
        owner = None
        if handle:
            owner = _clipboard_owner or _active_window()
            if not owner:
                temporary_owner = _create_window(0, "STATIC", None, 0, 0, 0, 0, 0, -3, None, None, None)
                if not temporary_owner:
                    raise RuntimeError("无法创建剪贴板窗口。")
                owner = temporary_owner
            pointer = _global_lock(handle)
            if not pointer:
                raise RuntimeError("无法写入剪贴板文字。")
            try:
                ctypes.memmove(pointer, data, len(data))
            finally:
                _global_unlock(handle)
        _open_text_clipboard(owner)
        try:
            if not _empty_clipboard():
                raise RuntimeError("无法清空剪贴板。")
            if handle:
                if not _set_clipboard(_CF_UNICODETEXT, handle):
                    raise RuntimeError("无法写入剪贴板文字。")
                handle = None
        finally:
            _close_clipboard()
    finally:
        if handle:
            _global_free(handle)
        if temporary_owner:
            _destroy_window(temporary_owner)


def _wait_for_modifiers() -> None:
    deadline = time.monotonic() + 0.400
    while any(_key_state(key) & 0x8000 for key in (_VK_MENU, _VK_SHIFT, _VK_CONTROL)):
        if time.monotonic() >= deadline:
            raise RuntimeError("请松开 Alt、Shift 或 Ctrl 后重试。")
        time.sleep(0.010)


def _send_ctrl(key: str, target: tuple[int, int | None]) -> None:
    if get_input_target() != target:
        raise RuntimeError("输入焦点已变动，请回到输入框后重试。")
    events = (_Input * 4)(
        _Input(1, _InputValue(ki=_KeyboardInput(_VK_CONTROL, 0, 0, 0, 0))),
        _Input(1, _InputValue(ki=_KeyboardInput(ord(key), 0, 0, 0, 0))),
        _Input(1, _InputValue(ki=_KeyboardInput(ord(key), 0, 2, 0, 0))),
        _Input(1, _InputValue(ki=_KeyboardInput(_VK_CONTROL, 0, 2, 0, 0))),
    )
    sent = _send_input(len(events), events, ctypes.sizeof(_Input))
    if sent != len(events):
        if sent:
            releases = (_Input * 2)(events[2], events[3])
            _send_input(len(releases), releases, ctypes.sizeof(_Input))
        raise RuntimeError("无法操作当前输入框，请检查目标应用的权限。")


def _prepare_input(expected: tuple[int, int | None] | None = None) -> tuple[int, int | None]:
    target = get_input_target()
    if target is None:
        raise RuntimeError("请先点击要改写的输入框，再试一次。")
    if expected is not None and target != expected:
        raise RuntimeError("输入焦点已变动，请回到输入框后重试。")
    _wait_for_modifiers()
    return target


def capture_input_box_text(*, target: tuple[int, int | None] | None = None) -> str:
    target = _prepare_input(target)
    backup = get_clipboard_text()
    try:
        set_clipboard_text(None)
        _send_ctrl("A", target)
        time.sleep(0.070)
        _send_ctrl("C", target)
        for _ in range(10):
            time.sleep(0.045)
            text = get_clipboard_text()
            if text is not None:
                return text
        return ""
    finally:
        set_clipboard_text(backup)


def replace_input_box_text(new_text: str, *, target: tuple[int, int | None] | None = None) -> None:
    target = _prepare_input(target)
    backup = get_clipboard_text()
    try:
        set_clipboard_text(new_text)
        _send_ctrl("A", target)
        time.sleep(0.060)
        _send_ctrl("V", target)
        time.sleep(0.100)
    finally:
        set_clipboard_text(backup)


class UndoBuffer:
    def __init__(self) -> None:
        self.original_text: str | None = None

    def save(self, text: str) -> None:
        self.original_text = text

    def pop(self) -> str | None:
        text = self.original_text
        self.clear()
        return text

    @property
    def can_undo(self) -> bool:
        return self.original_text is not None

    def clear(self) -> None:
        self.original_text = None


WM_CLOSE = 0x0010
WM_SETCURSOR = 0x0020
WM_MOUSEACTIVATE = 0x0021
WM_NCHITTEST = 0x0084
WM_TIMER = 0x0113
WM_MOUSEMOVE = 0x0200
WM_LBUTTONDOWN = 0x0201
WM_LBUTTONUP = 0x0202
WM_RBUTTONUP = 0x0205
WM_CAPTURECHANGED = 0x0215
WM_MOUSELEAVE = 0x02A3
WM_DPICHANGED = 0x02E0
WM_HOTKEY = 0x0312
WM_MODEL_RESULT = 0x8001
MA_NOACTIVATE = 3
HTTRANSPARENT = -1
HTCLIENT = 1


class _BitmapInfo(ctypes.Structure):
    _fields_ = [
        ("size", wintypes.DWORD), ("width", wintypes.LONG), ("height", wintypes.LONG),
        ("planes", wintypes.WORD), ("bits", wintypes.WORD),
        ("compression", wintypes.DWORD), ("image_size", wintypes.DWORD),
        ("x_pixels_per_meter", wintypes.LONG), ("y_pixels_per_meter", wintypes.LONG),
        ("colors_used", wintypes.DWORD), ("important_colors", wintypes.DWORD),
    ]


class _BlendFunction(ctypes.Structure):
    _fields_ = [(name, ctypes.c_ubyte) for name in ("operation", "flags", "alpha", "format")]


class _TrackMouseEvent(ctypes.Structure):
    _fields_ = [
        ("size", wintypes.DWORD), ("flags", wintypes.DWORD),
        ("hwnd", wintypes.HWND), ("hover_time", wintypes.DWORD),
    ]


class _MonitorInfo(ctypes.Structure):
    _fields_ = [
        ("size", wintypes.DWORD), ("monitor", wintypes.RECT),
        ("work", wintypes.RECT), ("flags", wintypes.DWORD),
    ]


if _USER32 is not None:
    _GDI32 = ctypes.WinDLL("gdi32", use_last_error=True)
    _WNDPROC = ctypes.WINFUNCTYPE(_LONG_PTR, _HWND, _UINT, _PTR, _LONG_PTR)

    class _WindowClass(ctypes.Structure):
        _fields_ = [
            ("size", _UINT), ("style", _UINT), ("proc", _WNDPROC),
            ("class_extra", ctypes.c_int), ("window_extra", ctypes.c_int),
            ("instance", wintypes.HINSTANCE), ("icon", _HANDLE), ("cursor", _HANDLE),
            ("background", wintypes.HBRUSH), ("menu", wintypes.LPCWSTR),
            ("name", wintypes.LPCWSTR), ("small_icon", _HANDLE),
        ]

    _get_module = _bind(_KERNEL32, "GetModuleHandleW", wintypes.HMODULE, wintypes.LPCWSTR)
    _open_process = _bind(_KERNEL32, "OpenProcess", _HANDLE, wintypes.DWORD, _BOOL, wintypes.DWORD)
    _close_handle = _bind(_KERNEL32, "CloseHandle", _BOOL, _HANDLE)
    _query_image = _bind(_KERNEL32, "QueryFullProcessImageNameW", _BOOL, _HANDLE, wintypes.DWORD,
                         wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD))
    _get_title = _bind(_USER32, "GetWindowTextW", ctypes.c_int, _HWND, wintypes.LPWSTR, ctypes.c_int)
    _title_length = _bind(_USER32, "GetWindowTextLengthW", ctypes.c_int, _HWND)
    _register_class = _bind(_USER32, "RegisterClassExW", wintypes.ATOM, ctypes.POINTER(_WindowClass))
    _default_proc = _bind(_USER32, "DefWindowProcW", _LONG_PTR, _HWND, _UINT, _PTR, _LONG_PTR)
    _show_window = _bind(_USER32, "ShowWindow", _BOOL, _HWND, ctypes.c_int)
    _load_cursor = _bind(_USER32, "LoadCursorW", _HANDLE, wintypes.HINSTANCE, ctypes.c_void_p)
    _set_cursor = _bind(_USER32, "SetCursor", _HANDLE, _HANDLE)
    _cursor_pos = _bind(_USER32, "GetCursorPos", _BOOL, ctypes.POINTER(wintypes.POINT))
    _track_mouse = _bind(_USER32, "TrackMouseEvent", _BOOL, ctypes.POINTER(_TrackMouseEvent))
    _capture = _bind(_USER32, "SetCapture", _HWND, _HWND)
    _release_capture = _bind(_USER32, "ReleaseCapture", _BOOL)
    _get_capture = _bind(_USER32, "GetCapture", _HWND)
    _create_dc = _bind(_GDI32, "CreateCompatibleDC", wintypes.HDC, wintypes.HDC)
    _delete_dc = _bind(_GDI32, "DeleteDC", _BOOL, wintypes.HDC)
    _create_dib = _bind(_GDI32, "CreateDIBSection", wintypes.HBITMAP, wintypes.HDC,
                        ctypes.POINTER(_BitmapInfo), _UINT, ctypes.POINTER(ctypes.c_void_p),
                        _HANDLE, wintypes.DWORD)
    _select_object = _bind(_GDI32, "SelectObject", wintypes.HGDIOBJ, wintypes.HDC, wintypes.HGDIOBJ)
    _delete_object = _bind(_GDI32, "DeleteObject", _BOOL, wintypes.HGDIOBJ)
    _update_layered = _bind(
        _USER32, "UpdateLayeredWindow", _BOOL, _HWND, wintypes.HDC,
        ctypes.POINTER(wintypes.POINT), ctypes.POINTER(wintypes.SIZE), wintypes.HDC,
        ctypes.POINTER(wintypes.POINT), wintypes.COLORREF, ctypes.POINTER(_BlendFunction), wintypes.DWORD,
    )
    _set_timer = _bind(_USER32, "SetTimer", _PTR, _HWND, _PTR, _UINT, ctypes.c_void_p)
    _kill_timer = _bind(_USER32, "KillTimer", _BOOL, _HWND, _PTR)
    _post_message = _bind(_USER32, "PostMessageW", _BOOL, _HWND, _UINT, _PTR, _LONG_PTR)
    _send_message = _bind(_USER32, "SendMessageW", _LONG_PTR, _HWND, _UINT, _PTR, _LONG_PTR)
    _get_message = _bind(_USER32, "GetMessageW", _BOOL, ctypes.POINTER(wintypes.MSG), _HWND, _UINT, _UINT)
    _translate_message = _bind(_USER32, "TranslateMessage", _BOOL, ctypes.POINTER(wintypes.MSG))
    _dispatch_message = _bind(_USER32, "DispatchMessageW", _LONG_PTR, ctypes.POINTER(wintypes.MSG))
    post_quit = _bind(_USER32, "PostQuitMessage", None, ctypes.c_int)
    _create_menu = _bind(_USER32, "CreatePopupMenu", wintypes.HMENU)
    _append_menu = _bind(_USER32, "AppendMenuW", _BOOL, wintypes.HMENU, _UINT, _PTR, wintypes.LPCWSTR)
    _destroy_menu = _bind(_USER32, "DestroyMenu", _BOOL, wintypes.HMENU)
    _track_menu = _bind(_USER32, "TrackPopupMenuEx", _BOOL, wintypes.HMENU, _UINT,
                        ctypes.c_int, ctypes.c_int, _HWND, ctypes.c_void_p)
    _register_hotkey = _bind(_USER32, "RegisterHotKey", _BOOL, _HWND, ctypes.c_int, _UINT, _UINT)
    _unregister_hotkey = _bind(_USER32, "UnregisterHotKey", _BOOL, _HWND, ctypes.c_int)
    _monitor_from_point = _bind(_USER32, "MonitorFromPoint", _HANDLE, wintypes.POINT, wintypes.DWORD)
    _monitor_info = _bind(_USER32, "GetMonitorInfoW", _BOOL, _HANDLE, ctypes.POINTER(_MonitorInfo))
    _dpi_for_window = _bind(_USER32, "GetDpiForWindow", _UINT, _HWND)
    message_box = _bind(_USER32, "MessageBoxW", ctypes.c_int, _HWND, wintypes.LPCWSTR, wintypes.LPCWSTR, _UINT)


def is_antigravity_foreground(own_pid: int, last_state: bool = True) -> bool:
    hwnd = _foreground()
    if not hwnd:
        return False
    pid = _window_pid(hwnd)
    if pid == own_pid:
        return last_state
    title = ctypes.create_unicode_buffer(_title_length(hwnd) + 1)
    _get_title(hwnd, title, len(title))
    if "antigravity" in title.value.casefold():
        return True
    process = _open_process(0x1000, False, pid)
    if not process:
        return False
    try:
        image = ctypes.create_unicode_buffer(32768)
        size = wintypes.DWORD(len(image))
        return bool(_query_image(process, 0, image, ctypes.byref(size))
                    and "antigravity" in os.path.basename(image.value).casefold())
    finally:
        _close_handle(process)


def signed_point(value):
    return ctypes.c_short(value & 0xFFFF).value, ctypes.c_short((value >> 16) & 0xFFFF).value


def cursor_position():
    point = wintypes.POINT()
    if not _cursor_pos(ctypes.byref(point)):
        raise ctypes.WinError(ctypes.get_last_error())
    return point.x, point.y


def monitor_work_area(x, y, *, nearest=True):
    monitor = _monitor_from_point(wintypes.POINT(x, y), 2 if nearest else 0)
    info = _MonitorInfo(size=ctypes.sizeof(_MonitorInfo))
    if monitor and _monitor_info(monitor, ctypes.byref(info)):
        rect = info.work
        return rect.left, rect.top, rect.right, rect.bottom
    return None


def enable_menu_theme():
    # Ordinal 135 has a different signature on Windows builds before 18362.
    import sys

    if sys.getwindowsversion().build >= 18362:
        try:
            theme = ctypes.WinDLL("uxtheme")
            ctypes.WINFUNCTYPE(ctypes.c_int, ctypes.c_int)((135, theme))(1)
            ctypes.WINFUNCTYPE(None)((136, theme))()
        except (OSError, AttributeError):
            pass


def premultiplied_bgra(image):
    return image.convert("RGBa").tobytes("raw", "BGRa")


def post_message(hwnd, message):
    return bool(_post_message(hwnd, message, 0, 0))


class LayeredSurface:
    """Own a memory DC and a reusable top-down 32-bit DIB."""

    def __init__(self):
        self.dc = _create_dc(None)
        if not self.dc:
            raise ctypes.WinError(ctypes.get_last_error())
        self.bitmap = self.original = None
        self.size = None
        self._uploaded = None

    def _resize(self, width, height):
        info = _BitmapInfo(size=ctypes.sizeof(_BitmapInfo), width=width,
                           height=-height, planes=1, bits=32)
        pixels = ctypes.c_void_p()
        bitmap = _create_dib(self.dc, ctypes.byref(info), 0, ctypes.byref(pixels), None, 0)
        if not bitmap:
            raise ctypes.WinError(ctypes.get_last_error())
        previous = _select_object(self.dc, bitmap)
        if not previous or previous == ctypes.c_void_p(-1).value:
            error = ctypes.get_last_error()
            _delete_object(bitmap)
            raise ctypes.WinError(error)
        if self.bitmap is None:
            self.original = previous
        else:
            _delete_object(self.bitmap)
        self.bitmap, self.pixels, self.size = bitmap, pixels, (width, height)
        self._uploaded = None

    def push(self, hwnd, image, x, y, alpha=255, *, pixels=None):
        width, height = image.size
        if self.size != image.size:
            self._resize(width, height)
        if pixels is None:
            pixels = premultiplied_bgra(image)
        if self._uploaded is not pixels:
            ctypes.memmove(self.pixels, pixels, len(pixels))
            self._uploaded = pixels
        position = wintypes.POINT(x, y)
        size = wintypes.SIZE(width, height)
        origin = wintypes.POINT()
        blend = _BlendFunction(0, 0, alpha, 1)
        return bool(_update_layered(hwnd, None, ctypes.byref(position), ctypes.byref(size), self.dc,
                                    ctypes.byref(origin), 0, ctypes.byref(blend), 2))

    def close(self):
        if self.dc:
            if self.bitmap:
                _select_object(self.dc, self.original)
                _delete_object(self.bitmap)
                self.bitmap = None
            _delete_dc(self.dc)
            self.dc = None
            self._uploaded = None


_windows = {}
_window_proc_callback = None
_CLASS_NAME = "AntigravityPromptCapsule.Layered"


def _window_proc(hwnd, message, wparam, lparam):
    if message == WM_MOUSEACTIVATE:
        return MA_NOACTIVATE
    window = _windows.get(hwnd)
    if window is not None and window.handler is not None:
        try:
            result = window.handler(window, message, wparam, lparam)
            if result is not None:
                return result
        except Exception:
            import traceback

            traceback.print_exc()
    return _default_proc(hwnd, message, wparam, lparam)


class LayeredWindow:
    def __init__(self, title, handler=None, *, owner=None):
        global _window_proc_callback
        if os.name != "nt":
            raise OSError("Layered windows require Windows.")
        instance = _get_module(None)
        if _window_proc_callback is None:
            callback = _WNDPROC(_window_proc)
            cls = _WindowClass(size=ctypes.sizeof(_WindowClass), proc=callback,
                               instance=instance, cursor=_load_cursor(None, 32512), name=_CLASS_NAME)
            if not _register_class(ctypes.byref(cls)):
                raise ctypes.WinError(ctypes.get_last_error())
            _window_proc_callback = callback
        style = 0x00080000 | 0x00000008 | 0x08000000 | 0x00000080
        self.handler = handler
        self.surface = LayeredSurface()
        self.hwnd = _create_window(style, _CLASS_NAME, title, 0x80000000,
                                   0, 0, 1, 1, owner, None, instance, None)
        if not self.hwnd:
            error = ctypes.get_last_error()
            self.surface.close()
            raise ctypes.WinError(error)
        _windows[self.hwnd] = self
        self.visible = False
        self.position = (0, 0)
        self._image = self._pixels = None

    @property
    def dpi(self):
        return _dpi_for_window(self.hwnd) or 96

    def present(self, image, x, y, alpha=255):
        if image is not self._image:
            self._pixels = premultiplied_bgra(image)
            self._image = image
        result = self.surface.push(self.hwnd, image, x, y, alpha, pixels=self._pixels)
        if result:
            self.position = x, y
        return result

    def show(self, visible):
        if visible != self.visible:
            _show_window(self.hwnd, 4 if visible else 0)  # SW_SHOWNOACTIVATE / SW_HIDE
            self.visible = visible

    def close(self):
        if self.hwnd:
            _windows.pop(self.hwnd, None)
            _destroy_window(self.hwnd)
            self.surface.close()
            self.hwnd = None
            self._image = self._pixels = None

    def timer(self, identifier, milliseconds=None):
        if milliseconds is None:
            _kill_timer(self.hwnd, identifier)
        elif not _set_timer(self.hwnd, identifier, milliseconds, None):
            raise ctypes.WinError(ctypes.get_last_error())

    def send(self, message):
        return _send_message(self.hwnd, message, 0, 0)

    def track_mouse_leave(self):
        event = _TrackMouseEvent(size=ctypes.sizeof(_TrackMouseEvent), flags=2, hwnd=self.hwnd)
        return bool(_track_mouse(ctypes.byref(event)))

    def capture_mouse(self):
        _capture(self.hwnd)

    def release_mouse(self):
        if _get_capture() == self.hwnd:
            _release_capture()

    def set_cursor(self, kind):
        cursor = {"drag": 32646, "button": 32649}.get(kind, 32512)
        _set_cursor(_load_cursor(None, cursor))

    def register_hotkey(self):
        return bool(_register_hotkey(self.hwnd, 1, 0x0001 | 0x4000, ord("P")))

    def unregister_hotkey(self):
        _unregister_hotkey(self.hwnd, 1)

    def menu(self, items):
        handle = _create_menu()
        if not handle:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            for identifier, label, checked in items:
                flags = 0x0800 if label is None else (0x0008 if checked else 0)
                if not _append_menu(handle, flags, identifier, label):
                    raise ctypes.WinError(ctypes.get_last_error())
            x, y = cursor_position()
            return _track_menu(handle, 0x0100 | 0x0080 | 0x0002, x, y, self.hwnd, None)
        finally:
            _destroy_menu(handle)


def message_loop():
    message = wintypes.MSG()
    while (result := _get_message(ctypes.byref(message), None, 0, 0)) > 0:
        _translate_message(ctypes.byref(message))
        _dispatch_message(ctypes.byref(message))
    if result < 0:
        raise ctypes.WinError(ctypes.get_last_error())
