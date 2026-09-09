"""ทดสอบกติกา 'แพ้ยา' โดยไม่ต้องเปิด HosXP — รันได้ทุกเครื่อง

ตรวจสองอย่างที่ตัดสินใจแทนคนไม่ได้ถ้าเขียนผิด:
    1. ข้อความแบบไหนถือว่า "แพ้ยา" (ต้องข้าม ไม่เพิ่มยาให้)
    2. ข้อความที่เขียนว่า "ปฏิเสธการแพ้ยา / ไม่มีประวัติแพ้ยา" ต้องไม่ถูกนับว่าแพ้

วิธีรัน:  python tools\\test_allergy_rules.py
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.config import load_settings          # noqa: E402
from app.robot.session import HosxpSession    # noqa: E402

CASES = [
    # (ข้อความ, ต้องถือว่าแพ้ยาไหม)
    ("รายการยาที่ผู้ป่วยแพ้ : Penicillin", True),
    ("ผู้ป่วยมีประวัติการแพ้ยา Sulfa", True),
    ("Drug Allergy : Aspirin", True),
    ("ADR : Rash", True),
    ("ปฏิเสธการแพ้ยา", False),
    ("ไม่มีประวัติแพ้ยา", False),
    ("NKDA", False),
    ("No known drug allergy", False),
    ("ปฏิเสธการแพ้อาหาร แพ้ยา Penicillin", True),   # มีทั้งสองอย่าง ต้องถือว่าแพ้
    ("ผู้ป่วยรายนี้นัดผ่าตัดวันจันทร์", False),
    ("Please confirm save", False),
    ("No Item", False),
    ("Someone using this patient record", False),
    ("ตรวจพบรายการยาที่สั่ง ผู้ป่วยได้รับแล้วจาก OPD Visit ก่อน Admit", False),
    ("แสดงรายการยาที่ผู้ป่วยแพ้ที่บันทึกไว้", True),
    ("ประวัติการแพ้ยา", True),
    ("Rx-Queue : 3 / Select new patient ?", False),
    ("ต้องการลบใบสั่งยาหรือไม่", False),
    ("ยาที่แพ้ : Ibuprofen", True),
]


def main() -> int:
    s = HosxpSession.__new__(HosxpSession)          # ไม่ต้องต่อ HosXP แค่ใช้กติกาใน settings
    s.robot_cfg = load_settings().get("robot", {})

    bad = 0
    for text, want in CASES:
        got = s.allergy_hit(text)
        flag = "ok  " if got == want else "ผิด "
        if got != want:
            bad += 1
        print(f"{flag} แพ้ยา={str(got):5} (ควรเป็น {want})  {text[:60]}")

    print()
    if bad:
        print(f"ไม่ผ่าน {bad} เคส — แก้ regex ที่ robot.popups.allergy ใน config/default_settings.json")
    else:
        print(f"ผ่านครบทั้ง {len(CASES)} เคส")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
