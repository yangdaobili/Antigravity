"""Windows 窗口、剪贴板与前台输入框交互。"""

import ctypes
import os
import sys
import threading
import time
from contextlib import ExitStack, contextmanager
from ctypes import wintypes
from pathlib import Path
from uuid import UUID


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
    _window_rect = _bind(_USER32, "GetWindowRect", _BOOL, _HWND, ctypes.POINTER(wintypes.RECT))
    _is_visible = _bind(_USER32, "IsWindowVisible", _BOOL, _HWND)
    _is_iconic = _bind(_USER32, "IsIconic", _BOOL, _HWND)
    _is_window = _bind(_USER32, "IsWindow", _BOOL, _HWND)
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


def restore_input_target(target: tuple[int, int | None]) -> None:
    if get_input_target() == target:
        return
    if _foreground() != target[0]:
        _set_foreground(target[0])
        time.sleep(0.060)
    if get_input_target() != target:
        raise RuntimeError("原输入框的焦点已变化，请先回到原输入框再试。")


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


WM_SETFOCUS = 0x0007
WM_KILLFOCUS = 0x0008
WM_CLOSE = 0x0010
WM_SETCURSOR = 0x0020
WM_MOUSEACTIVATE = 0x0021
WM_NCHITTEST = 0x0084
WM_KEYDOWN = 0x0100
WM_CHAR = 0x0102
WM_IME_STARTCOMPOSITION = 0x010D
WM_TIMER = 0x0113
WM_MOUSEMOVE = 0x0200
WM_LBUTTONDOWN = 0x0201
WM_LBUTTONUP = 0x0202
WM_LBUTTONDBLCLK = 0x0203
WM_RBUTTONUP = 0x0205
WM_MOUSEWHEEL = 0x020A
WM_CAPTURECHANGED = 0x0215
WM_MOUSELEAVE = 0x02A3
WM_DPICHANGED = 0x02E0
WM_HOTKEY = 0x0312
WM_MODEL_RESULT = 0x8001
WM_TEST_RESULT = 0x8002
WM_DOCK_RESULT = 0x8003
WM_TRAY_ICON = 0x8004

EVENT_SYSTEM_FOREGROUND = 0x0003
EVENT_SYSTEM_MOVESIZEEND = 0x000B
EVENT_SYSTEM_MINIMIZESTART = 0x0016
EVENT_SYSTEM_MINIMIZEEND = 0x0017
EVENT_OBJECT_LOCATIONCHANGE = 0x800B
WINEVENT_OUTOFCONTEXT = 0
_WINEVENT_SKIPOWNPROCESS = 2

_NIM_ADD, _NIM_MODIFY, _NIM_DELETE = 0, 1, 2
_NIF_MESSAGE, _NIF_ICON, _NIF_TIP, _NIF_INFO = 1, 2, 4, 16
VK_TAB, VK_RETURN, VK_SHIFT, VK_CONTROL, VK_ESCAPE = 0x09, 0x0D, 0x10, 0x11, 0x1B
MA_NOACTIVATE = 3
MA_ACTIVATE = 1
CFS_POINT = 2
CFS_CANDIDATEPOS = 0x0040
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


class _CompositionForm(ctypes.Structure):
    _fields_ = [
        ("style", wintypes.DWORD), ("point", wintypes.POINT), ("area", wintypes.RECT),
    ]


class _CandidateForm(ctypes.Structure):
    _fields_ = [("index", wintypes.DWORD), *_CompositionForm._fields_]


class _NotifyIconData(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD), ("hWnd", wintypes.HWND), ("uID", wintypes.UINT),
        ("uFlags", wintypes.UINT), ("uCallbackMessage", wintypes.UINT), ("hIcon", wintypes.HICON),
        ("szTip", wintypes.WCHAR * 128), ("dwState", wintypes.DWORD), ("dwStateMask", wintypes.DWORD),
        ("szInfo", wintypes.WCHAR * 256), ("uTimeoutOrVersion", wintypes.UINT),
        ("szInfoTitle", wintypes.WCHAR * 64), ("dwInfoFlags", wintypes.DWORD),
        ("guidItem", ctypes.c_ubyte * 16), ("hBalloonIcon", wintypes.HICON),
    ]


if _USER32 is not None:
    _GDI32 = ctypes.WinDLL("gdi32", use_last_error=True)
    _IMM32 = ctypes.WinDLL("imm32", use_last_error=True)
    _WNDPROC = ctypes.WINFUNCTYPE(_LONG_PTR, _HWND, _UINT, _PTR, _LONG_PTR)
    _WINEVENTPROC = ctypes.WINFUNCTYPE(None, _HANDLE, wintypes.DWORD, _HWND, wintypes.LONG,
                                       wintypes.LONG, wintypes.DWORD, wintypes.DWORD)
    _set_win_event_hook = _bind(
        _USER32, "SetWinEventHook", _HANDLE, wintypes.DWORD, wintypes.DWORD, wintypes.HMODULE,
        _WINEVENTPROC, wintypes.DWORD, wintypes.DWORD, _UINT,
    )
    _unhook_win_event = _bind(_USER32, "UnhookWinEvent", _BOOL, _HANDLE)
    _shell_notify_icon = _bind(ctypes.WinDLL("shell32", use_last_error=True), "Shell_NotifyIconW",
                               _BOOL, wintypes.DWORD, ctypes.POINTER(_NotifyIconData))
    _load_icon = _bind(_USER32, "LoadIconW", wintypes.HICON, wintypes.HINSTANCE, ctypes.c_void_p)
    _load_image = _bind(_USER32, "LoadImageW", _HANDLE, wintypes.HINSTANCE, wintypes.LPCWSTR,
                        _UINT, ctypes.c_int, ctypes.c_int, _UINT)
    _destroy_icon = _bind(_USER32, "DestroyIcon", _BOOL, wintypes.HICON)
    _create_popup_menu = _bind(_USER32, "CreatePopupMenu", wintypes.HMENU)
    _append_menu = _bind(_USER32, "AppendMenuW", _BOOL, wintypes.HMENU, _UINT, _PTR, wintypes.LPCWSTR)
    _track_popup_menu = _bind(_USER32, "TrackPopupMenuEx", _UINT, wintypes.HMENU, _UINT,
                              ctypes.c_int, ctypes.c_int, _HWND, ctypes.c_void_p)
    _destroy_menu = _bind(_USER32, "DestroyMenu", _BOOL, wintypes.HMENU)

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
    _set_focus = _bind(_USER32, "SetFocus", _HWND, _HWND)
    _get_focus = _bind(_USER32, "GetFocus", _HWND)
    _message_key_state = _bind(_USER32, "GetKeyState", ctypes.c_short, ctypes.c_int)
    _ime_context = _bind(_IMM32, "ImmGetContext", _HANDLE, _HWND)
    _ime_release = _bind(_IMM32, "ImmReleaseContext", _BOOL, _HWND, _HANDLE)
    _ime_composition = _bind(_IMM32, "ImmSetCompositionWindow", _BOOL, _HANDLE,
                             ctypes.POINTER(_CompositionForm))
    _ime_candidate = _bind(_IMM32, "ImmSetCandidateWindow", _BOOL, _HANDLE,
                           ctypes.POINTER(_CandidateForm))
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
    _register_hotkey = _bind(_USER32, "RegisterHotKey", _BOOL, _HWND, ctypes.c_int, _UINT, _UINT)
    _unregister_hotkey = _bind(_USER32, "UnregisterHotKey", _BOOL, _HWND, ctypes.c_int)
    _monitor_from_point = _bind(_USER32, "MonitorFromPoint", _HANDLE, wintypes.POINT, wintypes.DWORD)
    _monitor_info = _bind(_USER32, "GetMonitorInfoW", _BOOL, _HANDLE, ctypes.POINTER(_MonitorInfo))
    _dpi_for_window = _bind(_USER32, "GetDpiForWindow", _UINT, _HWND)
    message_box = _bind(_USER32, "MessageBoxW", ctypes.c_int, _HWND, wintypes.LPCWSTR, wintypes.LPCWSTR, _UINT)


class WindowEventHook:
    """Receive native window events on the thread running the capsule message loop."""

    def __init__(self, *, on_foreground, on_window_event):
        self.tracked_hwnd = None
        self._handles = []

        def dispatch(hook, event, hwnd, id_object, id_child, thread, time_ms):
            if event == EVENT_SYSTEM_FOREGROUND:
                on_foreground()
            elif (hwnd and hwnd == self.tracked_hwnd and id_object == id_child == 0
                  and event in (EVENT_SYSTEM_MOVESIZEEND, EVENT_SYSTEM_MINIMIZESTART,
                                EVENT_SYSTEM_MINIMIZEEND, EVENT_OBJECT_LOCATIONCHANGE)):
                on_window_event(event, hwnd)

        self._callback = _WINEVENTPROC(dispatch)
        try:
            for first, last in ((EVENT_SYSTEM_FOREGROUND, EVENT_SYSTEM_FOREGROUND),
                                (EVENT_SYSTEM_MOVESIZEEND, EVENT_OBJECT_LOCATIONCHANGE)):
                # Moving the capsule and opening its own panels must not queue more hook events.
                flags = WINEVENT_OUTOFCONTEXT | _WINEVENT_SKIPOWNPROCESS
                handle = _set_win_event_hook(first, last, None, self._callback, 0, 0, flags)
                if handle:
                    self._handles.append(handle)
        except BaseException:
            self.close()
            raise

    def set_tracked_hwnd(self, hwnd: int | None):
        self.tracked_hwnd = hwnd

    def close(self):
        self.tracked_hwnd = None
        for handle in self._handles:
            _unhook_win_event(handle)
        self._handles.clear()
        self._callback = None


def _notification_text(text, capacity):
    return text.encode("utf-16-le")[:2 * (capacity - 1)].decode("utf-16-le", errors="ignore")


class TrayIcon:
    """Own a notification-area registration and its file-based icon, if loaded."""

    def __init__(self, hwnd):
        self.hwnd = hwnd
        self.added = False
        self._owned_icon = None

    def _data(self, flags):
        return _NotifyIconData(cbSize=ctypes.sizeof(_NotifyIconData), hWnd=self.hwnd, uID=1, uFlags=flags)

    def add(self, tooltip="提示词胶囊"):
        if self.added:
            return True
        roots = [Path(__file__).resolve().parents[1]]
        if bundle := getattr(sys, "_MEIPASS", None):
            roots.append(Path(bundle))
        for root in roots:
            path = root / "assets" / "icon.ico"
            if path.is_file():
                self._owned_icon = _load_image(None, str(path), 1, 16, 16, 0x0010)  # IMAGE_ICON, LR_LOADFROMFILE
                if self._owned_icon:
                    break
        data = self._data(_NIF_MESSAGE | _NIF_ICON | _NIF_TIP)
        data.uCallbackMessage = WM_TRAY_ICON
        data.hIcon = self._owned_icon or _load_icon(None, 32512)
        data.szTip = _notification_text(tooltip, 128)
        self.added = bool(_shell_notify_icon(_NIM_ADD, ctypes.byref(data)))
        if not self.added:
            self.close()
        return self.added

    def notify(self, title, text):
        if self.added:
            data = self._data(_NIF_INFO)
            data.szInfoTitle = _notification_text(title, 64)
            data.szInfo = _notification_text(text, 256)
            data.dwInfoFlags = 1  # NIIF_INFO
            _shell_notify_icon(_NIM_MODIFY, ctypes.byref(data))

    def close(self):
        try:
            if self.added:
                self.added = False
                data = self._data(0)
                _shell_notify_icon(_NIM_DELETE, ctypes.byref(data))
        finally:
            if self._owned_icon:
                _destroy_icon(self._owned_icon)
                self._owned_icon = None


def popup_menu(hwnd, items):
    """Display the tray menu at the pointer and return the selected command ID."""
    menu = _create_popup_menu()
    if not menu:
        return 0
    try:
        for command, label in items:
            if not _append_menu(menu, 0, command, label):
                return 0
        _set_foreground(hwnd)
        x, y = cursor_position()
        return _track_popup_menu(menu, 0x0182, x, y, hwnd, None)  # RETURNCMD | NONOTIFY | RIGHTBUTTON
    finally:
        _destroy_menu(menu)
        _post_message(hwnd, 0, 0, 0)  # WM_NULL resets the notification-area menu state.


def is_antigravity_foreground(own_pid: int, last_state: bool = True) -> bool:
    hwnd = _foreground()
    if not hwnd:
        return False
    pid = _window_pid(hwnd)
    if pid == own_pid:
        return last_state
    return not _is_iconic(hwnd) and _matches_antigravity(hwnd, pid)


def _matches_antigravity(hwnd, pid):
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


def _available_window(hwnd):
    return bool(hwnd and _is_window(hwnd) and _is_visible(hwnd) and not _is_iconic(hwnd))


def _is_antigravity_hwnd(hwnd: int) -> bool:
    return _available_window(hwnd) and _matches_antigravity(hwnd, _window_pid(hwnd))


def active_antigravity_hwnd(own_pid: int, last_hwnd: int | None = None) -> int | None:
    hwnd = _foreground()
    if hwnd and _window_pid(hwnd) == own_pid:
        hwnd = last_hwnd
    return hwnd if hwnd and _is_antigravity_hwnd(hwnd) else None


def window_rect(hwnd: int) -> tuple[int, int, int, int] | None:
    rect = wintypes.RECT()
    if (_available_window(hwnd) and _window_rect(hwnd, ctypes.byref(rect))
            and rect.right > rect.left and rect.bottom > rect.top):
        return rect.left, rect.top, rect.right, rect.bottom
    return None


def window_dpi(hwnd: int) -> int:
    return _dpi_for_window(hwnd) or 96


def compute_dock_position(input_rect, dpi, work_area):
    from .glass_ui import CAPSULE_HEIGHT, dpi_scale

    left, top, right, _ = input_rect
    _, work_top, _, work_bottom = work_area
    scale = dpi_scale(dpi)
    height = round(CAPSULE_HEIGHT * scale)
    top_y = top - height - round(12 * scale)
    return (left + right) // 2, min(max(work_top, top_y), max(work_top, work_bottom - height))


_CLSID_UI_AUTOMATION = UUID("FF48DBA4-60EF-4201-AA87-54103EEF594E").bytes_le
_IID_UI_AUTOMATION = UUID("30CBE57D-D9D0-452A-AB13-7AC5AC4825EE").bytes_le
_COM_PTR = ctypes.c_void_p
_HRESULT = ctypes.c_long
_COM_OUT = ctypes.POINTER(_COM_PTR)


class _VariantValue(ctypes.Union):
    _fields_ = [("bstr", _COM_PTR), ("boolean", ctypes.c_short), ("integer", ctypes.c_int),
                # BRECORD has two pointers, which makes VARIANT 24 bytes on 64-bit Windows.
                ("record", _COM_PTR * 2), ("real", ctypes.c_double)]


class _Variant(ctypes.Structure):
    _fields_ = [("vt", ctypes.c_ushort), ("reserved", ctypes.c_ushort * 3), ("value", _VariantValue)]


if _USER32 is not None:
    _OLE32 = ctypes.WinDLL("ole32")
    _OLEAUT32 = ctypes.WinDLL("oleaut32")
    _co_initialize = _bind(_OLE32, "CoInitializeEx", _HRESULT, _COM_PTR, wintypes.DWORD)
    _co_uninitialize = _bind(_OLE32, "CoUninitialize", None)
    _co_create = _bind(_OLE32, "CoCreateInstance", _HRESULT,
                       ctypes.c_char_p, _COM_PTR, wintypes.DWORD, ctypes.c_char_p, _COM_OUT)
    _alloc_bstr = _bind(_OLEAUT32, "SysAllocString", _COM_PTR, wintypes.LPCWSTR)
    _free_bstr = _bind(_OLEAUT32, "SysFreeString", None, _COM_PTR)


def _com_method(interface, slot, result, *arguments):
    vtable = ctypes.cast(interface, ctypes.POINTER(_COM_OUT))[0]
    return ctypes.WINFUNCTYPE(result, _COM_PTR, *arguments)(vtable[slot])


def _com_release(interface):
    if interface:
        _com_method(interface, 2, wintypes.ULONG)(interface)  # IUnknown::Release


def _com_interface(interface, slot, types, *arguments):
    result = _COM_PTR()
    method = _com_method(interface, slot, _HRESULT, *types, _COM_OUT)
    if method(interface, *arguments, ctypes.byref(result)) < 0:
        _com_release(result)
        return None
    return result


def _property_condition(automation, property_id, value):
    if isinstance(value, str):
        bstr = _alloc_bstr(value)
        if not bstr:
            return None
        variant = _Variant(vt=8, value=_VariantValue(bstr=bstr))  # VT_BSTR
        try:
            return _com_interface(automation, 23, (ctypes.c_int, _Variant), property_id, variant)
        finally:
            _free_bstr(bstr)
    variant = (_Variant(vt=11, value=_VariantValue(boolean=-1)) if value is True  # VT_BOOL
               else _Variant(vt=3, value=_VariantValue(integer=value)))  # VT_I4
    return _com_interface(automation, 23, (ctypes.c_int, _Variant), property_id, variant)


@contextmanager
def _uia_client():
    if _USER32 is None or _co_initialize(None, 0) < 0:  # COINIT_MULTITHREADED
        yield None
        return
    with ExitStack() as stack:
        stack.callback(_co_uninitialize)
        automation = _COM_PTR()
        stack.callback(_com_release, automation)
        # COM loads the registered UIAutomationCore in-process server.
        if _co_create(_CLSID_UI_AUTOMATION, None, 1, _IID_UI_AUTOMATION, ctypes.byref(automation)) < 0:
            yield None
            return
        primary = _property_condition(automation, 30011, "antigravity.agentSidePanelInputBox")
        stack.callback(_com_release, primary)
        focus = _property_condition(automation, 30008, True)
        stack.callback(_com_release, focus)
        combo = _property_condition(automation, 30003, 50003)
        stack.callback(_com_release, combo)
        fallback = _com_interface(automation, 25, (_COM_PTR, _COM_PTR), focus, combo) if focus and combo else None
        stack.callback(_com_release, fallback)
        yield automation, (primary, fallback)


def _valid_input_rect(rect, window):
    left, top, right, bottom = rect
    wl, wt, wr, wb = window
    return (right - left >= 120 and bottom - top >= 20 and wl - 24 <= left and wt - 24 <= top
            and right <= wr + 24 and bottom <= wb + 24)


def _find_input_rect(client, hwnd, win_rect):
    if client is None:
        return None
    automation, conditions = client
    root = _com_interface(automation, 6, (_HWND,), hwnd)  # ElementFromHandle
    if not root:
        return None
    try:
        for condition in filter(None, conditions):
            element = _com_interface(root, 5, (ctypes.c_int, _COM_PTR), 4, condition)  # FindFirst, descendants
            if not element:
                continue
            try:
                rect = wintypes.RECT()
                bounds = _com_method(element, 43, _HRESULT, ctypes.POINTER(wintypes.RECT))
                if bounds(element, ctypes.byref(rect)) >= 0:
                    result = rect.left, rect.top, rect.right, rect.bottom
                    if _valid_input_rect(result, win_rect):
                        return result
            finally:
                _com_release(element)
        return None
    finally:
        _com_release(root)


class InputBoxDockProbe:
    """Run UI Automation on one MTA thread and publish the latest result to the owner."""

    def __init__(self, owner_hwnd: int):
        self._owner_hwnd = owner_hwnd
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._pending = self._result = None
        self._generation = 0
        self._thread = threading.Thread(target=self._run, name="InputBoxDockProbe", daemon=True)
        self._thread.start()

    def request(self, target_hwnd, win_rect):
        with self._lock:
            if not self._stop.is_set():
                self._pending = target_hwnd, win_rect
                self._wake.set()

    def pop_result(self):
        with self._lock:
            result, self._result = self._result, None
            return result

    def clear(self):
        with self._lock:
            self._pending = self._result = None
            self._generation += 1

    def close(self):
        with self._lock:
            self._stop.set()
            self._pending = self._result = None
            self._wake.set()
        self._thread.join()

    def _run(self):
        self._wake.wait()
        if self._stop.is_set():
            return
        with _uia_client() as client:
            while True:
                self._wake.wait()
                with self._lock:
                    if self._stop.is_set():
                        return
                    request, self._pending = self._pending, None
                    generation = self._generation
                    self._wake.clear()
                if request is None:
                    continue
                rect = _find_input_rect(client, *request)
                with self._lock:
                    if self._stop.is_set() or generation != self._generation:
                        continue
                    notify = self._result is None
                    self._result = (*request, rect)
                    if notify and not post_message(self._owner_hwnd, WM_DOCK_RESULT):
                        self._result = None


def key_down(key):
    return bool(_USER32 is not None and _message_key_state(key) & 0x8000)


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
    window = _windows.get(hwnd)
    if message == WM_MOUSEACTIVATE:
        if window is not None and window.activatable:
            return MA_ACTIVATE
        return MA_NOACTIVATE
    if message == WM_IME_STARTCOMPOSITION and window is not None and window.activatable:
        window._position_ime()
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
    def __init__(self, title, handler=None, *, owner=None, activatable: bool = False):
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
        style = 0x00080000 | 0x00000008 | 0x00000080
        if not activatable:
            style |= 0x08000000  # WS_EX_NOACTIVATE
        self.activatable = activatable
        self.ime_anchor = None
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
        return window_dpi(self.hwnd)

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

    def focus(self):
        if not self.activatable:
            return False
        if _foreground() != self.hwnd:
            _set_foreground(self.hwnd)
        if _foreground() == self.hwnd:
            _set_focus(self.hwnd)
        return _get_focus() == self.hwnd

    def set_ime_anchor(self, x: int | None = None, y: int | None = None):
        anchor = (x, y) if x is not None and y is not None else None
        if anchor != self.ime_anchor:
            self.ime_anchor = anchor
            if self.activatable and _get_focus() == self.hwnd:
                self._position_ime()

    def _position_ime(self):
        if self.ime_anchor is None:
            return
        context = _ime_context(self.hwnd)
        if context:
            try:
                point = wintypes.POINT(*self.ime_anchor)
                form = _CompositionForm(style=CFS_POINT, point=point)
                candidate = _CandidateForm(style=CFS_CANDIDATEPOS, point=point)
                _ime_composition(context, ctypes.byref(form))
                _ime_candidate(context, ctypes.byref(candidate))
            finally:
                _ime_release(self.hwnd, context)

    def close(self):
        if self.hwnd:
            _windows.pop(self.hwnd, None)
            _destroy_window(self.hwnd)
            self.surface.close()
            self.hwnd = None
            self._image = self._pixels = None
            self.handler = None

    def timer(self, identifier, milliseconds=None):
        if milliseconds is None:
            _kill_timer(self.hwnd, identifier)
        elif not _set_timer(self.hwnd, identifier, milliseconds, None):
            raise ctypes.WinError(ctypes.get_last_error())

    def send(self, message, wparam=0, lparam=0):
        return _send_message(self.hwnd, message, wparam, lparam)

    def track_mouse_leave(self):
        event = _TrackMouseEvent(size=ctypes.sizeof(_TrackMouseEvent), flags=2, hwnd=self.hwnd)
        return bool(_track_mouse(ctypes.byref(event)))

    def capture_mouse(self):
        _capture(self.hwnd)

    def release_mouse(self):
        if _get_capture() == self.hwnd:
            _release_capture()

    def set_cursor(self, kind):
        cursor = {"drag": 32646, "button": 32649, "text": 32513}.get(kind, 32512)
        _set_cursor(_load_cursor(None, cursor))

    def register_hotkey(self):
        return bool(_register_hotkey(self.hwnd, 1, 0x0001 | 0x4000, ord("P")))

    def unregister_hotkey(self):
        _unregister_hotkey(self.hwnd, 1)


def message_loop():
    message = wintypes.MSG()
    while (result := _get_message(ctypes.byref(message), None, 0, 0)) > 0:
        _translate_message(ctypes.byref(message))
        _dispatch_message(ctypes.byref(message))
    if result < 0:
        raise ctypes.WinError(ctypes.get_last_error())
