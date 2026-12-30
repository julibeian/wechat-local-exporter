from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import os
import re
import struct
import subprocess
import time
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path

from .models import AccountLocation


if os.name == "nt":
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
else:  # pragma: no cover - imported for documentation/tests on other systems
    _kernel32 = None


PROCESS_VM_READ = 0x0010
PROCESS_QUERY_INFORMATION = 0x0400
PROCESS_TERMINATE = 0x0001
MEM_COMMIT = 0x1000
PAGE_GUARD = 0x100
PAGE_NOACCESS = 0x01
READABLE_PAGE_TYPES = {0x02, 0x04, 0x08, 0x10, 0x20, 0x40, 0x80}
MAX_USER_ADDRESS = 0x7FFF_FFFF_FFFF


class MemoryBasicInformation(ctypes.Structure):
    _fields_ = [
        ("BaseAddress", ctypes.c_void_p),
        ("AllocationBase", ctypes.c_void_p),
        ("AllocationProtect", wt.DWORD),
        ("PartitionId", wt.WORD),
        ("RegionSize", ctypes.c_size_t),
        ("State", wt.DWORD),
        ("Protect", wt.DWORD),
        ("Type", wt.DWORD),
    ]


@dataclass(frozen=True, slots=True)
class ProcessInfo:
    pid: int
    image_name: str
    memory_kb: int


def process_start_time(pid: int) -> int:
    """Read the native creation time, so a reused PID cannot prove identity."""
    ensure_windows()
    assert _kernel32 is not None
    _kernel32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
    _kernel32.OpenProcess.restype = wt.HANDLE
    _kernel32.GetProcessTimes.argtypes = [wt.HANDLE] + [ctypes.POINTER(wt.FILETIME)] * 4
    _kernel32.GetProcessTimes.restype = wt.BOOL
    _kernel32.CloseHandle.argtypes = [wt.HANDLE]
    handle = _kernel32.OpenProcess(0x1000, False, pid)  # QUERY_LIMITED_INFORMATION
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        created, exited, kernel, user = (wt.FILETIME() for _ in range(4))
        if not _kernel32.GetProcessTimes(handle, ctypes.byref(created), ctypes.byref(exited),
                                        ctypes.byref(kernel), ctypes.byref(user)):
            raise ctypes.WinError(ctypes.get_last_error())
        return (created.dwHighDateTime << 32) | created.dwLowDateTime
    finally:
        _kernel32.CloseHandle(handle)


def file_resource_users(paths: Iterable[Path]) -> set[tuple[int, int]]:
    """Query current file users through Restart Manager; never shut them down."""
    ensure_windows()
    files = tuple(str(path.resolve()) for path in paths)
    if not files:
        return set()

    class UniqueProcess(ctypes.Structure):
        _fields_ = [("pid", wt.DWORD), ("started", wt.FILETIME)]

    class ProcessResourceInfo(ctypes.Structure):
        _fields_ = [
            ("process", UniqueProcess), ("app", wt.WCHAR * 256),
            ("service", wt.WCHAR * 64), ("kind", wt.DWORD), ("status", wt.DWORD),
            ("session", wt.DWORD), ("restartable", wt.BOOL),
        ]

    api = ctypes.WinDLL("rstrtmgr", use_last_error=True)
    api.RmStartSession.argtypes = [ctypes.POINTER(wt.DWORD), wt.DWORD, wt.LPWSTR]
    api.RmRegisterResources.argtypes = [wt.DWORD, wt.UINT, ctypes.POINTER(wt.LPCWSTR),
        wt.UINT, ctypes.POINTER(UniqueProcess), wt.UINT, ctypes.POINTER(wt.LPCWSTR)]
    api.RmGetList.argtypes = [wt.DWORD, ctypes.POINTER(wt.UINT), ctypes.POINTER(wt.UINT),
        ctypes.POINTER(ProcessResourceInfo), ctypes.POINTER(wt.DWORD)]
    api.RmEndSession.argtypes = [wt.DWORD]
    for name in ("RmStartSession", "RmRegisterResources", "RmGetList", "RmEndSession"):
        getattr(api, name).restype = wt.DWORD
    session = wt.DWORD()
    key = ctypes.create_unicode_buffer(33)
    result = api.RmStartSession(ctypes.byref(session), 0, key)
    if result:
        raise ctypes.WinError(result)
    try:
        filenames = (wt.LPCWSTR * len(files))(*files)
        result = api.RmRegisterResources(session, len(files), filenames, 0, None, 0, None)
        if result:
            raise ctypes.WinError(result)
        needed, count, reasons = wt.UINT(), wt.UINT(), wt.DWORD()
        result = api.RmGetList(session, ctypes.byref(needed), ctypes.byref(count), None, ctypes.byref(reasons))
        for _ in range(3):
            if result == 0 and needed.value == 0:
                return set()
            if result not in (0, 234) or not 0 < needed.value <= 4096:
                raise OSError(result, "无法查询数据库使用进程")
            records = (ProcessResourceInfo * needed.value)()
            count.value = len(records)
            result = api.RmGetList(session, ctypes.byref(needed), ctypes.byref(count), records, ctypes.byref(reasons))
            if result == 0:
                if count.value > len(records):
                    raise OSError("数据库使用进程列表长度无效")
                return {(item.process.pid, (item.process.started.dwHighDateTime << 32)
                         | item.process.started.dwLowDateTime) for item in records[:count.value]}
        raise OSError("数据库使用进程发生变化，请重试")
    finally:
        api.RmEndSession(session)


def ensure_windows() -> None:
    if os.name != "nt":
        raise OSError("直接读取微信仅支持 Windows")


def windows_file_version(path: Path) -> str:
    """Read the PE FileVersion string directly via Win32 version.dll."""
    if os.name != "nt":
        return ""
    try:
        version = ctypes.WinDLL("version", use_last_error=True)
        version.GetFileVersionInfoSizeW.argtypes = [wt.LPCWSTR, ctypes.POINTER(wt.DWORD)]
        version.GetFileVersionInfoSizeW.restype = wt.DWORD
        version.GetFileVersionInfoW.argtypes = [wt.LPCWSTR, wt.DWORD, wt.DWORD, ctypes.c_void_p]
        version.GetFileVersionInfoW.restype = wt.BOOL
        version.VerQueryValueW.argtypes = [
            ctypes.c_void_p,
            wt.LPCWSTR,
            ctypes.POINTER(ctypes.c_void_p),
            ctypes.POINTER(wt.UINT),
        ]
        version.VerQueryValueW.restype = wt.BOOL
        size = version.GetFileVersionInfoSizeW(str(path), None)
        if not size:
            return ""
        buffer = ctypes.create_string_buffer(size)
        if not version.GetFileVersionInfoW(str(path), 0, size, buffer):
            return ""
        value = ctypes.c_void_p()
        length = wt.UINT()
        if not version.VerQueryValueW(buffer, "\\", ctypes.byref(value), ctypes.byref(length)):
            return ""
        fixed = ctypes.cast(value, ctypes.POINTER(wt.DWORD * 13)).contents
        ms, ls = fixed[2], fixed[3]
        return f"{ms >> 16}.{ms & 0xFFFF}.{ls >> 16}.{ls & 0xFFFF}"
    except OSError:
        return ""


def _process_image_path(pid: int) -> Path | None:
    """Query the full executable path for a running process without spawning shells."""
    if os.name != "nt" or pid <= 0:
        return None
    assert _kernel32 is not None
    _kernel32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
    _kernel32.OpenProcess.restype = wt.HANDLE
    _kernel32.QueryFullProcessImageNameW.argtypes = [
        wt.HANDLE,
        wt.DWORD,
        wt.LPWSTR,
        ctypes.POINTER(wt.DWORD),
    ]
    _kernel32.QueryFullProcessImageNameW.restype = wt.BOOL
    _kernel32.CloseHandle.argtypes = [wt.HANDLE]
    handle = _kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return None
    try:
        size = wt.DWORD(1024)
        for _ in range(3):
            buffer = ctypes.create_unicode_buffer(size.value)
            if _kernel32.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(size)):
                candidate = Path(buffer.value)
                return candidate if candidate.is_file() else None
            if ctypes.get_last_error() != 122:  # ERROR_INSUFFICIENT_BUFFER
                return None
            size = wt.DWORD(size.value * 2)
        return None
    finally:
        _kernel32.CloseHandle(handle)


def _process_working_set_kb(pid: int) -> int:
    if os.name != "nt" or pid <= 0:
        return 0
    assert _kernel32 is not None

    class ProcessMemoryCounters(ctypes.Structure):
        _fields_ = [
            ("cb", wt.DWORD),
            ("PageFaultCount", wt.DWORD),
            ("PeakWorkingSetSize", ctypes.c_size_t),
            ("WorkingSetSize", ctypes.c_size_t),
            ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
            ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
            ("PagefileUsage", ctypes.c_size_t),
            ("PeakPagefileUsage", ctypes.c_size_t),
        ]

    _kernel32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
    _kernel32.OpenProcess.restype = wt.HANDLE
    _kernel32.CloseHandle.argtypes = [wt.HANDLE]
    handle = _kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return 0
    try:
        psapi = ctypes.WinDLL("psapi", use_last_error=True)
        psapi.GetProcessMemoryInfo.argtypes = [
            wt.HANDLE,
            ctypes.POINTER(ProcessMemoryCounters),
            wt.DWORD,
        ]
        psapi.GetProcessMemoryInfo.restype = wt.BOOL
        counters = ProcessMemoryCounters()
        counters.cb = ctypes.sizeof(counters)
        if not psapi.GetProcessMemoryInfo(handle, ctypes.byref(counters), counters.cb):
            return 0
        return int(counters.WorkingSetSize // 1024)
    except OSError:
        return 0
    finally:
        _kernel32.CloseHandle(handle)


def list_wechat_processes() -> list[ProcessInfo]:
    """Return Weixin.exe processes via Win32 Toolhelp snapshot, largest working set first."""
    ensure_windows()
    assert _kernel32 is not None

    class ProcessEntry32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", wt.DWORD),
            ("cntUsage", wt.DWORD),
            ("th32ProcessID", wt.DWORD),
            ("th32DefaultHeapID", ctypes.c_size_t),
            ("th32ModuleID", wt.DWORD),
            ("cntThreads", wt.DWORD),
            ("th32ParentProcessID", wt.DWORD),
            ("pcPriClassBase", ctypes.c_long),
            ("dwFlags", wt.DWORD),
            ("szExeFile", wt.WCHAR * 260),
        ]

    _kernel32.CreateToolhelp32Snapshot.argtypes = [wt.DWORD, wt.DWORD]
    _kernel32.CreateToolhelp32Snapshot.restype = wt.HANDLE
    _kernel32.Process32FirstW.argtypes = [wt.HANDLE, ctypes.POINTER(ProcessEntry32W)]
    _kernel32.Process32FirstW.restype = wt.BOOL
    _kernel32.Process32NextW.argtypes = [wt.HANDLE, ctypes.POINTER(ProcessEntry32W)]
    _kernel32.Process32NextW.restype = wt.BOOL
    _kernel32.CloseHandle.argtypes = [wt.HANDLE]

    snapshot = _kernel32.CreateToolhelp32Snapshot(0x00000002, 0)  # TH32CS_SNAPPROCESS
    invalid_handle = ctypes.c_void_p(-1).value
    if not snapshot or snapshot == invalid_handle:
        return []
    processes: list[ProcessInfo] = []
    try:
        entry = ProcessEntry32W()
        entry.dwSize = ctypes.sizeof(entry)
        ok = _kernel32.Process32FirstW(snapshot, ctypes.byref(entry))
        while ok:
            image_name = entry.szExeFile
            if image_name.lower() == "weixin.exe":
                pid = int(entry.th32ProcessID)
                processes.append(
                    ProcessInfo(
                        pid=pid,
                        image_name=image_name,
                        memory_kb=_process_working_set_kb(pid),
                    )
                )
            entry.dwSize = ctypes.sizeof(entry)
            ok = _kernel32.Process32NextW(snapshot, ctypes.byref(entry))
    finally:
        _kernel32.CloseHandle(snapshot)
    return sorted(processes, key=lambda item: item.memory_kb, reverse=True)


def request_wechat_exit(
    *,
    graceful_seconds: float = 6.0,
    timeout_seconds: float = 20.0,
    progress: Callable[[str], None] | None = None,
) -> None:
    """Ask every top-level WeChat window to close and wait for its processes.

    This first uses WM_CLOSE. If WeChat only minimizes to its tray, remaining
    Weixin.exe processes are ended after the grace period. The caller must
    obtain explicit user confirmation before invoking it.
    """
    ensure_windows()
    processes = list_wechat_processes()
    if not processes:
        return
    if progress:
        progress("正在平稳退出当前微信...")

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    enum_callback = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
    user32.EnumWindows.argtypes = [enum_callback, wt.LPARAM]
    user32.EnumWindows.restype = wt.BOOL
    user32.GetWindowThreadProcessId.argtypes = [wt.HWND, ctypes.POINTER(wt.DWORD)]
    user32.GetWindowThreadProcessId.restype = wt.DWORD
    user32.PostMessageW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
    user32.PostMessageW.restype = wt.BOOL
    pids = {process.pid for process in processes}
    wm_close = 0x0010

    @enum_callback
    def close_window(hwnd: int, _lparam: int) -> bool:
        pid = wt.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if int(pid.value) in pids:
            user32.PostMessageW(hwnd, wm_close, 0, 0)
        return True

    if not user32.EnumWindows(close_window, 0):
        raise ctypes.WinError(ctypes.get_last_error())

    started = time.monotonic()
    graceful_deadline = started + min(graceful_seconds, timeout_seconds)
    while time.monotonic() < graceful_deadline:
        if not list_wechat_processes():
            if progress:
                progress("当前微信已退出，准备重新启动...")
            return
        time.sleep(0.25)

    remaining = list_wechat_processes()
    if remaining:
        if progress:
            progress("微信仍在托盘运行，正在结束剩余微信进程...")
        assert _kernel32 is not None
        _kernel32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
        _kernel32.OpenProcess.restype = wt.HANDLE
        _kernel32.TerminateProcess.argtypes = [wt.HANDLE, wt.UINT]
        _kernel32.TerminateProcess.restype = wt.BOOL
        _kernel32.CloseHandle.argtypes = [wt.HANDLE]
        _kernel32.CloseHandle.restype = wt.BOOL
        for process in remaining:
            handle = _kernel32.OpenProcess(PROCESS_TERMINATE, False, process.pid)
            if not handle:
                continue
            try:
                _kernel32.TerminateProcess(handle, 0)
            finally:
                _kernel32.CloseHandle(handle)

    deadline = started + timeout_seconds
    while time.monotonic() < deadline:
        if not list_wechat_processes():
            if progress:
                progress("当前微信已退出，准备重新启动...")
            return
        time.sleep(0.25)
    raise RuntimeError(
        "微信未能自动退出。请从微信菜单选择“退出”后再次点击连接。"
    )


def bring_wechat_to_front(
    pid: int,
    *,
    timeout_seconds: float = 20.0,
    progress: Callable[[str], None] | None = None,
) -> bool:
    """Show the first visible titled top-level window created by WeChat."""
    ensure_windows()
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    enum_callback = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
    user32.EnumWindows.argtypes = [enum_callback, wt.LPARAM]
    user32.EnumWindows.restype = wt.BOOL
    user32.GetWindowThreadProcessId.argtypes = [wt.HWND, ctypes.POINTER(wt.DWORD)]
    user32.GetWindowThreadProcessId.restype = wt.DWORD
    user32.IsWindowVisible.argtypes = [wt.HWND]
    user32.IsWindowVisible.restype = wt.BOOL
    user32.GetWindowTextLengthW.argtypes = [wt.HWND]
    user32.GetWindowTextLengthW.restype = ctypes.c_int
    user32.ShowWindow.argtypes = [wt.HWND, ctypes.c_int]
    user32.ShowWindow.restype = wt.BOOL
    user32.BringWindowToTop.argtypes = [wt.HWND]
    user32.BringWindowToTop.restype = wt.BOOL
    user32.SetForegroundWindow.argtypes = [wt.HWND]
    user32.SetForegroundWindow.restype = wt.BOOL
    try:
        user32.AllowSetForegroundWindow.argtypes = [wt.DWORD]
        user32.AllowSetForegroundWindow.restype = wt.BOOL
        user32.AllowSetForegroundWindow(pid)
    except AttributeError:
        pass

    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        windows: list[int] = []

        @enum_callback
        def collect_window(hwnd: int, _lparam: int) -> bool:
            window_pid = wt.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(window_pid))
            if (
                int(window_pid.value) == pid
                and user32.IsWindowVisible(hwnd)
                and user32.GetWindowTextLengthW(hwnd) > 0
            ):
                windows.append(hwnd)
            return True

        user32.EnumWindows(collect_window, 0)
        if windows:
            hwnd = windows[0]
            user32.ShowWindow(hwnd, 9)  # SW_RESTORE
            user32.BringWindowToTop(hwnd)
            user32.SetForegroundWindow(hwnd)
            if progress:
                progress("微信窗口已显示，请在微信中确认登录")
            return True
        time.sleep(0.1)
    return False


class ProcessMemory:
    """Small, read-only wrapper around a process handle."""

    def __init__(self, pid: int):
        ensure_windows()
        assert _kernel32 is not None
        _kernel32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
        _kernel32.OpenProcess.restype = wt.HANDLE
        self.pid = pid
        self.handle = _kernel32.OpenProcess(
            PROCESS_VM_READ | PROCESS_QUERY_INFORMATION, False, pid
        )
        if not self.handle:
            error = ctypes.get_last_error()
            if error == 5:
                raise PermissionError(
                    "无法只读打开微信进程。请退出工具后，以管理员身份重新运行。"
                )
            raise OSError(error, f"无法打开微信进程 PID={pid}")

    def close(self) -> None:
        if self.handle:
            assert _kernel32 is not None
            _kernel32.CloseHandle(self.handle)
            self.handle = None

    def __enter__(self) -> ProcessMemory:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def regions(self, max_region_size: int = 512 * 1024 * 1024) -> Iterator[tuple[int, int]]:
        assert _kernel32 is not None
        _kernel32.VirtualQueryEx.argtypes = [
            wt.HANDLE,
            ctypes.c_void_p,
            ctypes.POINTER(MemoryBasicInformation),
            ctypes.c_size_t,
        ]
        _kernel32.VirtualQueryEx.restype = ctypes.c_size_t
        address = 0
        while address < MAX_USER_ADDRESS:
            info = MemoryBasicInformation()
            result = _kernel32.VirtualQueryEx(
                self.handle,
                ctypes.c_void_p(address),
                ctypes.byref(info),
                ctypes.sizeof(info),
            )
            if result == 0:
                break
            base = int(info.BaseAddress or 0)
            size = int(info.RegionSize)
            protect = int(info.Protect)
            page_type = protect & 0xFF
            if (
                info.State == MEM_COMMIT
                and page_type in READABLE_PAGE_TYPES
                and not protect & PAGE_GUARD
                and page_type != PAGE_NOACCESS
                and 0 < size <= max_region_size
            ):
                yield base, size
            next_address = base + size
            if next_address <= address:
                break
            address = next_address

    def read(self, address: int, size: int) -> bytes:
        assert _kernel32 is not None
        _kernel32.ReadProcessMemory.argtypes = [
            wt.HANDLE,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_size_t,
            ctypes.POINTER(ctypes.c_size_t),
        ]
        _kernel32.ReadProcessMemory.restype = wt.BOOL
        buffer = ctypes.create_string_buffer(size)
        read_size = ctypes.c_size_t()
        ok = _kernel32.ReadProcessMemory(
            self.handle,
            ctypes.c_void_p(address),
            buffer,
            size,
            ctypes.byref(read_size),
        )
        if not ok or read_size.value == 0:
            return b""
        return buffer.raw[: read_size.value]

    def chunks(
        self,
        *,
        chunk_size: int = 8 * 1024 * 1024,
        overlap: int = 4096,
        progress: Callable[[int, int], None] | None = None,
    ) -> Iterator[tuple[int, bytes]]:
        regions = list(self.regions())
        total = sum(size for _, size in regions)
        processed = 0
        for base, size in regions:
            offset = 0
            previous = b""
            while offset < size:
                request_size = min(chunk_size, size - offset)
                current = self.read(base + offset, request_size)
                if current:
                    combined = previous + current
                    yield base + offset - len(previous), combined
                    previous = combined[-overlap:]
                else:
                    previous = b""
                offset += request_size
                processed += request_size
                if progress:
                    progress(min(processed, total), total)


_ASCII_PATH_RE = re.compile(
    rb"([A-Za-z]:\\[^\x00\r\n:]{1,1024}?\\db_storage)(?:\\|\x00)", re.IGNORECASE
)
_ASCII_MARKER = b"db_storage"
_WIDE_MARKER = "db_storage".encode("utf-16le")


def _paths_from_memory_chunk(chunk: bytes) -> set[Path]:
    found: set[Path] = set()
    # Most of WeChat's memory is unrelated to account paths. Search the
    # literal marker in C first, then parse only the bounded nearby bytes.
    # Running a backtracking path regex over every full 8 MB block dominated
    # startup time, even when the databases themselves were already cached.
    lowered = chunk.lower()
    start = 0
    while True:
        marker_index = lowered.find(_ASCII_MARKER, start)
        if marker_index < 0:
            break
        window_start = max(0, marker_index - 1028)
        window_end = min(len(chunk), marker_index + len(_ASCII_MARKER) + 1)
        for match in _ASCII_PATH_RE.finditer(chunk[window_start:window_end]):
            try:
                value = match.group(1).decode("utf-8", errors="ignore")
                found.add(Path(value))
            except (OSError, ValueError):
                continue
        start = marker_index + len(_ASCII_MARKER)

    start = 0
    while True:
        marker_index = lowered.find(_WIDE_MARKER, start)
        if marker_index < 0:
            break
        window_start = max(0, marker_index - 4096)
        window_end = min(len(chunk), marker_index + len(_WIDE_MARKER) + 32)
        for aligned_start in (window_start, window_start + 1):
            raw = chunk[aligned_start:window_end]
            if len(raw) % 2:
                raw = raw[:-1]
            decoded = raw.decode("utf-16le", errors="ignore")
            for match in re.finditer(
                r"([A-Za-z]:\\[^\x00\r\n:]{1,1024}?\\db_storage)", decoded, re.IGNORECASE
            ):
                try:
                    found.add(Path(match.group(1)))
                except (OSError, ValueError):
                    pass
        start = marker_index + len(_WIDE_MARKER)
    return found


def discover_db_paths_from_process(
    pid: int,
    progress: Callable[[int, int], None] | None = None,
) -> list[Path]:
    candidates: set[Path] = set()
    with ProcessMemory(pid) as memory:
        for _, chunk in memory.chunks(progress=progress):
            for candidate in _paths_from_memory_chunk(chunk):
                if candidate.name.lower() == "db_storage" and candidate.is_dir():
                    candidates.add(candidate.resolve())
    return sorted(candidates, key=lambda path: str(path).lower())


def _account_from_path(path: Path, source: str) -> AccountLocation | None:
    resolved = path.expanduser().resolve()
    if resolved.name.lower() == "db_storage" and resolved.is_dir():
        account = resolved.parent
    elif (resolved / "db_storage").is_dir():
        account = resolved
    else:
        return None
    return AccountLocation(account_dir=account, wxid=account.name, source=source)


def account_from_path(path: Path, source: str = "用户选择") -> AccountLocation:
    account = _account_from_path(path, source)
    if account is None:
        raise ValueError("所选目录不是微信 4.x 账号目录（缺少 db_storage）")
    return account


def _configured_xwechat_roots(home: Path) -> list[tuple[Path, str]]:
    """Read custom xwechat storage roots under home without scanning real drive roots."""
    config_dir = home / "AppData" / "Roaming" / "Tencent" / "xwechat" / "config"
    if not config_dir.is_dir():
        return []
    path_pattern = re.compile(r"[A-Za-z]:[\\/][^\x00\r\n\"<>|?*]{1,512}")
    candidates: list[tuple[Path, str]] = []
    seen: set[str] = set()
    try:
        entries = list(config_dir.iterdir())
    except OSError:
        return []
    for entry in entries:
        try:
            if not entry.is_file() or entry.stat().st_size > 256 * 1024:
                continue
            raw = entry.read_bytes()
        except OSError:
            continue
        texts = [raw.decode("utf-8", errors="ignore")]
        even = raw[: len(raw) - (len(raw) % 2)]
        if even:
            texts.append(even.decode("utf-16le", errors="ignore"))
        for text in texts:
            for match in path_pattern.finditer(text):
                value = match.group(0).strip(" \t'`,;")
                if not value:
                    continue
                try:
                    candidate = Path(value)
                    if not candidate.is_dir():
                        continue
                except (OSError, ValueError):
                    continue
                for target in (candidate, candidate / "xwechat_files"):
                    key = str(target).lower()
                    if key in seen:
                        continue
                    try:
                        if not target.is_dir():
                            continue
                    except OSError:
                        continue
                    seen.add(key)
                    candidates.append((target, "微信配置"))
    return candidates


def discover_accounts(
    *,
    include_process_memory: bool = True,
    progress: Callable[[str], None] | None = None,
) -> list[AccountLocation]:
    ensure_windows()
    home = Path.home()
    roots: list[tuple[Path, str]] = [
        (home / "Documents" / "xwechat_files", "常用目录"),
        (home / "xwechat_files", "常用目录"),
        (home / "Desktop" / "xwechat_files", "常用目录"),
    ]
    roots.extend(_configured_xwechat_roots(home))
    try:
        executable = find_weixin_executable()
    except (FileNotFoundError, OSError):
        pass
    else:
        roots.extend(
            (
                (executable.parent / "xwechat_files", "微信安装位置"),
                (executable.parent.parent / "xwechat_files", "微信安装位置"),
            )
        )
    found: dict[str, AccountLocation] = {}

    def add(account: AccountLocation | None) -> None:
        if account is None:
            return
        found[str(account.account_dir).lower()] = account

    scanned_roots: set[str] = set()
    for root, source in roots:
        root_key = str(root).lower()
        if root_key in scanned_roots:
            continue
        scanned_roots.add(root_key)
        if not root.is_dir():
            continue
        direct = _account_from_path(root, source)
        add(direct)
        for child in root.iterdir():
            if child.is_dir():
                add(_account_from_path(child, source))

    if found and progress:
        progress("已自动识别微信账号，无需选择目录")

    if include_process_memory:
        processes = list_wechat_processes()
        if processes:
            if progress:
                progress("正在从微信进程中只读识别数据目录...")
            for process in processes:
                for db_path in discover_db_paths_from_process(process.pid):
                    add(_account_from_path(db_path, "微信进程"))

    return sorted(found.values(), key=lambda item: str(item.account_dir).lower())


def select_current_account(
    accounts: Iterable[AccountLocation],
) -> AccountLocation | None:
    # Directory timestamps and saved hints are never proof of a login.
    values = {str(a.account_dir.resolve()).lower(): a for a in accounts if a.source == "微信进程"}
    return next(iter(values.values())) if len(values) == 1 else None


def read_wechat_version() -> str:
    """Best-effort version lookup via Win32 version API without spawning PowerShell."""
    ensure_windows()
    try:
        executable = find_weixin_executable()
    except (FileNotFoundError, OSError):
        return ""
    return windows_file_version(executable)


def find_weixin_executable() -> Path:
    """Locate Weixin.exe from running processes, HKCU/HKLM registry, or standard dirs."""
    ensure_windows()
    for process in list_wechat_processes():
        image_path = _process_image_path(process.pid)
        if image_path is not None:
            return image_path

    import winreg

    registry_locations = (
        (winreg.HKEY_CURRENT_USER, r"Software\Tencent\Weixin", 0),
        (winreg.HKEY_LOCAL_MACHINE, r"Software\Tencent\Weixin", getattr(winreg, "KEY_WOW64_64KEY", 0)),
        (winreg.HKEY_LOCAL_MACHINE, r"Software\Tencent\Weixin", getattr(winreg, "KEY_WOW64_32KEY", 0)),
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Tencent\Weixin", 0),
    )
    value_names = ("InstallPath", "InstallDir", "ExePath")
    for hive, subkey, view_flag in registry_locations:
        try:
            with winreg.OpenKey(hive, subkey, 0, winreg.KEY_READ | view_flag) as key:
                for value_name in value_names:
                    try:
                        raw_value, _ = winreg.QueryValueEx(key, value_name)
                    except OSError:
                        continue
                    if not isinstance(raw_value, str) or not raw_value.strip():
                        continue
                    candidate = Path(raw_value.strip().strip('"'))
                    if candidate.is_file() and candidate.name.lower() == "weixin.exe":
                        return candidate
                    if candidate.is_dir():
                        exe = candidate / "Weixin.exe"
                        if exe.is_file():
                            return exe
        except OSError:
            continue

    for env_name in ("ProgramFiles", "ProgramFiles(x86)"):
        base = os.environ.get(env_name, "").strip()
        if not base:
            continue
        candidate = Path(base) / "Tencent" / "Weixin" / "Weixin.exe"
        if candidate.is_file():
            return candidate

    raise FileNotFoundError("没有找到 Weixin.exe，请重新安装或启动一次微信。")
