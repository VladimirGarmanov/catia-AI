"""Private CNEXT process in a kill-on-close Windows Job Object."""

import os
import subprocess
import uuid
from pathlib import Path

from .common import require


def executable(cfg):
    if cfg.get("cnext"):
        path = Path(cfg["cnext"])
    else:
        import winreg
        import ctypes
        import ctypes.wintypes as wt

        with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, r"CATIA.Application\CLSID") as k:
            clsid = winreg.QueryValueEx(k, None)[0]
        with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, "CLSID\\" + clsid + r"\LocalServer32") as k:
            cmd = winreg.QueryValueEx(k, None)[0]
        argc = ctypes.c_int()
        parse = ctypes.windll.shell32.CommandLineToArgvW
        parse.argtypes = [wt.LPCWSTR, ctypes.POINTER(ctypes.c_int)]
        parse.restype = ctypes.POINTER(wt.LPWSTR)
        argv = parse(cmd, ctypes.byref(argc))
        try:
            path = Path(argv[0])
        finally:
            ctypes.windll.kernel32.LocalFree(ctypes.cast(argv, ctypes.c_void_p))
        if not path.is_file():
            pos = cmd.lower().find("cnext.exe")
            if pos >= 0:
                path = Path(cmd[: pos + 9].strip('"'))
    require(path.is_file() and path.name.lower() == "cnext.exe", "cnext_path_required", path)
    return path


class Session:
    def __init__(self, cfg):
        import win32api, win32job, win32process

        exe = executable(cfg)
        version = win32api.GetFileVersionInfo(str(exe), "\\")
        ms, ls = version["FileVersionMS"], version["FileVersionLS"]
        build = ".".join(str(v) for v in (ms >> 16, ms & 65535, ls >> 16, ls & 65535))
        require(
            not cfg.get("required_cnext_version") or build == cfg["required_cnext_version"],
            "catia_version_mismatch",
            build,
        )
        cfg["native_environment"] = {"cnext": str(exe), "file_version": build}
        self.nonce = uuid.uuid4().hex
        self.job = win32job.CreateJobObject(None, None)
        limits = win32job.QueryInformationJobObject(
            self.job, win32job.JobObjectExtendedLimitInformation
        )
        limits["BasicLimitInformation"]["LimitFlags"] |= win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        win32job.SetInformationJobObject(
            self.job, win32job.JobObjectExtendedLimitInformation, limits
        )
        command = subprocess.list2cmdline([str(exe), *cfg.get("catia_args", [])])
        env = dict(os.environ, CADFARM_SESSION=self.nonce)
        handle, thread, self.pid, _ = win32process.CreateProcess(
            str(exe),
            command,
            None,
            None,
            False,
            4 | 0x400,
            env,
            str(exe.parent),
            win32process.STARTUPINFO(),
        )
        try:
            win32job.AssignProcessToJobObject(self.job, handle)
            win32process.ResumeThread(thread)
        except BaseException:
            win32api.TerminateProcess(handle, 2)
            self.job.Close()
            raise
        finally:
            thread.Close()
        self.handle = handle

    def dialogs(self):
        import win32gui, win32process

        found = []

        def visit(hwnd, unused):
            if (
                win32process.GetWindowThreadProcessId(hwnd)[1] == self.pid
                and win32gui.IsWindowVisible(hwnd)
                and win32gui.GetClassName(hwnd) == "#32770"
            ):
                found.append(win32gui.GetWindowText(hwnd)[:150])
            return True

        win32gui.EnumWindows(visit, None)
        return found

    def close(self):
        import win32event

        self.job.Close()
        require(
            win32event.WaitForSingleObject(self.handle, 10000) == 0, "catia_exit_unknown", self.pid
        )
        self.handle.Close()
