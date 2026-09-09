"""ทดสอบว่างานไม่หยุดกลางคัน + สรุปตอนจบถูกต้อง — โดยไม่ต้องเปิด HosXP

จำลองผลลัพธ์ของ run_patient() ทีละคนให้ครบทุกแบบที่เคยทำให้ "งานหยุด" มาก่อน
แล้วตรวจว่า:
    1. งานเดินจนครบทุกคน ไม่หยุดกลางทาง
    2. คนที่เจอคำเตือนแพ้ยา ถูกข้ามและไปโผล่ในสรุปตอนจบ
    3. คนที่กดบันทึกไปแล้วแต่ไม่รู้ผล ไม่ถูกลองใหม่ (กันยาออกซ้ำ)
    4. คนที่พลาดแบบกู้หน้าจอได้ ถูกลองใหม่อีกครั้ง

วิธีรัน:  venv\\Scripts\\python.exe tools\\test_runner_flow.py
"""
import os
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

try:  # หน้าต่างคำสั่งของ Windows เป็น cp874 ซึ่งพิมพ์อักขระอย่าง '·' ไม่ได้
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

from app import db, runner                        # noqa: E402
from app.robot import ipd_addmed, session as sess # noqa: E402

SETTINGS = {
    "robot": {
        "ipd_form": {"patient_key": "hn"},
        "timing": {"between_patients": 0.0},
        "circuit_breaker": {"pause_after_fails": 99, "pause_seconds": 0, "abort_after_fails": 0},
        "recovery": {"max_attempts_per_patient": 2, "recover_tries": 1, "orphan_wait_seconds": 1},
        "dedup_window_hours": 6,
    },
    "server": {"show_overlay": False},
}

# สคริปต์ผลลัพธ์ต่อ HN: รายการของสิ่งที่ run_patient จะทำในการเรียกครั้งที่ 1, 2, ...
SCRIPT = {
    "1001": ["ok"],
    "1002": ["allergy"],                       # หน้าต่างแจ้งแพ้ยา -> ข้าม + เข้าสรุป
    "1003": ["ok"],
    "1004": ["ambiguous"],                     # บันทึกแล้วไม่รู้ผล -> ห้ามลองใหม่ แต่ต้องไปคนถัดไปต่อ
    "1005": ["stepfail", "ok"],                # พลาดครั้งแรก กู้หน้าจอได้ -> ลองใหม่แล้วผ่าน
    "1006": ["needshuman", "needshuman"],      # กล่องที่ไม่รู้จัก -> ลองครบแล้วข้ามไปคนถัดไป
    "1007": ["review"],                        # ยาตีกัน -> ติดธงต้องตรวจเอง แล้วไปต่อ
    "1008": ["timeout", "ok"],                 # HosXP ค้าง -> รอคำสั่งค้างจบ กู้หน้าจอ แล้วลองใหม่
    "1009": ["chartdirty", "ok"],              # ชาร์ตค้าง -> กดเลือกใหม่ทิ้งของค้าง แล้วลองใหม่
    "1010": ["noteallergy"],                   # Note เขียนเรื่องแพ้ยา -> ข้าม + เข้าสรุป
    "1011": ["boom"],                          # ข้อผิดพลาดไม่คาดคิด -> ต้องไม่ทำให้ทั้งงานตาย
    "1012": ["ok"],                            # คนสุดท้ายต้องได้คีย์ พิสูจน์ว่างานไม่หยุดกลางทาง
}

calls = {}


class FakeSession:
    poisoned = False

    def __init__(self, settings, log):
        self.log = log

    def connect(self):
        pass

    def ensure_ipd_form(self):
        return object()

    def try_recover_from_timeout(self, wait_seconds=0, poll=0):
        self.poisoned = False
        return True


def fake_run_patient(session, patient, dry_run, cancel_check):
    hn = patient["hn"]
    n = calls.get(hn, 0)
    calls[hn] = n + 1
    steps = SCRIPT[hn]
    what = steps[min(n, len(steps) - 1)]
    if what == "ok":
        return f"เพิ่ม chart ยาและบันทึกสำเร็จ — HN {hn}"
    if what == "allergy":
        raise sess.PopupSkipPatient("พบคำเตือนเรื่องแพ้ยา", reason="แพ้ยา")
    if what == "noteallergy":
        raise sess.PopupSkipPatient("Note เข้าข่ายแพ้ยา", reason="แพ้ยา (จาก Note)")
    if what == "review":
        raise sess.PopupReviewPatient("ยาตีกัน ต้องให้เภสัชกรอ่านเอง", reason="ยาตีกัน")
    if what == "ambiguous":
        raise ipd_addmed.AmbiguousSaveError("กดบันทึกแล้วแต่ไม่พบกล่องยืนยัน")
    if what == "chartdirty":
        raise ipd_addmed.ChartDirtyError("มีชาร์ตค้างที่ยังไม่บันทึก")
    if what == "stepfail":
        raise ipd_addmed.StepFailed("ไม่พบกรอบเลือกคนไข้")
    if what == "needshuman":
        raise sess.PopupNeedsHuman("เจอ dialog ที่ยังไม่รู้จัก")
    if what == "timeout":
        raise sess.StepTimeout("ขั้นตอนค้างเกินเวลา")
    raise ValueError("พังแบบไม่คาดคิด")


def main() -> int:
    tmp = tempfile.mkdtemp(prefix="ipdadd_test_")
    db.DB_PATH = os.path.join(tmp, "test.db")
    db.init_db()

    runner.load_settings = lambda: SETTINGS
    sess.HosxpSession = FakeSession
    ipd_addmed.run_patient = fake_run_patient
    ipd_addmed.recover_screen = lambda session, why="": True
    sess.orphan_threads_alive = lambda: 0

    patients = [
        {"hn": hn, "an": f"69{hn}", "ptname": f"ผู้ป่วยทดสอบ {hn}"} for hn in sorted(SCRIPT)
    ]
    mgr = runner.JobManager()
    run_id = mgr.start(patients, dry_run=False, source="test", operator="test")

    for _ in range(300):
        if not mgr.is_running():
            break
        time.sleep(0.1)
    st = mgr.status()

    problems = []
    if mgr.is_running():
        problems.append("งานยังไม่จบภายในเวลาที่รอ")
    keyed = sorted(calls)
    if keyed != sorted(SCRIPT):
        problems.append(f"มีคนไม่ถูกแตะเลย: {sorted(set(SCRIPT) - set(calls))}")
    if calls.get("1004") != 1:
        problems.append("คนที่ 'บันทึกแล้วไม่รู้ผล' ถูกลองใหม่ — เสี่ยงยาออกซ้ำ")
    if calls.get("1005") != 2:
        problems.append("คนที่พลาดแล้วกู้หน้าจอได้ ไม่ถูกลองใหม่")
    if st.get("ok") != 6:
        problems.append(f"จำนวนสำเร็จควรเป็น 6 แต่ได้ {st.get('ok')}")
    if st.get("allergy") != 2:
        problems.append(f"จำนวนคนที่ข้ามเพราะแพ้ยาควรเป็น 2 แต่ได้ {st.get('allergy')}")

    text = "\n".join(st.get("summary") or [])
    for hn in ("1002", "1010"):
        if hn not in text:
            problems.append(f"HN {hn} (แพ้ยา) ไม่อยู่ในสรุปตอนจบ")
    run = db.get_run(run_id)
    if run and run["status"] == "error" and "กันคีย์ซ้ำ" not in (run["message"] or ""):
        problems.append(f"งานจบด้วยสถานะ error โดยไม่ควร: {run['message']}")

    print("จำนวนครั้งที่เรียกต่อคน:", calls)
    print()
    print("\n".join(st.get("summary") or []))
    print()
    if problems:
        print("ไม่ผ่าน:")
        for x in problems:
            print("  -", x)
        return 1
    print("ผ่านทุกข้อ — งานเดินจนครบทุกคน ไม่หยุดกลางทาง และสรุปตอนจบครบ")
    return 0


if __name__ == "__main__":
    sys.exit(main())
