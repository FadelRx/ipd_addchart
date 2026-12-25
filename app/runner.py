"""JobManager — รันงานคีย์ยาใน background thread เดียว พร้อม cancel / circuit breaker / กันคีย์ซ้ำ"""
import threading
import traceback

from . import db
from .config import load_settings
from .patients import dedup_key, is_done, needs_review, norm_id


class JobManager:
    def __init__(self):
        self._lock = threading.Lock()
        self._thread = None
        self._cancel = threading.Event()
        self._state = {"running": False}
        self._blocked = ""  # เหตุผลที่ห้ามรันงานใหม่จนกว่าจะรีสตาร์ตโปรแกรม
        self._overlay = None  # โปรเซสแถบความคืบหน้าที่ลอยเหนือ HosXP

    def _block(self, reason: str) -> None:
        with self._lock:
            self._blocked = reason
            self._state["blocked"] = reason

    @property
    def blocked(self) -> str:
        with self._lock:
            return self._blocked

    def unblock(self) -> None:
        """ปลดล็อกหลังเภสัชกรตรวจหน้าจอ HosXP แล้ว — ใช้แทนการปิดโปรแกรมแล้วเปิดใหม่

        เหตุผลเดิมที่ต้องปิดโปรแกรมคือ "คำสั่งค้าง": ตอนขั้นตอนหนึ่ง timeout
        เธรดที่ค้างยังทำงานต่อ และอาจไปคลิก/พิมพ์ถึง HosXP ทีหลัง
        ถ้าตอนนั้นงานใหม่กำลังคีย์คนอื่นอยู่ = คีย์ผิดคน
        จึงปลดให้เฉพาะตอนที่เธรดค้างตายหมดแล้วจริง ๆ เท่านั้น (ไม่ใช่แค่ผู้ใช้กดยืนยัน)
        เซสชันใหม่ถูกสร้างใหม่ทุกครั้งที่เริ่มงาน ธง poisoned ของเซสชันเก่าจึงไม่ตกทอดมา
        """
        with self._lock:
            if self._state.get("running"):
                raise RuntimeError("มีงานกำลังรันอยู่ — หยุดงานก่อนแล้วค่อยปลดล็อก")
            if not self._blocked:
                return
        try:
            from .robot.session import orphan_threads_alive

            stuck = orphan_threads_alive()
        except Exception:
            stuck = 0  # นำเข้าโมดูลโรบอทไม่ได้ = โรบอทไม่เคยรัน จึงไม่มีคำสั่งค้าง
        if stuck:
            raise RuntimeError(
                f"ยังมีคำสั่งค้างอยู่ {stuck} รายการที่อาจไปถึง HosXP ทีหลัง — ปลดล็อกไม่ได้ตอนนี้ "
                "รอสักครู่แล้วกดใหม่ ถ้ายังไม่หายให้ปิดโปรแกรมนี้แล้วเปิดใหม่"
            )
        with self._lock:
            self._blocked = ""
            self._state["blocked"] = ""

    # ---------- public ----------

    def is_running(self) -> bool:
        with self._lock:
            return bool(self._state.get("running"))

    def status(self) -> dict:
        with self._lock:
            return dict(self._state)

    def start(self, patients: list, dry_run: bool, source: str, operator: str) -> int:
        with self._lock:
            if self._state.get("running"):
                raise RuntimeError("มีงานกำลังรันอยู่ — หยุดงานเดิมก่อน")
            if self._blocked:
                raise RuntimeError(self._blocked)
            run_id = db.create_run(source, len(patients), dry_run, operator)
            self._cancel.clear()
            self._state = {
                "running": True,
                "run_id": run_id,
                "total": len(patients),
                "done": 0,
                "ok": 0,
                "fail": 0,
                "skip": 0,
                "dry_run": dry_run,
                "current": None,
                "phase": "starting",
                "stop_requested": False,
                "blocked": self._blocked,
            }
            self._thread = threading.Thread(
                target=self._worker, args=(run_id, patients, dry_run), daemon=True
            )
            self._thread.start()
        # เปิดแถบความคืบหน้าลอยเหนือ HosXP (คนละโปรเซส ล้มเหลวได้โดยไม่กระทบงานคีย์ยา)
        # อยู่นอก lock เพราะการเปิดโปรเซสใหม่ช้ากว่าการจับ lock ค้างไว้ที่ควรทำ
        self._start_overlay()
        return run_id

    def _start_overlay(self) -> None:
        try:
            settings = load_settings()
            if not settings.get("server", {}).get("show_overlay", True):
                return
            if self._overlay and self._overlay.poll() is None:
                return  # ยังเปิดค้างจากรอบก่อน ใช้ตัวเดิมต่อได้
            from .overlay import launch

            port = int(settings.get("server", {}).get("port", 8770))
            self._overlay = launch(f"http://127.0.0.1:{port}/api/status")
        except Exception:
            self._overlay = None

    def stop(self) -> None:
        # ตั้ง event ใต้ lock เดียวกับ start() — กันสั่งหยุดไปโดนงานใหม่ที่เพิ่งเริ่ม
        with self._lock:
            run_id = self._state.get("run_id")
            running = self._state.get("running")
            if running and run_id:
                self._cancel.set()
                self._state["stop_requested"] = True
        if running and run_id:
            db.request_cancel(run_id)

    def shutdown(self, timeout: float = 30.0) -> None:
        """ปิดโปรแกรมอย่างสุภาพ — สั่งหยุดแล้วรอให้คนไข้คนปัจจุบันจบก่อน
        (thread เป็น daemon ถ้าไม่รอ อาจถูกฆ่าคาระหว่างกด F9 = ยาบันทึกแล้วแต่ไม่ถูกบันทึกว่าทำแล้ว)"""
        with self._lock:
            thread = self._thread
            running = self._state.get("running")
        if not (running and thread and thread.is_alive()):
            return
        self.stop()
        thread.join(timeout)

    # ---------- worker ----------

    def _set(self, **kw) -> None:
        with self._lock:
            self._state.update(kw)

    def _worker(self, run_id: int, patients: list, dry_run: bool) -> None:
        # ทุกอย่างต้องอยู่ใน try — ถ้า import หรือการเตรียมค่าพังนอก try
        # เธรดจะตายทั้งที่สถานะยังเป็น "กำลังรัน" แล้วกดเริ่มงานใหม่ไม่ได้อีกเลย
        ok = fail = skip = 0
        consecutive_fails = 0
        final_status, final_msg = "done", ""
        cur = {"an": "", "hn": "", "ptname": ""}

        # รายชื่อแยกตามเหตุผล เอาไว้สรุปให้เภสัชกรอ่านตอนจบงาน (ต้องประกาศนอก try
        # เพราะบล็อก finally ที่เขียนสรุปลง DB ต้องใช้ได้แม้พังตั้งแต่ยังไม่เริ่มวน)
        report = {"allergy": [], "review": [], "unknown": [], "skip": [], "fail": []}

        def safe_log(step: str, status: str, message: str) -> None:
            try:
                db.add_log(run_id, cur["an"], cur["hn"], cur["ptname"], step, status, message)
            except Exception:
                traceback.print_exc()

        def who(p: dict) -> str:
            name = str(p.get("ptname") or "").strip()
            line = f"HN {p.get('hn') or '-'}"
            if p.get("an"):
                line += f" / AN {p.get('an')}"
            return line + (f" — {name}" if name else "")

        ward_stats = {}

        def _ward_of(p: dict) -> str:
            return str(p.get("ward_name") or p.get("ward") or "").strip() or "(ไม่ระบุ ward)"

        def _count_ward(p: dict, kind_key: str, is_allergy: bool = False) -> None:
            w = _ward_of(p)
            st = ward_stats.setdefault(w, {"ward": w, "total": 0, "ok": 0, "skip": 0, "allergy": 0, "fail": 0})
            st["total"] += 1
            st[kind_key] += 1
            if is_allergy:
                st["allergy"] += 1

        def note(bucket: str, p: dict, detail: str = "") -> None:
            report[bucket].append(who(p) + (f" ({detail})" if detail else ""))

        def summary_lines() -> list:
            head = (
                f"สรุปงาน: สำเร็จ {ok} · ข้าม {skip} · พลาด {fail} "
                f"จากทั้งหมด {len(patients)} คน"
            )
            if report["allergy"]:
                head += f" — ในจำนวนนี้ข้ามเพราะแพ้ยา {len(report['allergy'])} คน"
            lines = [head]
            if ward_stats:
                lines.append("สรุปผลแยกตามตึก:")
                for w in sorted(ward_stats.keys()):
                    ws = ward_stats[w]
                    al = f" (แพ้ยา {ws['allergy']})" if ws["allergy"] else ""
                    lines.append(
                        f"    • {ws['ward']}: สำเร็จ {ws['ok']} · ข้าม {ws['skip']}{al} · พลาด {ws['fail']} จากทั้งหมด {ws['total']} คน"
                    )
            for key, title in (
                ("allergy", "ข้ามเพราะมีคำเตือน/Note เรื่องแพ้ยา (ไม่ได้เพิ่มยาให้ ต้องคีย์เอง)"),
                ("review", "ต้องให้เภสัชกรเข้าไปอ่านและตัดสินใจเอง"),
                ("unknown", "กดบันทึกไปแล้วแต่ไม่รู้ผล — ต้องเข้าไปตรวจใน HosXP ก่อนคีย์ซ้ำ"),
                ("fail", "คีย์ไม่สำเร็จ (ลองใหม่แล้วยังไม่ผ่าน)"),
                ("skip", "ข้ามด้วยเหตุอื่น"),
            ):
                items = report[key]
                if not items:
                    continue
                lines.append(f"{title} — {len(items)} คน:")
                lines += [f"    {n}. {x}" for n, x in enumerate(items, 1)]
            return lines

        try:
            from .robot.ipd_addmed import (
                AmbiguousSaveError,
                CancelledMidPatient,
                ChartDirtyError,
                StepFailed,
                recover_screen,
                run_patient,
            )
            from .robot.session import (
                ConfigError,
                HosxpSession,
                PopupNeedsHuman,
                PopupReviewPatient,
                PopupSkipPatient,
                RobotError,
                StepTimeout,
                orphan_threads_alive,
            )

            settings = load_settings()
            robot_cfg = settings.get("robot", {})
            breaker = robot_cfg.get("circuit_breaker", {})
            pause_after = max(1, int(breaker.get("pause_after_fails", 3)))
            pause_secs = float(breaker.get("pause_seconds", 60))
            abort_after = int(breaker.get("abort_after_fails", 0))  # 0 = ไม่หยุดงานเอง
            recovery_cfg = robot_cfg.get("recovery", {}) or {}
            max_attempts = max(1, int(recovery_cfg.get("max_attempts_per_patient", 2)))
            orphan_wait = float(recovery_cfg.get("orphan_wait_seconds", 120))
            between = float(robot_cfg.get("timing", {}).get("between_patients", 1.0))
            dedup_hours = int(robot_cfg.get("dedup_window_hours", 20))
            patient_key = robot_cfg.get("ipd_form", {}).get("patient_key", "hn")

            # ตรึง "วัน" ไว้ตั้งแต่เริ่มงาน — งานที่รันคร่อมเที่ยงคืนต้องบันทึกอยู่วันเดียวกันทั้งงาน
            run_day = db.today_str()

            def log(step: str, status: str, message: str) -> None:
                db.add_log(run_id, cur["an"], cur["hn"], cur["ptname"], step, status, message)

            def cancel_requested() -> bool:
                if self._cancel.is_set():
                    return True
                try:  # ธงใน DB ทำให้สั่งหยุดข้ามโปรเซสได้ (เช่นเปิดหน้าเว็บจากอีกแท็บ/สคริปต์)
                    if db.is_cancel_requested(run_id):
                        self._cancel.set()
                        return True
                except Exception:
                    pass
                return False

            def cancel_check() -> None:
                if self._cancel.is_set():
                    raise CancelledMidPatient()

            self._set(phase="connect")
            safe_log("start", "info", f"เริ่มงาน {'(โหมดทดสอบ)' if dry_run else '(คีย์จริง)'} ทั้งหมด {len(patients)} คน")

            # ด่านเดียวที่ยัง "ไม่ยอมเริ่ม": ต้องไม่มีคำสั่งค้างจากงานก่อนหน้าที่อาจไปถึง HosXP ทีหลัง
            # ระหว่างงานนี้ ถ้าคำสั่งเก่าโผล่ไปตกใส่คนไข้คนใหม่ = คีย์ยาผิดคน ซึ่งย้อนกลับไม่ได้
            # (ต่างจากการติดขัดระหว่างทาง ที่ตอนนี้จะกู้หน้าจอแล้วไปต่อเสมอ ไม่หยุดงาน)
            stuck = orphan_threads_alive()
            if stuck:
                safe_log(
                    "start",
                    "retry",
                    f"ยังมีคำสั่งค้างจากงานก่อนหน้า {stuck} รายการ "
                    f"— รอให้จบก่อนเริ่ม (ไม่เกิน {int(orphan_wait)} วินาที)",
                )
                waited = 0.0
                while orphan_threads_alive() and waited < orphan_wait:
                    if self._cancel.wait(2.0):
                        break
                    waited += 2.0
                stuck = orphan_threads_alive()
            if stuck:
                raise RuntimeError(
                    f"ยังมีคำสั่งค้างจากงานก่อนหน้า {stuck} รายการที่อาจไปถึง HosXP ทีหลัง "
                    "— ยังเริ่มงานใหม่ไม่ได้เพราะเสี่ยงคีย์ผิดคน ให้ตรวจว่า HosXP ตอบสนองปกติแล้วลองใหม่ "
                    "ถ้ายังไม่หายให้ปิดโปรแกรมนี้แล้วเปิดใหม่"
                )
            session = HosxpSession(settings, safe_log)
            session.connect()
            safe_log("start", "info", "ตรวจว่าหน้า IPD Medication Profile เปิดอยู่")
            session.ensure_ipd_form()
            safe_log("start", "info", "พร้อมทำงาน")
            self._set(phase="running")

            done_index = db.done_index(run_day, dedup_hours)

            def mark(p, status):
                """บันทึกว่าคนไข้รายนี้ถูกแตะแล้ว — เก็บทั้ง AN และ HN เพื่อกันซ้ำข้ามแหล่งข้อมูล"""
                an_n, hn_n = norm_id(p.get("an")), norm_id(p.get("hn"))
                target = "an" if status == "done" else "unknown_an"
                if an_n:
                    done_index.setdefault(target, set()).add(an_n)
                if hn_n:
                    done_index.setdefault("hn" if status == "done" else "unknown_hn", set()).add(hn_n)
                last = None
                for _ in range(4):
                    try:
                        db.mark_done(
                            run_day, dedup_key(p), an_n, hn_n, p.get("hn", ""), run_id, status
                        )
                        return True, None
                    except Exception as e:
                        last = e
                        self._cancel.wait(1.0)
                return False, last

            for i, p in enumerate(patients):
                if cancel_requested():
                    final_status = "cancelled"
                    break

                cur.update(
                    {"an": p.get("an", ""), "hn": p.get("hn", ""), "ptname": p.get("ptname", "")}
                )
                # ตึก/เตียง ใช้แสดงบนแถบลอยเหนือ HosXP เท่านั้น ไม่ได้ใช้ตัดสินใจอะไร
                cur["ward"] = p.get("ward_name") or p.get("ward") or ""
                cur["bedno"] = p.get("bedno") or ""
                self._set(done=i, ok=ok, fail=fail, skip=skip, current=dict(cur))

                if not p.get(patient_key):
                    skip += 1
                    note("skip", p, f"ไม่มี {patient_key.upper()}")
                    safe_log("start", "skip", f"ไม่มี {patient_key.upper()} ของคนไข้รายนี้ — ข้าม")
                    self._set(done=i + 1, ok=ok, fail=fail, skip=skip)
                    continue

                # กันคีย์ซ้ำชั้นสุดท้าย (หน้าเว็บกรองให้แล้วรอบหนึ่ง) — เทียบทั้ง AN และ HN
                if not dry_run and is_done(p, done_index):
                    skip += 1
                    note("skip", p, "คีย์สำเร็จไปแล้วก่อนหน้านี้")
                    safe_log("start", "skip", "คนไข้รายนี้คีย์สำเร็จไปแล้ว — ข้ามเพื่อกันยาออกซ้ำ")
                    self._set(done=i + 1, ok=ok, fail=fail, skip=skip)
                    continue

                # เคยจบแบบไม่รู้ผลการบันทึก — ห้ามคีย์ซ้ำอัตโนมัติ ต้องให้คนไปตรวจใน HosXP ก่อน
                if not dry_run and needs_review(p, done_index):
                    skip += 1
                    note("review", p, "ค้างสถานะ 'ต้องตรวจเอง' จากรอบก่อน")
                    safe_log(
                        "start",
                        "skip",
                        "คนไข้รายนี้เคยจบแบบไม่รู้ว่าบันทึกสำเร็จหรือไม่ — ข้าม ต้องเข้าไปตรวจใน HosXP เอง",
                    )
                    self._set(done=i + 1, ok=ok, fail=fail, skip=skip)
                    continue

                # ลองคีย์คนนี้ (ลองใหม่ได้ถ้ากู้หน้าจอกลับมาที่หน้าคีย์ HN ได้จริง)
                #
                # นโยบายที่ตกลงกันไว้: "ห้ามหยุดทั้งงาน" — ติดตรงไหนก็ตาม ให้พยายามกลับมาที่
                # หน้าคีย์ HN แล้วลองใหม่ ถ้ากลับมาไม่ได้ก็ข้ามไปคนถัดไป
                # ข้อยกเว้นเดียวที่ยังยึดไว้: ถ้ากดบันทึกไปแล้วและไม่รู้ผล ห้ามลองใหม่เด็ดขาด
                # เพราะยาอาจออกไปแล้ว การลองใหม่ = ยาออกซ้ำ ซึ่งย้อนกลับไม่ได้
                def attempt_patient():
                    """คืน (ชนิดผลลัพธ์, รายละเอียด) — ไม่โยน exception ยกเว้นตอนถูกสั่งหยุด"""
                    for attempt in range(1, max_attempts + 1):
                        # เซสชันเคยค้าง = อาจมีคำสั่งเก่าที่ยังไปไม่ถึง HosXP ถ้าสั่งงานต่อตอนนี้
                        # คำสั่งเก่าอาจไปตกใส่คนไข้คนใหม่ = คีย์ผิดคน จึงต้องรอให้เคลียร์ก่อนเสมอ
                        if session.poisoned and not session.try_recover_from_timeout(orphan_wait):
                            return "fail", (
                                "ยังมีคำสั่งค้างที่อาจไปถึง HosXP ทีหลัง — ข้ามคนนี้ไว้ก่อนเพื่อกันคีย์ผิดคน "
                                "(จะลองคนถัดไปเรื่อย ๆ และกลับมาทำต่อทันทีที่เคลียร์)"
                            )
                        try:
                            return "ok", run_patient(session, p, dry_run, cancel_check)
                        except CancelledMidPatient:
                            raise
                        except AmbiguousSaveError as e:
                            recover_screen(session, "บันทึกแล้วแต่ไม่รู้ผล")
                            return "unknown", str(e)
                        except PopupSkipPatient as e:
                            recover_screen(session)
                            return "skip", e
                        except PopupReviewPatient as e:
                            recover_screen(session)
                            return "review", e
                        except Exception as e:
                            if isinstance(e, StepTimeout):
                                # รอให้คำสั่งที่ค้างตายก่อน แล้วค่อยแตะหน้าจอ ไม่งั้นกู้ยังไงก็ไม่ผ่าน
                                cleared = session.try_recover_from_timeout(orphan_wait)
                            else:
                                cleared = True
                            recovered = cleared and recover_screen(session, str(e)[:150])
                            retryable = recovered and not isinstance(e, ConfigError)
                            if attempt < max_attempts and retryable:
                                safe_log(
                                    "retry",
                                    "retry",
                                    f"พลาดครั้งที่ {attempt}: {e} — กลับมาหน้าคีย์ HN ได้แล้ว ลองคนนี้ใหม่อีกครั้ง",
                                )
                                continue
                            detail = str(e)
                            if not recovered:
                                detail += " (กู้หน้าจอกลับมาหน้าคีย์ HN ไม่ได้ จึงไม่ลองซ้ำ — ข้ามไปคนถัดไป)"
                            if isinstance(e, (StepFailed, PopupNeedsHuman, ChartDirtyError, StepTimeout,
                                              ConfigError, RobotError)):
                                return "fail", detail
                            return "fail", f"ข้อผิดพลาดไม่คาดคิด: {detail}\n{traceback.format_exc(limit=3)}"
                    return "fail", "ลองครบจำนวนครั้งที่ตั้งไว้แล้วยังไม่สำเร็จ"

                try:
                    safe_log(
                        "start",
                        "info",
                        f"เริ่มคีย์ {patient_key.upper()} {p.get(patient_key)} ({p.get('ptname', '')})",
                    )
                    kind, payload = attempt_patient()
                except CancelledMidPatient:
                    final_status = "cancelled"
                    safe_log(
                        "cancel",
                        "fail",
                        "ถูกสั่งหยุดระหว่างคีย์คนนี้ — ตรวจหน้าจอ HosXP ว่ามีรายการค้างไม่ได้บันทึกหรือไม่",
                    )
                    break

                if kind == "ok":
                    # ถึงตรงนี้ = ยาถูกบันทึกใน HosXP แล้ว (ย้อนกลับไม่ได้)
                    # ห้ามให้ exception หลังจากนี้ตกไปเป็น fail ธรรมดา เพราะจะกลายเป็นคีย์ซ้ำรอบหน้า
                    ok += 1
                    _count_ward(p, "ok")
                    consecutive_fails = 0
                    if not dry_run:
                        marked, mark_err = mark(p, "done")
                        if not marked:
                            # อันเดียวที่ยังหยุดทั้งงาน: บันทึกยาสำเร็จแต่จดกันคีย์ซ้ำไม่ได้
                            # ถ้าปล่อยไปต่อ รอบหน้าจะคีย์ยาให้คนนี้ซ้ำอีกโดยไม่มีใครรู้
                            final_status, final_msg = (
                                "error",
                                f"{dedup_key(p)} บันทึกยาใน HosXP สำเร็จแล้ว "
                                f"แต่บันทึกตารางกันคีย์ซ้ำไม่ได้: {mark_err} — ห้ามรันซ้ำจนกว่าจะตรวจสอบ",
                            )
                            safe_log("finish", "fail", final_msg)
                            note("fail", p, "บันทึกยาสำเร็จแต่จดกันคีย์ซ้ำไม่ได้")
                            break
                    safe_log("finish", "ok", payload)

                elif kind == "skip":
                    # ตั้งใจข้าม ไม่ใช่ระบบพัง (แพ้ยา / ไม่มีรายการยา / เวชระเบียนถูกคนอื่นเปิดค้าง)
                    skip += 1
                    consecutive_fails = 0
                    reason = getattr(payload, "reason", "") or "อื่น ๆ"
                    is_al = "แพ้" in reason
                    _count_ward(p, "skip", is_allergy=is_al)
                    note("allergy" if is_al else "skip", p, reason)
                    safe_log("popup", "skip", f"[{reason}] {payload}")

                elif kind == "review":
                    # คำเตือนที่เภสัชกรต้องอ่านเอง (เช่น Drug Interaction) — ปิดหน้าต่างแล้วหน้าจอปกติ
                    # ติดธง "ต้องตรวจเอง" ให้คนนี้ (กันคีย์ซ้ำ) แล้วทำคนถัดไปต่อ
                    fail += 1
                    consecutive_fails = 0  # ไม่ใช่อาการระบบพัง จึงไม่นับเข้า circuit breaker
                    reason = getattr(payload, "reason", "") or "ต้องตรวจเอง"
                    _count_ward(p, "fail", is_allergy=("แพ้" in reason))
                    marked, mark_err = mark(p, "unknown")
                    detail = str(payload)
                    if not marked:
                        detail += (
                            f" (บันทึกสถานะ 'ต้องตรวจเอง' ลงฐานข้อมูลไม่สำเร็จ: {mark_err} "
                            "— ต้องจดคนไข้รายนี้ไว้เองด้วย)"
                        )
                    note("allergy" if "แพ้" in reason else "review", p, reason)
                    safe_log("review", "fail", detail)

                elif kind == "unknown":
                    # กดบันทึกไปแล้วแต่ไม่รู้ว่าสำเร็จหรือไม่ — ห้ามลองใหม่ ห้ามเดา
                    # ต้องจดว่า "ไม่รู้ผล" เพื่อไม่ให้รอบหน้าคีย์ซ้ำให้คนนี้อัตโนมัติ แล้วไปคนถัดไป
                    fail += 1
                    _count_ward(p, "fail")
                    consecutive_fails = 0
                    marked, mark_err = mark(p, "unknown")
                    detail = str(payload)
                    if not marked:
                        detail += f" (บันทึกสถานะ 'ไม่รู้ผล' ลงฐานข้อมูลไม่สำเร็จด้วย: {mark_err})"
                    note("unknown", p)
                    safe_log("save", "fail", detail)

                else:
                    fail += 1
                    _count_ward(p, "fail")
                    consecutive_fails += 1
                    note("fail", p)
                    safe_log("finish", "fail", str(payload))

                self._set(
                    done=i + 1, ok=ok, fail=fail, skip=skip,
                    allergy=len(report["allergy"]),
                    ward_stats=list(ward_stats.values()),
                )

                # abort_after = 0 คือ "ไม่หยุดงานเอง" ตามนโยบายห้ามหยุด process
                if abort_after > 0 and consecutive_fails >= abort_after:
                    final_status, final_msg = (
                        "error",
                        f"พลาดติดกัน {consecutive_fails} คน — หยุดงานเพื่อความปลอดภัย ตรวจหน้าจอ HosXP ก่อนรันใหม่",
                    )
                    safe_log("breaker", "fail", final_msg)
                    break
                if consecutive_fails and consecutive_fails % pause_after == 0:
                    safe_log(
                        "breaker",
                        "retry",
                        f"พลาดติดกัน {consecutive_fails} คน — พัก {int(pause_secs)} วินาทีแล้วลองต่อ",
                    )
                    if self._cancel.wait(pause_secs):
                        final_status = "cancelled"
                        break

                if self._cancel.wait(between):
                    final_status = "cancelled"
                    break

        except Exception as e:
            final_status, final_msg = "error", str(e)
            safe_log("run", "fail", str(e))
        finally:
            # เขียนผลลง DB ให้เสร็จก่อนประกาศว่าไม่ running — และห้าม exception ตรงนี้ทำให้ manager ค้าง
            lines = summary_lines()
            summary = lines[0]
            if report["allergy"]:
                # ใส่ชื่อลงข้อความสรุปของงานด้วย เผื่อดูจากหน้าประวัติที่เห็นแค่บรรทัดเดียว
                names = "; ".join(report["allergy"][:5])
                if len(report["allergy"]) > 5:
                    names += f"; ...อีก {len(report['allergy']) - 5} คน"
                summary += f" | ข้ามเพราะแพ้ยา: {names}"
            for fn in (
                lambda: db.update_counts(run_id, ok, fail, skip),
                lambda: db.finish_run(
                    run_id, final_status, (final_msg + " " if final_msg else "") + summary
                ),
            ):
                try:
                    fn()
                except Exception:
                    traceback.print_exc()
            # เขียนสรุปเป็น log ทีละบรรทัด เพื่อให้อ่านย้อนหลังในหน้าประวัติได้ด้วย
            for line in [f"จบงาน ({final_status})"] + lines:
                try:
                    db.add_log(run_id, "", "", "", "summary", "info", line)
                except Exception:
                    traceback.print_exc()
            self._set(
                running=False,
                done=ok + fail + skip,
                ok=ok,
                fail=fail,
                skip=skip,
                allergy=len(report["allergy"]),
                summary=lines,
                current=None,
                phase="finished",
            )


manager = JobManager()
