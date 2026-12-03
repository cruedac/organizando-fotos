"""Safe process identity and termination helpers for discovery workers."""
from __future__ import annotations

import os
import subprocess
import sys
import sysconfig
import threading
import time
import uuid

WORKER_OWNER_TOKEN = str(uuid.uuid4())
_process_registry_lock = threading.Lock()
_process_registry = {}


def worker_python_executable(environment):
    executable = sys.executable
    if os.name == 'nt':
        base = getattr(sys, '_base_executable', None)
        if base and os.path.normcase(os.path.abspath(base)) != os.path.normcase(os.path.abspath(executable)):
            executable = base
            package_paths = [sysconfig.get_path('purelib'), sysconfig.get_path('platlib')]
            package_paths.append(environment.get('PYTHONPATH'))
            environment['PYTHONPATH'] = os.pathsep.join(path for path in package_paths if path)
    return executable


def process_start_identity(pid: int) -> int | None:
    if not isinstance(pid, int) or pid <= 0:
        return None
    if os.name == 'nt':
        import ctypes
        from ctypes import wintypes

        class FileTime(ctypes.Structure):
            _fields_ = [
                ('dwLowDateTime', wintypes.DWORD),
                ('dwHighDateTime', wintypes.DWORD),
            ]

        kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
        open_process = kernel32.OpenProcess
        open_process.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        open_process.restype = wintypes.HANDLE
        kernel32.GetProcessTimes.argtypes = [
            wintypes.HANDLE,
            ctypes.POINTER(FileTime),
            ctypes.POINTER(FileTime),
            ctypes.POINTER(FileTime),
            ctypes.POINTER(FileTime),
        ]
        kernel32.GetProcessTimes.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
        handle = open_process(0x1000, False, pid)
        if not handle:
            return None
        creation = FileTime()
        exit_time = FileTime()
        kernel_time = FileTime()
        user_time = FileTime()
        try:
            if not kernel32.GetProcessTimes(
                handle,
                ctypes.byref(creation),
                ctypes.byref(exit_time),
                ctypes.byref(kernel_time),
                ctypes.byref(user_time),
            ):
                return None
            return (creation.dwHighDateTime << 32) | creation.dwLowDateTime
        finally:
            kernel32.CloseHandle(handle)

    try:
        with open('/proc/{}/stat'.format(pid), 'r', encoding='ascii') as stat_file:
            fields = stat_file.read().rsplit(')', 1)[1].split()
        return int(fields[19])
    except (OSError, ValueError, IndexError):
        return None


def process_identity_matches(pid: int | None, expected_start: int | None) -> bool:
    if not pid or not expected_start:
        return False
    return process_start_identity(pid) == expected_start


def process_is_running(pid: int | None, expected_start: int | None) -> bool | None:
    if not pid or not expected_start:
        return None
    with _process_registry_lock:
        process = _process_registry.get(pid)
    if process is not None and process.poll() is None:
        return True
    current_identity = process_start_identity(pid)
    if current_identity is None:
        if os.name == 'nt':
            import ctypes

            # ERROR_INVALID_PARAMETER is OpenProcess's missing-PID result.
            # Other failures do not establish that the saved worker exited.
            return False if ctypes.get_last_error() == 87 else None
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return None
        except OSError:
            return None
        return None
    return current_identity == expected_start


def wait_for_process_exit(
    pid: int,
    expected_start: int,
    timeout: float,
) -> bool:
    with _process_registry_lock:
        process = _process_registry.get(pid)
    if process is not None:
        try:
            process.wait(timeout=timeout)
            return True
        except subprocess.TimeoutExpired:
            return False
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        state = process_is_running(pid, expected_start)
        if state is False:
            return True
        if state is None:
            return False
        time.sleep(0.05)
    return process_is_running(pid, expected_start) is False


def terminate_process(pid: int, expected_start: int, timeout: float = 5.0) -> bool:
    """Terminate only a process whose creation identity matches the saved PID."""
    with _process_registry_lock:
        process = _process_registry.get(pid)
    if process is not None:
        if process.poll() is None:
            process.terminate()
        try:
            process.wait(timeout=timeout)
            return process.poll() is not None
        except subprocess.TimeoutExpired:
            process.kill()
            try:
                process.wait(timeout=timeout)
                return process.poll() is not None
            except subprocess.TimeoutExpired:
                return False

    state = process_is_running(pid, expected_start)
    if state is False:
        return True
    if state is None:
        return False
    if os.name == 'nt':
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
        open_process = kernel32.OpenProcess
        open_process.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        open_process.restype = wintypes.HANDLE
        handle = open_process(0x0001 | 0x00100000 | 0x1000, False, pid)
        if not handle:
            return False
        try:
            state = process_is_running(pid, expected_start)
            if state is False:
                return True
            if state is None:
                return False
            if not kernel32.TerminateProcess(handle, 1):
                return False
            return kernel32.WaitForSingleObject(handle, int(timeout * 1000)) == 0
        finally:
            kernel32.CloseHandle(handle)

    import signal
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        return True
    except OSError:
        return False

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        state = process_is_running(pid, expected_start)
        if state is False:
            return True
        if state is None:
            return False
        time.sleep(0.05)
    try:
        os.kill(pid, signal.SIGKILL)
    except ProcessLookupError:
        return True
    except OSError:
        return False
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not process_identity_matches(pid, expected_start):
            return True
        time.sleep(0.05)
    return False
