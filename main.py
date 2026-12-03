"""Byabodhan OMR Scanner v2.3 (Windows & macOS)
Zero pywebview js_api, zero create_file_dialog deadlocks.
All uploads use native HTML file pickers streaming 1 file at a time to localhost /api/scan/upload.
All exports save directly to ~/Downloads/Byabodhan_OMR/ and open Finder/Explorer automatically."""

import csv
import json
import os
import platform
import subprocess
import sys
import threading
import time
import urllib.parse
from datetime import datetime
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import List

try:
    import pyi_splash
    pyi_splash.update_text("Loading Byabodhan OMR Scanner...")
except Exception:
    pyi_splash = None

import webview

from cloud_client import (
    DEFAULT_GAS_URL,
    batch_sync_google_sheet,
    fetch_firestore_bundle,
    parse_offline_json,
    test_apps_script_url,
)
from omr_engine import (
    count_total_pages,
    export_marked_pdf,
    process_image_to_disk,
    stream_file_pages,
)


def resource_path(rel: str) -> Path:
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
    return base / rel


def app_data_dir() -> Path:
    base = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "ByabodhanOMR_v2"
    base.mkdir(parents=True, exist_ok=True)
    return base


def exports_dir() -> Path:
    d = Path.home() / "Downloads" / "Byabodhan_OMR"
    d.mkdir(parents=True, exist_ok=True)
    return d


def open_folder_in_os(folder: Path):
    try:
        sys_name = platform.system()
        if sys_name == "Windows":
            os.startfile(str(folder))
        elif sys_name == "Darwin":
            subprocess.Popen(["open", str(folder)])
        else:
            subprocess.Popen(["xdg-open", str(folder)])
    except Exception:
        pass


class AppController:
    def __init__(self):
        self.window = None
        self.data_dir = app_data_dir()
        self.cache_path = self.data_dir / "firestore_cache.json"
        self.cfg_path = self.data_dir / "settings.json"
        self.session_dir = self.data_dir / "sessions" / datetime.now().strftime("run_%Y%m%d_%H%M%S")
        self.upload_dir = self.session_dir / "uploads"
        self.upload_dir.mkdir(parents=True, exist_ok=True)

        self.settings = self._load_settings()
        self.bundle = {"classes": [], "exam_types": [], "exams": [], "source": "offline", "error": ""}
        if self.cache_path.exists():
            try:
                self.bundle = json.loads(self.cache_path.read_text(encoding="utf-8"))
                self.bundle["source"] = "cache"
            except Exception:
                pass

        self.active_exam = {
            "title": "অফলাইন পরীক্ষা",
            "totalQuestions": 50,
            "positiveMark": 1.0,
            "negativeMark": 0.0,
            "answerKeys": {},
        }
        self.results: List[dict] = []
        self.staged_files: List[tuple] = []
        self.scanning = False
        self.stop_flag = False
        self.scan_done = 0
        self.scan_total = 0
        self.scan_label = ""
        self.syncing = False
        self._notice = ""
        self._notice_err = False
        self._lock = threading.Lock()

    def _load_settings(self) -> dict:
        if self.cfg_path.exists():
            try:
                return json.loads(self.cfg_path.read_text(encoding="utf-8"))
            except Exception:
                pass
        return {"gas_url": DEFAULT_GAS_URL, "auto_sync": True, "sheet_tab": "", "sheet_col": ""}

    def _persist_settings(self):
        try:
            self.cfg_path.write_text(json.dumps(self.settings, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass

    def _set_notice(self, msg: str, err: bool = False):
        with self._lock:
            self._notice = msg
            self._notice_err = err

    def _pop_notice(self):
        with self._lock:
            m, e = self._notice, self._notice_err
            self._notice = ""
            self._notice_err = False
            return m, e

    def _autosave(self):
        try:
            (self.session_dir / "results.json").write_text(
                json.dumps(self.results, ensure_ascii=False, indent=2), encoding="utf-8"
            )
        except Exception:
            pass

    def get_state(self) -> dict:
        return {"settings": self.settings, "bundle": self.bundle}

    def refresh_firebase(self) -> dict:
        self.bundle = fetch_firestore_bundle(self.cache_path)
        return self.bundle

    def select_exam(self, exam: dict) -> dict:
        self.active_exam = dict(exam)
        if exam.get("className"):
            self.settings["sheet_tab"] = exam["className"]
        col = exam.get("subject") or f"{exam.get('examType', '')} - {exam.get('title', '')}".strip(" -")
        if col:
            self.settings["sheet_col"] = col
        return {"ok": True}

    def load_offline_json_text(self, text: str) -> dict:
        try:
            exam = parse_offline_json(text)
            self.active_exam = exam
            if exam.get("className"):
                self.settings["sheet_tab"] = exam["className"]
            if exam.get("subject") or exam.get("title"):
                self.settings["sheet_col"] = exam.get("subject") or exam.get("title")
            return {"exam": exam}
        except Exception as err:
            return {"error": f"JSON সঠিক নয়: {err}"}

    def save_settings(self, cfg: dict) -> dict:
        self.settings["gas_url"] = cfg.get("gas_url", DEFAULT_GAS_URL)
        self.settings["auto_sync"] = bool(cfg.get("auto_sync", True))
        self.settings["sheet_tab"] = cfg.get("sheet_tab", "")
        self.settings["sheet_col"] = cfg.get("sheet_col", "")
        self.active_exam["totalQuestions"] = max(1, min(50, int(cfg.get("total_q", 50))))
        self.active_exam["positiveMark"] = float(cfg.get("pos", 1.0))
        self.active_exam["negativeMark"] = float(cfg.get("neg", 0.0))
        self._persist_settings()
        return {"ok": True}

    def test_gas(self) -> dict:
        return test_apps_script_url(self.settings.get("gas_url", ""))

    def stage_uploaded_file(self, filename: str, raw: bytes) -> dict:
        safe = Path(filename or "sheet.jpg").name
        tmp_path = self.upload_dir / f"{int(time.time() * 1000)}_{len(self.staged_files)}_{safe}"
        tmp_path.write_bytes(raw)
        self.staged_files.append((safe, tmp_path))
        return {"ok": True, "staged": len(self.staged_files)}

    def start_staged_scan(self) -> dict:
        if self.scanning:
            return {"error": "আগের স্ক্যান এখনো চলছে"}
        if not self.staged_files:
            return {"error": "স্ক্যান করার জন্য কোনো ফাইল পাওয়া যায়নি"}

        batch = list(self.staged_files)
        self.staged_files.clear()
        self.scanning = True
        self.stop_flag = False
        self.scan_done = 0
        self.scan_total = count_total_pages([p for _, p in batch])
        self.scan_label = "শুরু হচ্ছে..."

        keys = self.active_exam.get("answerKeys", {})
        total_q = int(self.active_exam.get("totalQuestions", 50))
        pos = float(self.active_exam.get("positiveMark", 1.0))
        neg = float(self.active_exam.get("negativeMark", 0.0))

        def worker():
            pending_sync = []
            try:
                for safe, tmp_path in batch:
                    if self.stop_flag:
                        break
                    try:
                        for page_num, bgr in stream_file_pages(tmp_path):
                            if self.stop_flag:
                                break
                            self.scan_label = f"{safe}" + (f" (পেজ {page_num})" if tmp_path.suffix.lower() == ".pdf" else "")
                            fname = f"sheet_{int(time.time() * 1000)}_{len(self.results) + 1}.jpg"
                            prev_path = self.session_dir / fname
                            try:
                                r = process_image_to_disk(bgr, keys, total_q, pos, neg, prev_path)
                                r["file"] = safe
                                r["page"] = page_num
                                r["preview_url"] = f"/preview/{fname}"
                            except Exception as e:
                                r = {
                                    "file": safe, "page": page_num, "roll": "", "roll_valid": False,
                                    "set_code": "", "set_latin": "-", "correct": 0, "wrong": 0, "unanswered": 0,
                                    "total_marks": None, "max_marks": total_q * pos, "scored": False,
                                    "warnings": [str(e)], "preview_path": "", "preview_url": "",
                                    "sync": "error", "student_name": "", "sync_message": str(e),
                                }
                            idx = len(self.results)
                            self.results.append(r)
                            self.scan_done += 1
                            self._autosave()
                            if self.settings.get("auto_sync") and r.get("roll_valid") and r.get("scored"):
                                pending_sync.append(idx)
                                if len(pending_sync) >= 25:
                                    self._sync_indices(pending_sync)
                                    pending_sync = []
                    except Exception as err:
                        r = {
                            "file": safe, "page": 1, "roll": "", "roll_valid": False,
                            "set_code": "", "set_latin": "-", "correct": 0, "wrong": 0, "unanswered": 0,
                            "total_marks": None, "max_marks": total_q * pos, "scored": False,
                            "warnings": [str(err)], "preview_path": "", "preview_url": "",
                            "sync": "error", "student_name": "", "sync_message": str(err),
                        }
                        self.results.append(r)
                        self.scan_done += 1
                    finally:
                        try:
                            tmp_path.unlink(missing_ok=True)
                        except Exception:
                            pass
                if pending_sync and not self.stop_flag:
                    self._sync_indices(pending_sync)
            finally:
                # Cleanup any remaining staged files if stopped early
                for _, tp in batch:
                    try:
                        tp.unlink(missing_ok=True)
                    except Exception:
                        pass
                self.scanning = False
                done_cnt = self.scan_done
                if self.stop_flag:
                    self._set_notice(f"স্ক্যান থামানো হয়েছে ({done_cnt}টি খাতা সম্পন্ন)", False)
                else:
                    self._set_notice(f"স্ক্যান সম্পন্ন — মোট {done_cnt}টি খাতা চেক হয়েছে", False)

        threading.Thread(target=worker, daemon=True).start()
        return {"ok": True, "total": self.scan_total}

    def _sync_indices(self, indices: List[int]):
        self.syncing = True
        try:
            gas_url = self.settings.get("gas_url", "").strip()
            cls_tab = self.settings.get("sheet_tab", "").strip()
            subj_col = self.settings.get("sheet_col", "").strip()
            if not gas_url:
                self._set_notice("Sheet Sync ট্যাবে Apps Script URL দিন", True)
                return
            if not subj_col:
                self._set_notice("Sheet Sync ট্যাবে কলামের নাম (যেমন: Bangla) দিন", True)
                return
            items = [
                {"roll": self.results[i]["roll"], "marks": self.results[i]["total_marks"]}
                for i in indices
                if i < len(self.results) and self.results[i].get("scored") and self.results[i].get("total_marks") is not None
            ]
            if not items:
                return
            outcomes = batch_sync_google_sheet(gas_url, cls_tab, subj_col, items)
            synced_cnt = 0
            nf_cnt = 0
            for i in indices:
                if i >= len(self.results):
                    continue
                r = self.results[i]
                o = outcomes.get(str(r["roll"]))
                if o:
                    r["sync"] = o["status"]
                    r["student_name"] = o.get("student_name", "")
                    r["sync_message"] = o.get("message", "")
                    if o["status"] == "synced":
                        synced_cnt += 1
                    elif o["status"] == "not_found":
                        nf_cnt += 1
            self._autosave()
            msg = f"Sheet সিঙ্ক: {synced_cnt}টি সফল" + (f", {nf_cnt}টি রোল শিটে পাওয়া যায়নি" if nf_cnt else "")
            self._set_notice(msg, synced_cnt == 0 and nf_cnt > 0)
        except Exception as err:
            err_txt = str(err)
            for i in indices:
                if i < len(self.results):
                    self.results[i]["sync"] = "error"
                    self.results[i]["sync_message"] = err_txt[:80]
            self._set_notice("Sheet সিঙ্ক ত্রুটি: " + err_txt[:120], True)
        finally:
            self.syncing = False

    def sync_pending(self) -> dict:
        if not self.settings.get("gas_url", "").strip():
            return {"error": "Sheet Sync ট্যাবে Apps Script URL দিন"}
        if not self.settings.get("sheet_col", "").strip():
            return {"error": "Sheet Sync ট্যাবে কলামের নাম (যেমন: Bangla) দিন"}
        pending = [
            i for i, r in enumerate(self.results)
            if r.get("scored") and r.get("total_marks") is not None and r.get("sync") != "synced" and str(r.get("roll", "")).isdigit()
        ]
        if not pending:
            return {"message": "সিঙ্ক করার মতো কোনো পেন্ডিং খাতা নেই"}
        threading.Thread(target=lambda: self._sync_indices(pending), daemon=True).start()
        return {"message": f"{len(pending)}টি খাতা Google Sheet-এ সিঙ্ক হচ্ছে..."}

    def sync_single(self, idx: int, roll: str) -> dict:
        if idx < 0 or idx >= len(self.results):
            return {"error": "খাতা পাওয়া যায়নি"}
        if not roll.isdigit():
            return {"error": "রোল নম্বর শুধু সংখ্যায় দিন"}
        self.results[idx]["roll"] = roll
        self.results[idx]["roll_valid"] = len(roll) == 6
        self.results[idx]["sync"] = "pending"
        threading.Thread(target=lambda: self._sync_indices([idx]), daemon=True).start()
        return {"ok": True}

    def get_results_snapshot(self) -> dict:
        msg, err = self._pop_notice()
        return {
            "results": self.results,
            "scanning": self.scanning,
            "done": self.scan_done,
            "total": self.scan_total,
            "label": self.scan_label,
            "syncing": self.syncing,
            "notice": msg,
            "notice_err": err,
        }

    def _pick_save_path(self, default_name: str, file_types: tuple) -> Path | None:
        if self.window is not None:
            try:
                res = self.window.create_file_dialog(
                    webview.SAVE_DIALOG,
                    directory=str(Path.home() / "Desktop"),
                    save_filename=default_name,
                    file_types=file_types,
                )
                if not res:
                    return None
                p = res[0] if isinstance(res, (list, tuple)) else res
                return Path(p)
            except Exception:
                pass
        return exports_dir() / default_name

    def export_pdf(self, indices: List[int]) -> dict:
        previews = [self.results[i].get("preview_path", "") for i in indices if 0 <= i < len(self.results)]
        if not previews:
            return {"error": "কোনো মার্কড প্রিভিউ পাওয়া যায়নি"}
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        out = self._pick_save_path(f"Byabodhan_Marked_OMR_{len(previews)}_{ts}.pdf", ("PDF Files (*.pdf)",))
        if out is None:
            return {"cancelled": True}
        if out.suffix.lower() != ".pdf":
            out = out.with_suffix(".pdf")
        try:
            cnt = export_marked_pdf(previews, out)
            return {"saved": True, "count": cnt, "filename": str(out)}
        except Exception as err:
            return {"error": str(err)}

    def export_csv(self) -> dict:
        if not self.results:
            return {"error": "কোনো ফলাফল নেই"}
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        out = self._pick_save_path(f"OMR_Results_{ts}.csv", ("CSV Files (*.csv)",))
        if out is None:
            return {"cancelled": True}
        if out.suffix.lower() != ".csv":
            out = out.with_suffix(".csv")
        with open(out, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.writer(f)
            w.writerow(["#", "File", "Page", "Roll", "Set", "Correct", "Wrong", "Unanswered", "Marks", "Sync", "Student"])
            for i, r in enumerate(self.results, 1):
                w.writerow([
                    i, r.get("file", ""), r.get("page", 1), r.get("roll", ""),
                    r.get("set_latin", ""), r.get("correct", 0), r.get("wrong", 0),
                    r.get("unanswered", 0), r.get("total_marks", ""), r.get("sync", ""), r.get("student_name", ""),
                ])
        return {"saved": True, "filename": str(out)}


class LocalApiHandler(SimpleHTTPRequestHandler):
    def __init__(self, *args, ctrl: AppController, ui_dir: Path, assets_dir: Path, **kwargs):
        self._ctrl = ctrl
        self._ui_dir = ui_dir
        self._assets_dir = assets_dir
        super().__init__(*args, directory=str(ui_dir), **kwargs)

    def _send_json(self, obj: dict, status: int = 200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _read_bytes(self) -> bytes:
        n = int(self.headers.get("Content-Length", "0") or "0")
        return self.rfile.read(n) if n > 0 else b""

    def do_GET(self):
        clean = self.path.split("?", 1)[0]
        if clean == "/api/state":
            return self._send_json(self._ctrl.get_state())
        if clean == "/api/firebase/refresh":
            return self._send_json(self._ctrl.refresh_firebase())
        if clean == "/api/results":
            return self._send_json(self._ctrl.get_results_snapshot())
        return super().do_GET()

    def do_POST(self):
        parsed = urllib.parse.urlsplit(self.path)
        clean = parsed.path
        try:
            if clean == "/api/scan/stage":
                qs = urllib.parse.parse_qs(parsed.query)
                fname = qs.get("filename", ["sheet.jpg"])[0]
                raw = self._read_bytes()
                return self._send_json(self._ctrl.stage_uploaded_file(fname, raw))
            if clean == "/api/scan/start":
                return self._send_json(self._ctrl.start_staged_scan())
            if clean == "/api/scan/stop":
                self._ctrl.stop_flag = True
                return self._send_json({"ok": True})

            raw = self._read_bytes()
            body = json.loads(raw.decode("utf-8")) if raw else {}

            if clean == "/api/settings":
                return self._send_json(self._ctrl.save_settings(body))
            if clean == "/api/exam/select":
                return self._send_json(self._ctrl.select_exam(body))
            if clean == "/api/json/load":
                return self._send_json(self._ctrl.load_offline_json_text(body.get("text", "")))
            if clean == "/api/sync/test":
                return self._send_json(self._ctrl.test_gas())
            if clean == "/api/sync/pending":
                return self._send_json(self._ctrl.sync_pending())
            if clean == "/api/sync/single":
                return self._send_json(self._ctrl.sync_single(int(body.get("idx", -1)), str(body.get("roll", ""))))
            if clean == "/api/export/pdf":
                return self._send_json(self._ctrl.export_pdf(body.get("indices", [])))
            if clean == "/api/export/csv":
                return self._send_json(self._ctrl.export_csv())
            if clean == "/api/exports/open":
                open_folder_in_os(exports_dir())
                return self._send_json({"ok": True})
            if clean == "/api/results/delete":
                idx = int(body.get("idx", -1))
                if 0 <= idx < len(self._ctrl.results):
                    self._ctrl.results.pop(idx)
                    self._ctrl._autosave()
                return self._send_json({"ok": True})
            if clean == "/api/results/clear":
                self._ctrl.results.clear()
                self._ctrl._autosave()
                return self._send_json({"ok": True})
            return self._send_json({"error": "Unknown API"}, 404)
        except Exception as err:
            return self._send_json({"error": str(err)}, 500)

    def translate_path(self, path: str) -> str:
        clean = path.split("?", 1)[0]
        if clean.startswith("/assets/"):
            return str(self._assets_dir / clean[len("/assets/"):])
        if clean.startswith("/preview/"):
            return str(self._ctrl.session_dir / clean[len("/preview/"):])
        if clean in ("", "/"):
            return str(self._ui_dir / "index.html")
        return str(self._ui_dir / clean.lstrip("/"))

    def log_message(self, format, *args):
        pass


def main():
    ctrl = AppController()
    handler = partial(
        LocalApiHandler,
        ctrl=ctrl,
        ui_dir=resource_path("ui"),
        assets_dir=resource_path("assets"),
    )
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()

    window = webview.create_window(
        "Byabodhan OMR — OMR Exam Scanner",
        url=f"http://127.0.0.1:{port}/",
        width=1260,
        height=780,
        min_size=(1020, 660),
        background_color="#EEF1F6",
    )

    ctrl.window = window

    def on_loaded():
        if pyi_splash:
            try:
                pyi_splash.close()
            except Exception:
                pass

    window.events.loaded += on_loaded
    webview.start(debug=False)
    server.shutdown()


if __name__ == "__main__":
    main()
