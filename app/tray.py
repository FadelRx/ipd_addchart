"""ไอคอน System Tray (มุมขวาล่างของ Windows) สำหรับ IPDaddChart

ช่วยให้ผู้ใช้รู้ว่าโปรแกรมเปิดรออยู่เบื้องหลัง กดดับเบิลคลิกเพื่อเปิดหน้าเว็บ
หรือคลิกขวาเพื่อเปิดหน้าตั้งค่า / ปิดโปรแกรมได้อย่างปลอดภัยโดยไม่ต้องเปิด Task Manager
ใช้ win32gui ที่มีอยู่แล้วจาก pywin32 (ไม่ต้องลงไลบรารีเพิ่ม)
"""
import threading
import webbrowser

WM_TRAY = 0x0400 + 20
ID_OPEN = 1001
ID_SETTINGS = 1002
ID_EXIT = 1003


def start_tray(url: str, on_exit=None):
    """รันไอคอน System Tray ใน daemon thread — ถ้าสร้างไม่ได้จะข้ามไปอย่างเงียบ ๆ"""
    def _run():
        try:
            import win32con
            import win32gui
        except Exception:
            return

        hwnd = None
        nid = None

        def _open(path: str = ""):
            try:
                webbrowser.open(url.rstrip("/") + path)
            except Exception:
                pass

        def _wnd_proc(h, msg, wp, lp):
            if msg == WM_TRAY:
                if lp == win32con.WM_LBUTTONDBLCLK:
                    _open("")
                elif lp == win32con.WM_RBUTTONUP:
                    menu = win32gui.CreatePopupMenu()
                    win32gui.AppendMenu(menu, win32con.MF_STRING, ID_OPEN, "เปิดหน้าเว็บ IPDaddChart")
                    win32gui.AppendMenu(menu, win32con.MF_STRING, ID_SETTINGS, "ตั้งค่า")
                    win32gui.AppendMenu(menu, win32con.MF_SEPARATOR, 0, "")
                    win32gui.AppendMenu(menu, win32con.MF_STRING, ID_EXIT, "ออกจากโปรแกรม")
                    pos = win32gui.GetCursorPos()
                    try:
                        win32gui.SetForegroundWindow(h)
                    except Exception:
                        pass
                    win32gui.TrackPopupMenu(
                        menu, win32con.TPM_LEFTALIGN | win32con.TPM_BOTTOMALIGN,
                        pos[0], pos[1], 0, h, None,
                    )
                    win32gui.PostMessage(h, win32con.WM_NULL, 0, 0)
                    win32gui.DestroyMenu(menu)
                return 0
            if msg == win32con.WM_COMMAND:
                cmd = wp & 0xFFFF
                if cmd == ID_OPEN:
                    _open("")
                elif cmd == ID_SETTINGS:
                    _open("/settings")
                elif cmd == ID_EXIT:
                    try:
                        if nid:
                            win32gui.Shell_NotifyIcon(win32gui.NIM_DELETE, (h, 0))
                    except Exception:
                        pass
                    win32gui.DestroyWindow(h)
                    if callable(on_exit):
                        on_exit()
                return 0
            if msg == win32con.WM_DESTROY:
                win32gui.PostQuitMessage(0)
                return 0
            return win32gui.DefWindowProc(h, msg, wp, lp)

        try:
            wc = win32gui.WNDCLASS()
            hinst = wc.hInstance = win32gui.GetModuleHandle(None)
            wc.lpszClassName = "IPDaddChartTrayWindow"
            wc.lpfnWndProc = _wnd_proc
            try:
                win32gui.RegisterClass(wc)
            except Exception:
                pass
            hwnd = win32gui.CreateWindow(
                wc.lpszClassName, "IPDaddChart", 0, 0, 0, 0, 0, 0, 0, hinst, None
            )
            hicon = None
            try:
                from pathlib import Path
                from . import config

                ico_path = (
                    config.RESOURCE_DIR / "app" / "static" / "app.ico"
                    if config.FROZEN
                    else Path(__file__).resolve().parent / "static" / "app.ico"
                )
                if ico_path.exists():
                    hicon = win32gui.LoadImage(
                        0, str(ico_path), win32con.IMAGE_ICON, 0, 0,
                        win32con.LR_LOADFROMFILE | win32con.LR_DEFAULTSIZE,
                    )
            except Exception:
                hicon = None
            if not hicon:
                hicon = win32gui.LoadIcon(0, win32con.IDI_APPLICATION)
            flags = win32gui.NIF_ICON | win32gui.NIF_MESSAGE | win32gui.NIF_TIP
            nid = (hwnd, 0, flags, WM_TRAY, hicon, "IPDaddChart — ดับเบิลคลิกเพื่อเปิดหน้าเว็บ")
            win32gui.Shell_NotifyIcon(win32gui.NIM_ADD, nid)
            win32gui.PumpMessages()
        except Exception:
            pass
        finally:
            try:
                if hwnd:
                    win32gui.Shell_NotifyIcon(win32gui.NIM_DELETE, (hwnd, 0))
            except Exception:
                pass

    t = threading.Thread(target=_run, name="ipd-tray", daemon=True)
    t.start()
    return t
