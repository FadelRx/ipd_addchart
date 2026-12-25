"""ตัวช่วยเกี่ยวกับ Windows — เช็คสิทธิ์แอดมิน, ตรวจหน้าต่าง HosXP, และตั้งเปิดอัตโนมัติ

HosXP (hosmy.exe) ประกาศ requireAdministrator ไว้ในตัวโปรแกรม จึงรันด้วยสิทธิ์สูงเสมอ
Windows จะบล็อกไม่ให้โปรเซสสิทธิ์ต่ำส่งคีย์บอร์ด/เมาส์ไปยังหน้าต่างของโปรเซสสิทธิ์สูง (UIPI)
ดังนั้นโปรแกรมนี้ต้องรันแบบ Run as administrator ไม่งั้นโรบอทจะกดอะไรไม่เข้าเลยโดยไม่มี error
"""
import ctypes
from ctypes import wintypes
import os
from pathlib import Path
import re
import subprocess
import sys

TASK_NAME = "IPDaddChart"


def is_elevated() -> bool:
    try:
        shell32 = ctypes.WinDLL("shell32", use_last_error=True)
        shell32.IsUserAnAdmin.argtypes = []
        shell32.IsUserAnAdmin.restype = ctypes.c_int
        return bool(shell32.IsUserAnAdmin())
    except Exception:
        return False


ELEVATION_HELP = (
    "โปรแกรมนี้ไม่ได้รันด้วยสิทธิ์ผู้ดูแลระบบ แต่ HosXP บังคับให้ใช้สิทธิ์ผู้ดูแลระบบ "
    "ทำให้เปิดโปรแกรมไม่ได้ และถึงเปิดค้างไว้เองก็สั่งคีย์บอร์ด/เมาส์เข้าไปไม่ได้ (Windows บล็อก) "
    "— ปิดหน้าต่างนี้แล้วเปิดใหม่ (จะมีหน้าต่าง UAC ขึ้นให้กด Yes) "
    "หรือคลิกขวาที่ไฟล์โปรแกรมแล้วเลือก Run as administrator"
)


def check_hosxp_windows(robot_cfg: dict) -> dict:
    """ตรวจแบบเบา ๆ ว่าเปิด HosXP และหน้า IPD Medication Profile ค้างไว้หรือยัง (ไม่แย่งโฟกัส)"""
    if sys.platform != "win32":
        return {"hosxp_main": False, "ipd_form": False}

    main_spec = (robot_cfg or {}).get("main_window", {})
    ipd_spec = (robot_cfg or {}).get("ipd_form", {})
    main_cls = str(main_spec.get("class_name") or "TMainForm")
    main_re = re.compile(str(main_spec.get("title_re") or ".*HOSxP.*"), re.IGNORECASE)
    ipd_cls = str(ipd_spec.get("class_name") or "TIPDRxForm")
    ipd_re = re.compile(str(ipd_spec.get("title_re") or ".*IPD Medication Profile.*"), re.IGNORECASE)

    found = {"hosxp_main": False, "ipd_form": False}
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        cls_buf = ctypes.create_unicode_buffer(256)
        title_buf = ctypes.create_unicode_buffer(512)

        def _cb(hwnd, _lp):
            if not user32.IsWindowVisible(hwnd):
                return True
            user32.GetClassNameW(hwnd, cls_buf, 256)
            cls = cls_buf.value
            if cls == main_cls or cls == ipd_cls:
                user32.GetWindowTextW(hwnd, title_buf, 512)
                title = title_buf.value
                if cls == main_cls and main_re.search(title):
                    found["hosxp_main"] = True
                if cls == ipd_cls and ipd_re.search(title):
                    found["ipd_form"] = True
            return not (found["hosxp_main"] and found["ipd_form"])

        user32.EnumWindows(WNDENUMPROC(_cb), 0)
    except Exception:
        pass
    return found


def autostart_status() -> bool:
    """เช็คว่าตั้ง Scheduled Task ให้เปิดโปรแกรมเองตอนล็อกอินไว้หรือยัง"""
    if sys.platform != "win32":
        return False
    try:
        r = subprocess.run(
            ["schtasks", "/Query", "/TN", TASK_NAME],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=0x08000000,  # CREATE_NO_WINDOW
            timeout=5,
        )
        return r.returncode == 0
    except Exception:
        return False


def _create_desktop_shortcut(port: int) -> str:
    try:
        desk = Path(os.path.expandvars("%USERPROFILE%")) / "Desktop"
        if desk.exists():
            lnk = desk / "IPDaddChart.url"
            lnk.write_text(f"[InternetShortcut]\r\nURL=http://127.0.0.1:{port}\r\n", encoding="ascii")
            return str(lnk)
    except Exception:
        pass
    return ""


def set_autostart(enable: bool, port: int = 8770) -> dict:
    """เปิด/ปิดการรันโปรแกรมอัตโนมัติตอนล็อกอิน (รองรับทั้งไฟล์ .exe และรันจากซอร์ส)"""
    if sys.platform != "win32":
        raise RuntimeError("รองรับเฉพาะบน Windows เท่านั้น")
    if not is_elevated():
        raise RuntimeError("ต้องรันโปรแกรมด้วยสิทธิ์ผู้ดูแลระบบก่อนจึงจะตั้งค่าเปิดอัตโนมัติได้")

    flags = 0x08000000  # CREATE_NO_WINDOW
    if not enable:
        subprocess.run(
            ["schtasks", "/Delete", "/TN", TASK_NAME, "/F"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=flags,
            timeout=10,
        )
        return {"ok": True, "enabled": False, "message": "ยกเลิกการเปิดอัตโนมัติแล้ว"}

    from . import config

    if config.FROZEN:
        exe = str(Path(sys.executable).resolve())
        arg = "--background"
        workdir = str(config.BASE_DIR)
    else:
        pyw = config.BASE_DIR / "venv" / "Scripts" / "pythonw.exe"
        exe = str(pyw if pyw.exists() else Path(sys.executable).resolve())
        arg = f"-m uvicorn app.main:app --host 127.0.0.1 --port {int(port)}"
        workdir = str(config.BASE_DIR)

    # ใช้ PowerShell สร้าง Task ด้วย RunLevel Highest (ไม่เด้ง UAC ตอนเปิดเครื่อง)
    def _ps_quote(s: str) -> str:
        return "'" + s.replace("'", "''") + "'"

    ps_script = (
        "$ErrorActionPreference = 'Stop'; "
        "$id = [Security.Principal.WindowsIdentity]::GetCurrent().Name; "
        f"$act = New-ScheduledTaskAction -Execute {_ps_quote(exe)} -Argument {_ps_quote(arg)} -WorkingDirectory {_ps_quote(workdir)}; "
        "$trg = New-ScheduledTaskTrigger -AtLogOn -User $id; "
        "$prc = New-ScheduledTaskPrincipal -UserId $id -LogonType InteractiveToken -RunLevel Highest; "
        "$set = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries "
        "-StartWhenAvailable -ExecutionTimeLimit ([TimeSpan]::Zero) -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1); "
        f"if (Get-ScheduledTask -TaskName {_ps_quote(TASK_NAME)} -ErrorAction SilentlyContinue) {{ "
        f"Unregister-ScheduledTask -TaskName {_ps_quote(TASK_NAME)} -Confirm:$false }}; "
        f"Register-ScheduledTask -TaskName {_ps_quote(TASK_NAME)} -Action $act -Trigger $trg -Principal $prc -Settings $set "
        "-Description 'เปิด IPDaddChart ไว้ให้พร้อมใช้งานทุกครั้งที่ล็อกอิน' | Out-Null"
    )
    r = subprocess.run(
        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps_script],
        capture_output=True,
        text=True,
        creationflags=flags,
        timeout=20,
    )
    if r.returncode != 0:
        err = (r.stderr or r.stdout or "สร้าง Scheduled Task ไม่สำเร็จ").strip()
        raise RuntimeError(err)

    shortcut = _create_desktop_shortcut(port)
    msg = "ตั้งให้เปิดเองตอนเปิดเครื่องแล้ว"
    if shortcut:
        msg += " + สร้างไอคอน IPDaddChart บนหน้าจอแล้ว"
    return {"ok": True, "enabled": True, "message": msg}
