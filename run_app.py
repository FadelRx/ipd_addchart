"""จุดเริ่มโปรแกรมสำหรับไฟล์ .exe ไฟล์เดียว

โหมดการทำงาน:
    IPDaddChart.exe                 -> เปิดเซิร์ฟเวอร์ + ไอคอน Tray + เปิดเบราว์เซอร์ให้
                                       (ถ้าเปิดอยู่แล้ว จะเปิดหน้าเว็บเดิมให้เลยโดยไม่พัง)
    IPDaddChart.exe --background    -> เปิดเซิร์ฟเวอร์ + ไอคอน Tray โดยไม่เด้งเบราว์เซอร์ (ใช้กับ Autostart)
    IPDaddChart.exe --overlay <url> -> ทำตัวเป็นแถบความคืบหน้าลอยเหนือ HosXP
                                       (ตัวโปรแกรมเรียกตัวเองด้วยโหมดนี้ ไม่ต้องมี python.exe แยก)

หมายเหตุ: ไฟล์นี้ถูกแพ็กแบบ --noconsole จึงไม่มีหน้าต่างดำให้เห็น error
ทุกความผิดพลาดตอนเริ่มโปรแกรมจึงต้องเด้งเป็นกล่องข้อความ + เขียนลงไฟล์ ไม่งั้นผู้ใช้จะงงว่าทำไมไม่ขึ้นอะไรเลย
"""
import os
import socket
import sys
import threading
import time
import traceback


def _ensure_std_streams() -> None:
    """แพ็กแบบไม่มีหน้าต่างคอนโซล (--noconsole) ทำให้ sys.stdout/sys.stderr เป็น None

    ไลบรารีจำนวนมากถือว่าสองตัวนี้ต้องมีเสมอ — uvicorn เรียก sys.stdout.isatty()
    ตอนตั้งค่า log จึงพังทันทีที่เปิดโปรแกรม (เจอจริงตอนดับเบิลคลิกไฟล์ exe ครั้งแรก)
    ต้องเปลี่ยนเป็นไฟล์จริงก่อนแตะอะไรทั้งสิ้น
    """
    if sys.stdout is not None and sys.stderr is not None:
        return
    stream = None
    try:
        from app.config import DATA_DIR

        DATA_DIR.mkdir(parents=True, exist_ok=True)
        stream = open(DATA_DIR / "app.log", "a", encoding="utf-8", buffering=1)
    except Exception:
        try:
            import os

            stream = open(os.devnull, "w")
        except Exception:
            return
    if sys.stdout is None:
        sys.stdout = stream
    if sys.stderr is None:
        sys.stderr = stream


def _message_box(title: str, text: str) -> None:
    try:
        import ctypes

        ctypes.WinDLL("user32", use_last_error=True).MessageBoxW(None, text, title, 0x10)
    except Exception:
        pass


def _write_startup_log(text: str) -> str:
    try:
        from app.config import DATA_DIR

        DATA_DIR.mkdir(parents=True, exist_ok=True)
        p = DATA_DIR / "startup_error.txt"
        p.write_text(text, encoding="utf-8")
        return str(p)
    except Exception:
        return "(เขียนไฟล์ log ไม่ได้)"


def _is_port_open(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.5):
            return True
    except OSError:
        return False


def _open_browser_later(url: str, delay: float = 2.0) -> None:
    def go():
        time.sleep(delay)
        try:
            import webbrowser

            webbrowser.open(url)
        except Exception:
            pass

    threading.Thread(target=go, daemon=True).start()


def main() -> int:
    _ensure_std_streams()   # ต้องทำก่อนทุกอย่าง ไม่งั้น uvicorn/tkinter พังตั้งแต่ยังไม่เริ่ม
    argv = sys.argv[1:]

    # --- โหมดแถบความคืบหน้า (โปรแกรมเรียกตัวเอง) ---
    if argv and argv[0] == "--overlay":
        from app.overlay import main as overlay_main

        return overlay_main(argv[1] if len(argv) > 1 else "http://127.0.0.1:8770/api/status")

    background = "--background" in argv

    # --- โหมดปกติ: เปิดเซิร์ฟเวอร์ ---
    from app.config import CONFIG_DIR, DATA_DIR, load_settings

    # สร้างโฟลเดอร์ที่ต้องเขียนไว้ข้าง .exe ตั้งแต่รอบแรก
    for d in (DATA_DIR, CONFIG_DIR):
        d.mkdir(parents=True, exist_ok=True)

    settings = load_settings()
    port = int(settings.get("server", {}).get("port", 8770))
    url = f"http://127.0.0.1:{port}"

    # ถ้าโปรแกรมเปิดอยู่เบื้องหลังแล้ว (เช่น จาก Autostart หรือเผลอกดซ้ำ) -> เปิดหน้าเว็บเดิมให้เลย
    if _is_port_open(port):
        if not background:
            try:
                import webbrowser

                webbrowser.open(url)
            except Exception:
                pass
        return 0

    return _serve(url, port, background=background)


def _serve(url: str, port: int, background: bool = False) -> int:
    from app.winutil import ELEVATION_HELP, is_elevated

    if not is_elevated() and not background:
        threading.Thread(
            target=_message_box, args=("IPDaddChart — สิทธิ์ไม่พอ", ELEVATION_HELP), daemon=True
        ).start()

    import uvicorn

    from app.main import app
    from app.tray import start_tray

    cfg = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    server = uvicorn.Server(cfg)

    def _request_exit():
        server.should_exit = True

        def _force():
            # ถ้าเบราว์เซอร์เปิด keep-alive ค้างไว้ uvicorn บน Windows อาจไม่ยอมปิดทันที
            time.sleep(2.5)
            server.force_exit = True
            time.sleep(1.5)
            try:
                from app.runner import manager

                manager.shutdown(timeout=15)
            except Exception:
                pass
            os._exit(0)

        threading.Thread(target=_force, daemon=True).start()

    start_tray(url, on_exit=_request_exit)
    if not background:
        _open_browser_later(url)
    server.run()
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except SystemExit:
        raise
    except Exception:
        detail = traceback.format_exc()
        path = _write_startup_log(detail)
        _message_box(
            "IPDaddChart เปิดไม่สำเร็จ",
            f"{detail.strip().splitlines()[-1]}\n\nรายละเอียดทั้งหมดอยู่ที่\n{path}",
        )
        sys.exit(1)
