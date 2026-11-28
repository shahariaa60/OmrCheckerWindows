"""Firebase Firestore REST reader (certifi SSL safe + null-safe + offline cache)
+ Multi-Tab Batch Google Sheet Sync with automatic fallback to legacy single-row Code.gs."""

import json
from pathlib import Path
from typing import Any, Dict, List

import certifi
import requests

from omr_engine import normalize_opt

FIREBASE_PROJECT_ID = "byabodhan-omr"
FIREBASE_API_KEY = "AIzaSyAvEuwPTNGcRi_suYcLooj-462wnX3u73Q"
DEFAULT_GAS_URL = "https://script.google.com/macros/s/AKfycbyzljD5b8ADg6QJwRZK5-Ml9C2_ot-mfhizRZRHnuxKOA2HvHDJIQlIYBuQdwCn0L4h/exec"

DEFAULT_CLASSES = ["৬ষ্ঠ শ্রেণি", "৭ম শ্রেণি", "৮ম শ্রেণি", "৯ম শ্রেণি", "১০ম শ্রেণি"]
DEFAULT_EXAM_TYPES = ["মডেল টেস্ট", "অর্ধবার্ষিক পরীক্ষা", "বার্ষিক পরীক্ষা", "সাপ্তাহিক পরীক্ষা"]


def _ca_bundle():
    try:
        p = certifi.where()
        return p if Path(p).exists() else True
    except Exception:
        return True


def _decode_fs_val(val: dict) -> Any:
    if not isinstance(val, dict):
        return None
    if "stringValue" in val:
        return val["stringValue"]
    if "integerValue" in val:
        return int(val["integerValue"])
    if "doubleValue" in val:
        return float(val["doubleValue"])
    if "booleanValue" in val:
        return bool(val["booleanValue"])
    if "mapValue" in val:
        fields = val["mapValue"].get("fields", {})
        return {k: _decode_fs_val(v) for k, v in fields.items()}
    if "arrayValue" in val:
        return [_decode_fs_val(v) for v in val["arrayValue"].get("values", [])]
    return None


def _fetch_collection(collection: str) -> List[dict]:
    url = (
        f"https://firestore.googleapis.com/v1/projects/{FIREBASE_PROJECT_ID}"
        f"/databases/(default)/documents/{collection}?key={FIREBASE_API_KEY}&pageSize=300"
    )
    r = requests.get(url, timeout=20, verify=_ca_bundle())
    if r.status_code == 403:
        raise RuntimeError(f"Firestore Rules ব্লক করেছে (403) — '{collection}' কালেকশনে read allow আছে কিনা দেখুন")
    if r.status_code == 404:
        return []
    r.raise_for_status()
    docs = r.json().get("documents", [])
    out = []
    for d in docs:
        doc_id = d["name"].split("/")[-1]
        fields = {k: _decode_fs_val(v) for k, v in d.get("fields", {}).items()}
        fields["id"] = doc_id
        out.append(fields)
    return out


def fetch_firestore_bundle(cache_path: Path) -> dict:
    try:
        raw_classes = _fetch_collection("classes")
        raw_types = _fetch_collection("exam_types")
        raw_exams = _fetch_collection("exams")

        classes = [
            str(c["name"]).strip()
            for c in sorted(raw_classes, key=lambda x: int(x.get("order") or 99))
            if c.get("active", True) is not False and c.get("name")
        ] or list(DEFAULT_CLASSES)

        exam_types = [
            str(t["name"]).strip()
            for t in sorted(raw_types, key=lambda x: int(x.get("order") or 99))
            if t.get("active", True) is not False and t.get("name")
        ] or list(DEFAULT_EXAM_TYPES)

        exams = []
        for e in raw_exams:
            raw_keys = e.get("answerKeys") or e.get("keys") or {}
            clean_keys = {}
            if isinstance(raw_keys, dict):
                for s, qmap in raw_keys.items():
                    ns = normalize_opt(s)
                    if not ns or not isinstance(qmap, dict):
                        continue
                    clean_keys[ns] = {str(q): normalize_opt(a) for q, a in qmap.items() if normalize_opt(a)}
            exams.append({
                "id": str(e.get("id") or ""),
                "title": str(e.get("title") or "পরীক্ষা").strip(),
                "className": str(e.get("className") or "").strip(),
                "examType": str(e.get("examType") or "").strip(),
                "subject": str(e.get("subject") or "").strip(),
                "totalQuestions": max(1, min(50, int(e.get("totalQuestions") or 50))),
                "positiveMark": float(e.get("positiveMark") if e.get("positiveMark") is not None else 1.0),
                "negativeMark": float(e.get("negativeMark") if e.get("negativeMark") is not None else 0.0),
                "answerKeys": clean_keys,
            })

        bundle = {"classes": classes, "exam_types": exam_types, "exams": exams, "source": "online", "error": ""}
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cache_path.write_text(json.dumps(bundle, ensure_ascii=False, indent=2), encoding="utf-8")
        return bundle
    except Exception as err:
        err_msg = str(err)
        if cache_path.exists():
            cached = json.loads(cache_path.read_text(encoding="utf-8"))
            cached["source"] = "cache"
            cached["error"] = err_msg
            return cached
        return {
            "classes": list(DEFAULT_CLASSES),
            "exam_types": list(DEFAULT_EXAM_TYPES),
            "exams": [],
            "source": "offline",
            "error": err_msg,
        }


def parse_offline_json(json_text: str) -> dict:
    root = json.loads(json_text)
    src = root.get("keys") or root.get("answerKeys") or root
    clean_keys = {}
    max_q = 0
    for s, qmap in src.items():
        ns = normalize_opt(s)
        if not ns or not isinstance(qmap, dict):
            continue
        cleaned = {}
        for q, a in qmap.items():
            na = normalize_opt(a)
            try:
                qn = int(str(q).strip())
            except ValueError:
                continue
            if 1 <= qn <= 50 and na:
                cleaned[str(qn)] = na
                max_q = max(max_q, qn)
        if cleaned:
            clean_keys[ns] = cleaned
    return {
        "id": "offline_json",
        "title": str(root.get("title") or "অফলাইন JSON উত্তরমালা").strip(),
        "className": str(root.get("className") or "").strip(),
        "examType": str(root.get("examType") or "").strip(),
        "subject": str(root.get("subject") or "").strip(),
        "totalQuestions": max(1, min(50, int(root.get("totalQuestions") or max_q or 50))),
        "positiveMark": float(root.get("positiveMark") if root.get("positiveMark") is not None else 1.0),
        "negativeMark": float(root.get("negativeMark") if root.get("negativeMark") is not None else 0.0),
        "answerKeys": clean_keys,
    }


def _safe_json_response(r: requests.Response) -> dict:
    txt = (r.text or "").strip()
    if txt.startswith("<") or "accounts.google.com" in r.url:
        raise RuntimeError(
            "Apps Script থেকে লগইন/HTML পেজ এসেছে — Google Apps Script-এ 'Who has access: Anyone' দিয়ে নতুন Deploy করুন"
        )
    try:
        return r.json()
    except Exception:
        raise RuntimeError(f"Apps Script সঠিক JSON দেয়নি (HTTP {r.status_code}): {txt[:120]}")


def test_apps_script_url(gas_url: str) -> dict:
    if not gas_url.strip():
        return {"ok": False, "message": "Apps Script URL ফাঁকা"}
    try:
        r = requests.get(gas_url.strip(), timeout=20, allow_redirects=True, verify=_ca_bundle())
        data = _safe_json_response(r)
        msg = str(data.get("message") or "")
        if "Multi-Tab" in msg:
            return {"ok": True, "mode": "batch", "message": "সংযোগ সফল! নতুন মাল্টি-ট্যাব Batch Code.gs চালু আছে।"}
        return {"ok": True, "mode": "legacy", "message": "সংযোগ সফল! (পুরোনো Code.gs — নতুন মাল্টি-ট্যাব Code.gs ডিপ্লয় করলে প্রতি ক্লাসে আলাদা ট্যাব হবে)"}
    except Exception as err:
        return {"ok": False, "message": str(err)}


def _single_sync_item(gas_url: str, class_name: str, subject: str, roll: str, marks: float) -> dict:
    payload = {
        "class_name": class_name.strip(),
        "roll": str(roll).strip(),
        "subject": subject.strip(),
        "marks": float(marks),
    }
    r = requests.post(
        gas_url.strip(),
        data=json.dumps(payload),
        headers={"Content-Type": "text/plain;charset=utf-8"},
        timeout=35,
        allow_redirects=True,
        verify=_ca_bundle(),
    )
    data = _safe_json_response(r)
    st = data.get("status")
    return {
        "status": "synced" if st == "success" else ("not_found" if st == "not_found" else "error"),
        "student_name": data.get("student_name", ""),
        "message": data.get("message", ""),
    }


def batch_sync_google_sheet(
    gas_url: str,
    class_name: str,
    subject: str,
    items: List[dict],
    chunk_size: int = 25,
) -> Dict[str, dict]:
    if not gas_url.strip():
        raise ValueError("Google Apps Script URL দেওয়া হয়নি")
    if not subject.strip():
        raise ValueError("Google Sheet কলামের নাম (বিষয়) দেওয়া হয়নি")

    outcomes: Dict[str, dict] = {}
    legacy_mode = False

    for start in range(0, len(items), chunk_size):
        chunk = items[start:start + chunk_size]
        if legacy_mode:
            for x in chunk:
                outcomes[str(x["roll"])] = _single_sync_item(gas_url, class_name, subject, x["roll"], x["marks"])
            continue

        payload = {
            "class_name": class_name.strip(),
            "subject": subject.strip(),
            "items": [{"roll": str(x["roll"]).strip(), "marks": float(x["marks"])} for x in chunk],
        }
        r = requests.post(
            gas_url.strip(),
            data=json.dumps(payload),
            headers={"Content-Type": "text/plain;charset=utf-8"},
            timeout=45,
            allow_redirects=True,
            verify=_ca_bundle(),
        )
        data = _safe_json_response(r)

        # Auto-fallback if user still has the older single-row Code.gs URL!
        if data.get("status") == "error" and "roll" in str(data.get("message", "")).lower():
            legacy_mode = True
            for x in chunk:
                outcomes[str(x["roll"])] = _single_sync_item(gas_url, class_name, subject, x["roll"], x["marks"])
            continue

        if data.get("status") != "ok":
            msg = data.get("message", "Apps Script error")
            for x in chunk:
                outcomes[str(x["roll"])] = {"status": "error", "student_name": "", "message": msg}
            continue

        for res in data.get("results", []):
            outcomes[str(res.get("roll", ""))] = {
                "status": "synced" if res.get("status") == "success" else res.get("status", "error"),
                "student_name": res.get("student_name", ""),
                "message": res.get("message", ""),
            }
    return outcomes
