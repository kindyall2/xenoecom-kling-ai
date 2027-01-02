"""
Kling AI Video Generator Backend - Xenoecom Studio
Hệ thống kết nối Klinggiare API + Supabase Cloud Database (Vĩnh Viễn) + Quản trị Admin
Không yêu cầu cài thêm thư viện (chạy 100% bằng Python tiêu chuẩn)
"""

import http.server
import socketserver
import json
import urllib.request
import urllib.error
import uuid
import os
import hashlib
import time
import re
import base64
import random
import string
import threading
import urllib.parse
import mimetypes
from concurrent.futures import ThreadPoolExecutor
import db

GROK_RR_LOCK = threading.Lock()
GROK_RR_INDEX = 0
MUSE_10S_RR_INDEX = 0
AIMU_DOWN_UNTIL = 0.0
AIMU_COOLDOWN_SEC = 120  # Khi Aimu.site lỗi 5xx/502/timeout -> tự chuyển thẳng sang SangTao.ai trong 2 phút rồi thử lại
MUSE_RETRY_LOCK = threading.Lock()
MUSE_RETRY_CACHE = {}       # {job_id: {muse_prompt, duration, aspect_ratio, image_urls, used_key, retries, created_at}}
MUSE_MAX_TOTAL_RETRIES = 2  # Tối đa tự tạo lại 2 lần / đơn (tổng tối đa 3 lượt) trên cả SangTao.ai <-> Aimu.site
MUSE_MAX_AIMU_RETRIES = 2   # Giữ tương thích tên cũ
MUSE_FAILOVER_IN_FLIGHT = set()
MUSE_FAILOVER_DONE = set()
MUSE_REFUNDED_JOBS = set()
GIFT_LOCK = threading.Lock()

PORT = int(os.environ.get("PORT", 8080))
API_BASE = "https://klinggiare.com"
API_KEY = os.environ.get("KLING_API_KEY", "kling_sk_6bV7-Nvtk9GruKUDL-uMl0OfUXQEldZt_3lQF0MyLhE")
KLING_BACKUP_KEYS = [
    k.strip() for k in os.environ.get(
        "KLING_BACKUP_KEYS",
        "kling_sk_K-6o9XWoTiZA27-SFgA1dEeaG1tB0PqduQU1tu380Go"
    ).split(",") if k.strip()
]
KLING_ALL_KEYS = []
for _kk in [API_KEY] + KLING_BACKUP_KEYS:
    if _kk and _kk not in KLING_ALL_KEYS:
        KLING_ALL_KEYS.append(_kk)
KLING_KEY_LOCK = threading.Lock()
KLING_WALLET_CACHE = {}     # {key: (balance_int, ts)}
KLING_OBJECT_KEY_MAP = {}   # {objectKey: api_key}
KLING_JOB_KEY_MAP = {}      # {str(job_id): api_key}
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "Theanh2025@")

# Cấu hình Muse Video (Chạy song song LinhStudio api.ngoctugroup.com + SangTao.ai API v2 + Aimu.site API v1)
NGOCTU_API_BASE = "https://api.ngoctugroup.com"
SANGTAO_API_BASE = "https://api.sangtao.ai/v2"
AIMU_API_BASE = "https://aimu.site/v1"
MUSE_MIN_DURATION = 6
MUSE_MAX_DURATION = 30
MUSE_PRICE_PER_SEC = 40      # 40đ/giây -> 6s=240đ, 10s=400đ, 15s=600đ, 20s=800đ, 25s=1.000đ, 30s=1.200đ
MUSE_CREDIT_PER_SEC = 0.4    # 0.4 credit/giây -> 6s=2.4cr, 10s=4cr, 20s=8cr, 30s=12cr
MUSE_MIN_KEY_CREDITS = 2.4   # Dưới 2.4 credits không tạo được video 6s nào nữa -> chuyển sang trạng thái Lỗi/Hết (không tự xoá mất)
MUSE_PRICE_MAP = {d: d * MUSE_PRICE_PER_SEC for d in range(MUSE_MIN_DURATION, MUSE_MAX_DURATION + 1)}
MUSE_CREDIT_MAP = {d: round(d * MUSE_CREDIT_PER_SEC, 1) for d in range(MUSE_MIN_DURATION, MUSE_MAX_DURATION + 1)}

GROK_TV_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"


class SangTaoMuseClient:
    """Client đồng bộ gọi SangTao.ai API v2 (https://api.sangtao.ai/v2) — Muse Video."""

    def __init__(self, api_key):
        self.api_key = (api_key or "").strip()

    def _headers(self, json_body=False):
        h = {
            "X-Api-Key": self.api_key,
            "Accept": "application/json",
            "User-Agent": GROK_TV_UA,
        }
        if json_body:
            h["Content-Type"] = "application/json"
        return h

    def _request(self, method, path, payload=None, timeout=35):
        url = f"{SANGTAO_API_BASE}{path}"
        body = json.dumps(payload).encode("utf-8") if payload is not None else None
        req = urllib.request.Request(url, data=body, headers=self._headers(json_body=(payload is not None)), method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                status = resp.status
                text = resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as e:
            status = e.code
            text = e.read().decode("utf-8", errors="replace")
        except Exception as e:
            raise RuntimeError(f"Lỗi kết nối SangTao.ai: {e}")

        try:
            data = json.loads(text)
        except Exception:
            if status >= 400:
                raise RuntimeError(f"SangTao HTTP {status}: {text[:240]}")
            raise RuntimeError(f"SangTao trả về dữ liệu không hợp lệ: {text[:200]}")

        if status >= 400 or data.get("success") is False:
            err_code = data.get("errorCode") or ""
            err_msg = data.get("error") or data.get("message") or text[:240]
            if err_code:
                raise RuntimeError(f"SangTao HTTP {status} ({err_code}): {err_msg}")
            raise RuntimeError(f"SangTao HTTP {status}: {err_msg}")
        return data.get("data") if isinstance(data.get("data"), dict) else data

    def get_balance_detail(self):
        d = self._request("GET", "/account/balance", timeout=20)
        if not isinstance(d, dict) or d.get("availableCredit") is None:
            raise RuntimeError(f"SangTao không trả về availableCredit: {str(d)[:160]}")
        avail = float(d.get("availableCredit"))
        locked_raw = d.get("lockedCredit")
        locked = float(locked_raw) if locked_raw is not None else 0.0
        return avail, locked

    def get_balance(self):
        avail, _ = self.get_balance_detail()
        return avail

    def upload_reference_image(self, filename, mime_type, file_bytes):
        if len(file_bytes) > 25 * 1024 * 1024:
            raise RuntimeError("Ảnh vượt quá 25MB")
        mime = (mime_type or "").lower().strip()
        if mime not in ("image/png", "image/jpeg", "image/webp"):
            mime = "image/jpeg"
        pdata = self._request("POST", "/images/presign", {"fileName": filename or "image.jpg", "contentType": mime}, timeout=30)
        upload_url = pdata.get("uploadUrl")
        method = str(pdata.get("method") or "PUT").upper()
        put_headers = dict(pdata.get("headers") or {"Content-Type": mime})
        put_headers.setdefault("User-Agent", GROK_TV_UA)
        public_url = pdata.get("url")
        if not upload_url or not public_url:
            raise RuntimeError(f"Presign không trả về uploadUrl/url: {pdata}")
        req2 = urllib.request.Request(upload_url, data=file_bytes, headers=put_headers, method=method)
        try:
            with urllib.request.urlopen(req2, timeout=90) as r2:
                _ = r2.read()
        except urllib.error.HTTPError as e:
            err_t = e.read().decode("utf-8", errors="replace")[:200]
            raise RuntimeError(f"Upload ảnh thất bại (HTTP {e.code}): {err_t}")
        return str(public_url)

    def generate_muse_video(self, prompt, duration=10, aspect_ratio="9:16", reference_images=None):
        dur = max(4, min(30, int(duration)))
        payload = {
            "model": "muse-video",
            "prompt": prompt,
            "aspectRatio": str(aspect_ratio),
            "duration": dur,
            "resolution": "720p",
            "server": "standard",
        }
        if reference_images:
            payload["referenceImages"] = reference_images[:20]
        return self._request("POST", "/videos/generations", payload, timeout=45)

    def get_video_job(self, job_id):
        return self._request("GET", f"/videos/generations/{urllib.parse.quote(str(job_id), safe='')}", timeout=25)


class AimuMuseClient:
    """Client đồng bộ gọi Aimu.site API v1 (https://api.aimu.site/v1) — Muse Video (OpenAI-compatible)."""

    def __init__(self, api_key):
        self.api_key = (api_key or "").strip()
        self.balance_unit = "credits"

    def _headers(self, json_body=False):
        h = {
            "Authorization": f"Bearer {self.api_key}",
            "Accept": "application/json",
            "User-Agent": GROK_TV_UA,
        }
        if json_body:
            h["Content-Type"] = "application/json"
        return h

    def _request(self, method, path, payload=None, timeout=35):
        url = f"{AIMU_API_BASE}{path}"
        body = json.dumps(payload).encode("utf-8") if payload is not None else None
        req = urllib.request.Request(url, data=body, headers=self._headers(json_body=(payload is not None)), method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                status = resp.status
                text = resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as e:
            status = e.code
            text = e.read().decode("utf-8", errors="replace")
        except Exception as e:
            raise RuntimeError(f"Lỗi kết nối Aimu.site: {e}")

        try:
            data = json.loads(text)
        except Exception:
            if status >= 400:
                raise RuntimeError(f"Aimu HTTP {status}: {text[:240]}")
            raise RuntimeError(f"Aimu trả về dữ liệu không hợp lệ: {text[:200]}")

        if status >= 400 or (isinstance(data, dict) and data.get("success") is False):
            err_obj = data.get("error") if isinstance(data, dict) else None
            if isinstance(err_obj, dict):
                err_msg = err_obj.get("message") or err_obj.get("code") or text[:240]
            else:
                err_msg = (data.get("error") or data.get("message")) if isinstance(data, dict) else text[:240]
            raise RuntimeError(f"Aimu HTTP {status}: {err_msg}")
        return data

    def get_balance_detail(self):
        d = self._request("GET", "/me", timeout=20)
        if not isinstance(d, dict):
            raise RuntimeError(f"Aimu /me trả về không hợp lệ: {str(d)[:160]}")
        # Tìm số dư sâu tới 3 cấp giống CIN AI TOOL (credits / đ / tokens / quota)
        scopes = []
        stack = [(d, 0)]
        while stack:
            cur, depth = stack.pop(0)
            scopes.append(cur)
            if depth >= 3:
                continue
            for sub_k in ("data", "key", "api_key", "user", "account", "credits", "balance", "wallet"):
                v = cur.get(sub_k)
                if isinstance(v, dict):
                    stack.append((v, depth + 1))

        candidates = (
            ("availableCredit", "credits"),
            ("credits_available", "credits"),
            ("credits_balance", "credits"),
            ("credit_balance", "credits"),
            ("balance_credits", "credits"),
            ("balance_vnd", "đ"),
            ("wallet_vnd", "đ"),
            ("remaining_vnd", "đ"),
            ("tokens_remaining", "tokens"),
            ("remaining_tokens", "tokens"),
            ("token_balance", "tokens"),
            ("quota_remaining", "quota"),
            ("remaining", "credits"),
            ("credits", "credits"),
            ("balance", "credits"),
            ("quota", "quota"),
        )
        avail = None
        for sc in scopes:
            for field, unit in candidates:
                val = sc.get(field)
                if val is None or isinstance(val, (bool, dict, list)):
                    continue
                try:
                    avail = float(val)
                    self.balance_unit = unit
                    break
                except Exception:
                    continue
            if avail is not None:
                break
        if avail is None:
            raise RuntimeError(f"Aimu /me không có trường số dư: {str(d)[:180]}")

        locked = 0.0
        for sc in scopes:
            for lk in ("lockedCredit", "locked_credit", "locked_balance", "locked"):
                val = sc.get(lk)
                if val is None or isinstance(val, (bool, dict, list)):
                    continue
                try:
                    locked = float(val)
                    break
                except Exception:
                    continue
        return avail, locked

    def get_balance(self):
        avail, _ = self.get_balance_detail()
        return avail

    def upload_reference_image(self, filename, mime_type, file_bytes):
        # api.aimu.site/v1 không có presign riêng — trả data URI base64 hoặc để /api/muse/upload-image ưu tiên SangTao/public host
        raise RuntimeError("Aimu không hỗ trợ presign upload")

    def generate_muse_video(self, prompt, duration=10, aspect_ratio="9:16", reference_images=None):
        dur = max(4, min(30, int(duration)))
        payload = {
            "model": "muse-video",
            "prompt": prompt,
            "duration": dur,
        }
        if aspect_ratio and str(aspect_ratio).lower() != "auto":
            payload["aspect_ratio"] = str(aspect_ratio)
        if reference_images:
            payload["reference_images"] = reference_images[:10]
        raw = self._request("POST", "/videos", payload, timeout=60)
        inner = raw.get("data") if isinstance(raw, dict) and isinstance(raw.get("data"), dict) else raw
        tid = ""
        if isinstance(inner, dict):
            tid = str(inner.get("jobId") or inner.get("job_id") or inner.get("taskId") or inner.get("task_id") or inner.get("id") or "").strip()
        if not tid and isinstance(raw, dict):
            tid = str(raw.get("jobId") or raw.get("job_id") or raw.get("taskId") or raw.get("task_id") or raw.get("id") or "").strip()
        return {"jobId": tid, "raw": raw}

    @staticmethod
    def _extract_video_url(obj):
        if not isinstance(obj, dict):
            return ""
        for k in ("media_url", "resultUrl", "result_url", "video_url", "videoUrl", "output_url", "outputUrl", "url", "download_url"):
            v = obj.get(k)
            if isinstance(v, str) and v.startswith(("http://", "https://")):
                return v.strip()
        for list_k in ("outputs", "data", "videos", "results"):
            arr = obj.get(list_k)
            if isinstance(arr, list):
                for item in arr:
                    if isinstance(item, str) and item.startswith(("http://", "https://")):
                        return item.strip()
                    if isinstance(item, dict):
                        u = AimuMuseClient._extract_video_url(item)
                        if u:
                            return u
            elif isinstance(arr, dict):
                u = AimuMuseClient._extract_video_url(arr)
                if u:
                    return u
        for sub_k in ("result", "output", "video", "task"):
            sub = obj.get(sub_k)
            if isinstance(sub, str) and sub.startswith(("http://", "https://")):
                return sub.strip()
            if isinstance(sub, dict):
                u = AimuMuseClient._extract_video_url(sub)
                if u:
                    return u
        return ""

    def get_video_job(self, job_id):
        raw = self._request("GET", f"/videos/{urllib.parse.quote(str(job_id), safe='')}", timeout=40)
        inner = raw.get("data") if isinstance(raw, dict) and isinstance(raw.get("data"), dict) else raw
        raw_st = ""
        if isinstance(inner, dict):
            raw_st = str(inner.get("status") or inner.get("state") or "").lower()
        if not raw_st and isinstance(raw, dict):
            raw_st = str(raw.get("status") or raw.get("state") or "").lower()
        if raw_st in ("complete", "completed", "succeeded", "success", "done", "finished"):
            norm_st = "complete"
        elif raw_st in ("error", "failed", "canceled", "cancelled"):
            norm_st = "failed"
        else:
            norm_st = "processing"
        vurl = self._extract_video_url(raw) or self._extract_video_url(inner)
        if vurl and norm_st == "processing" and raw_st == "":
            norm_st = "complete"
        if norm_st == "complete" and job_id and (not vurl or "aimu.site" in vurl.lower()):
            vurl = f"/api/aimu-video?id={urllib.parse.quote(str(job_id), safe='')}"
        err_msg = ""
        for src in (inner, raw):
            if isinstance(src, dict) and (src.get("error") or src.get("message")):
                em = src.get("error") or src.get("message")
                err_msg = em.get("message") if isinstance(em, dict) else str(em)
                break
        return {"status": norm_st, "resultUrl": vurl, "error": str(err_msg or "")}


class NgoctuMuseClient:
    """Client đồng bộ gọi Linh Studio AI (https://api.ngoctugroup.com) — Muse Video 2 (20đ/giây, 5 concurrent)."""

    def __init__(self, api_key):
        self.api_key = (api_key or "").strip()
        self.balance_unit = "đ"

    def _headers(self, json_body=False, idem_key=None):
        h = {
            "Authorization": f"Bearer {self.api_key}",
            "Accept": "application/json",
            "User-Agent": GROK_TV_UA,
        }
        if json_body:
            h["Content-Type"] = "application/json"
        if idem_key:
            h["Idempotency-Key"] = str(idem_key)
        return h

    def _request(self, method, path, payload=None, timeout=40, idem_key=None):
        url = f"{NGOCTU_API_BASE}{path}"
        body = json.dumps(payload).encode("utf-8") if payload is not None else None
        req = urllib.request.Request(
            url,
            data=body,
            headers=self._headers(json_body=(payload is not None), idem_key=idem_key),
            method=method,
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                status = resp.status
                text = resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as e:
            status = e.code
            text = e.read().decode("utf-8", errors="replace")
        except Exception as e:
            raise RuntimeError(f"Lỗi kết nối LinhStudio: {e}")

        try:
            data = json.loads(text)
        except Exception:
            raise RuntimeError(f"LinhStudio HTTP {status}: {text[:240]}")

        if status >= 400:
            err_msg = ""
            if isinstance(data, dict):
                ev = data.get("error") or data.get("detail") or data.get("message")
                err_msg = ev.get("message") if isinstance(ev, dict) else str(ev or "")
            raise RuntimeError(f"LinhStudio HTTP {status}: {err_msg or text[:240]}")
        return data

    def get_balance_detail(self):
        d = self._request("GET", "/v1/me", timeout=8)
        if not isinstance(d, dict):
            raise RuntimeError("LinhStudio /v1/me không hợp lệ")
        avail = float(d.get("available_vnd") if d.get("available_vnd") is not None else (d.get("balance_vnd") or 0))
        held = float(d.get("held_vnd") or 0)
        return avail, held

    def get_balance(self):
        avail, _ = self.get_balance_detail()
        return avail

    def upload_reference_image(self, filename, mime_type, file_bytes):
        # LinhStudio hỗ trợ data URL trực tiếp trong JSON -> không cần presign riêng; để upload-image ưu tiên SangTao/public host trước
        raise RuntimeError("LinhStudio không hỗ trợ presign upload")

    def generate_muse_video(self, prompt, duration=10, aspect_ratio="9:16", reference_images=None):
        dur = max(4, min(30, int(duration)))
        payload = {
            "model": "muse-video-2.0",
            "prompt": prompt,
            "duration": dur,
            "resolution": "720p",
        }
        if aspect_ratio and str(aspect_ratio).lower() != "auto":
            payload["aspect_ratio"] = str(aspect_ratio)
        if reference_images:
            payload["images"] = list(reference_images)[:10]
        raw = self._request("POST", "/v1/videos", payload, timeout=25, idem_key=uuid.uuid4().hex)
        tid = str(raw.get("id") or raw.get("task_id") or "").strip() if isinstance(raw, dict) else ""
        return {"jobId": tid, "raw": raw}

    def get_video_job(self, job_id):
        try:
            raw = self._request("GET", f"/v1/videos/{urllib.parse.quote(str(job_id), safe='')}", timeout=30)
        except Exception as ex:
            low_ex = str(ex).lower()
            if "http 404" in low_ex or "tác vụ không tồn tại" in low_ex or "task not found" in low_ex:
                return {"status": "failed", "resultUrl": "", "error": str(ex)}
            raise
        raw_st = str((raw or {}).get("status") or "").lower()
        if raw_st in ("completed", "complete", "succeeded", "success", "done"):
            norm_st = "complete"
        elif raw_st in ("failed", "error", "canceled", "cancelled"):
            norm_st = "failed"
        else:
            norm_st = "processing"
        vurl = ""
        if isinstance(raw, dict):
            res_obj = raw.get("result") if isinstance(raw.get("result"), dict) else {}
            vid_obj = raw.get("video") if isinstance(raw.get("video"), dict) else {}
            for cand in (res_obj.get("url"), vid_obj.get("url"), raw.get("url")):
                if isinstance(cand, str) and cand.startswith(("http://", "https://")):
                    vurl = cand.strip()
                    break
        err_msg = ""
        if isinstance(raw, dict) and raw.get("error"):
            ev = raw.get("error")
            err_msg = ev.get("message") if isinstance(ev, dict) else str(ev)
        return {"status": norm_st, "resultUrl": vurl, "error": str(err_msg or "")}


def is_aimu_key(api_key):
    return (api_key or "").strip().startswith(("sk-rs-", "afk_"))


def is_ngoctu_key(api_key):
    return (api_key or "").strip().startswith("mk_")


def get_muse_client(api_key):
    if is_ngoctu_key(api_key):
        return NgoctuMuseClient(api_key)
    if is_aimu_key(api_key):
        return AimuMuseClient(api_key)
    return SangTaoMuseClient(api_key)


def get_muse_provider_name(api_key):
    if is_ngoctu_key(api_key):
        return "LinhStudio"
    if is_aimu_key(api_key):
        return "Aimu.site"
    return "SangTao.ai"


def format_muse_balance(val, unit="credits"):
    if unit == "đ":
        return f"{int(round(val)):,} đ".replace(",", ".")
    if unit == "tokens":
        if val >= 1_000_000_000:
            return f"{val / 1_000_000_000:.2f}B tokens"
        if val >= 1_000_000:
            return f"{val / 1_000_000:.1f}M tokens"
        if val >= 1_000:
            return f"{val / 1_000:.1f}K tokens"
        return f"{int(val)} tokens"
    if unit == "quota":
        return f"{int(round(val)):,} quota".replace(",", ".")
    txt = str(int(val)) if float(val).is_integer() else f"{val:.1f}"
    return f"{txt} credits"


def save_muse_retry_ctx(job_id, muse_prompt, duration, aspect_ratio, image_urls, retries=0, used_key=""):
    """Lưu thông số gốc (gồm cả ảnh tham chiếu & key đã dùng) để watchdog và API tự tạo lại 2 chiều SangTao.ai <-> Aimu.site nếu job lỗi."""
    now = time.time()
    with MUSE_RETRY_LOCK:
        stale = [k for k, v in MUSE_RETRY_CACHE.items() if now - v.get("created_at", 0) > 21600]
        for k in stale:
            MUSE_RETRY_CACHE.pop(k, None)
        if len(MUSE_FAILOVER_DONE) > 4000:
            MUSE_FAILOVER_DONE.clear()
        if len(MUSE_REFUNDED_JOBS) > 4000:
            MUSE_REFUNDED_JOBS.clear()
        MUSE_RETRY_CACHE[str(job_id)] = {
            "muse_prompt": muse_prompt,
            "duration": int(duration),
            "aspect_ratio": str(aspect_ratio),
            "image_urls": list(image_urls or []),
            "used_key": str(used_key or "").strip(),
            "retries": int(retries),
            "created_at": now,
        }


def finalize_muse_failure(job_id, fallback_user_id=None, fallback_cost=0):
    """Đánh dấu lỗi và hoàn tiền ĐÚNG 1 LẦN (chống hoàn tiền trùng giữa watchdog và trình duyệt khách)."""
    jid = str(job_id or "").strip()
    if not jid:
        return False
    with MUSE_RETRY_LOCK:
        if jid in MUSE_REFUNDED_JOBS or jid in MUSE_FAILOVER_IN_FLIGHT:
            return False
        MUSE_REFUNDED_JOBS.add(jid)
        MUSE_RETRY_CACHE.pop(jid, None)
    try:
        fresh = db.get_grok_video_by_call_id(jid)
        if not fresh or fresh.get("status") != "processing":
            return False
        db.update_grok_video_failed(jid)
        uid = fresh.get("user_id") or fallback_user_id
        amt = int(fresh.get("cost") or fallback_cost or 0)
        if uid and amt > 0:
            db.adjust_user_balance(uid, amt)
        return True
    except Exception as ex:
        print(f"[MUSE-REFUND] Error finalizing {jid}: {ex}", flush=True)
        return False


def is_video_url_dead(vurl):
    """Chỉ trả True khi file MP4 chắc chắn bị mất (HTTP 404/410 xác nhận 2 lần). Không đánh dấu chết khi 502/503/timeout tạm thời."""
    u = str(vurl or "").strip()
    low_u = u.lower()
    if not u or ("aimu.site" not in low_u and "ngoctugroup.com" not in low_u):
        return False
    for attempt in range(2):
        try:
            rq = urllib.request.Request(u, headers={"User-Agent": GROK_TV_UA, "Range": "bytes=0-15"})
            with urllib.request.urlopen(rq, timeout=8) as resp:
                return False
        except urllib.error.HTTPError as he:
            if he.code in (404, 410):
                if attempt == 0:
                    time.sleep(0.8)
                    continue
                return True
            return False
        except Exception:
            return False
    return False


def is_aimu_failover_error(err_msg):
    low = str(err_msg or "").lower()
    if any(b in low for b in ("policy", "safety", "nsfw", "prohibited", "blocked", "vi phạm", "bị cấm", "copyright", "bản quyền")):
        return False
    return any(w in low for w in (
        "media subscribe timed out",
        "subscribe timed out",
        "media_404_not_found",
        "timed out",
        "timeout",
        "wss error",
        "no video resource",
        "giới hạn tạo video",
        "upstream_error",
        "generation_failed",
        "bad gateway",
        "internal error",
        "server error",
        "404",
        "502",
        "503",
        "504",
    ))


def is_sangtao_retryable_error(err_msg):
    """Tự động tạo lại khi SangTao.ai gặp lỗi tạm thời / QA / timeout — không retry lỗi vi phạm chính sách."""
    low = str(err_msg or "").lower()
    if any(b in low for b in ("policy", "safety", "nsfw", "prohibited", "blocked", "vi phạm", "bị cấm", "copyright", "bản quyền")):
        return False
    return any(w in low for w in (
        "video_qa_failed",
        "failed quality checks",
        "wrong length",
        "frame size",
        "image_tool_unavailable",
        "run_timeout",
        "agent_queue_full",
        "không tạo được ảnh/video",
        "temporary problem",
        "replied with text only",
        "did not create",
        "generation_failed",
        "upstream_error",
        "timeout",
        "timed out",
        "try again",
        "internal error",
        "server error",
        "bad gateway",
        "404",
        "tác vụ không tồn tại",
        "task not found",
        "no module named",
        "hết thời gian chờ tạo",
        "không phản hồi",
        "khởi động lại",
        "cannot access free variable",
        "tệp tham chiếu",
        "khung tải tệp",
        "502",
        "503",
        "504",
    ))


def try_failover_aimu_job_to_sangtao(old_job_id, old_used_key, err_msg):
    """Tự động chuyển tiếp/tạo lại 2 chiều tối đa MUSE_MAX_TOTAL_RETRIES (2 lần) mỗi đơn:
    - SangTao.ai lỗi tạm thời/QA -> retry 1 lần trên key SangTao.ai khác; nếu vẫn lỗi/hết hàng -> chuyển sang Aimu.site!
    - Aimu.site lỗi Timeout/upstream -> ưu tiên SangTao.ai; hết hàng/lỗi -> tạo lại trên key Aimu.site khác!
    """
    old_job_id = str(old_job_id or "").strip()
    if not old_job_id:
        return None
    old_is_aimu = is_aimu_key(old_used_key)
    if old_is_aimu and not is_aimu_failover_error(err_msg):
        return None
    if (not old_is_aimu) and not is_sangtao_retryable_error(err_msg):
        return None
    with MUSE_RETRY_LOCK:
        if old_job_id in MUSE_FAILOVER_DONE or old_job_id in MUSE_FAILOVER_IN_FLIGHT:
            return None
        ctx = MUSE_RETRY_CACHE.get(old_job_id)
        if not ctx:
            return None
        MUSE_FAILOVER_IN_FLIGHT.add(old_job_id)

    try:
        dur = max(MUSE_MIN_DURATION, min(MUSE_MAX_DURATION, int(ctx["duration"])))
        cur_retries = int(ctx.get("retries") or 0)
        if cur_retries >= MUSE_MAX_TOTAL_RETRIES:
            print(f"[MUSE-RETRY] {old_job_id} đã tạo lại đủ {cur_retries}/{MUSE_MAX_TOTAL_RETRIES} lần -> dừng và hoàn tiền khách", flush=True)
            return None
        min_credits = round(dur * MUSE_CREDIT_PER_SEC, 1)

        all_paid = db.get_active_grok_keys()
        all_free = db.get_active_muse_10s_keys()

        paid_st = [k for k in all_paid if (not is_aimu_key(k.get("api_key"))) and (not is_ngoctu_key(k.get("api_key")))]
        free_st = [k for k in all_free if (not is_aimu_key(k.get("api_key"))) and (not is_ngoctu_key(k.get("api_key")))]
        st_pool = (free_st + paid_st) if dur <= 10 else paid_st
        paid_ai = [k for k in all_paid if is_aimu_key(k.get("api_key"))]
        free_ai = [k for k in all_free if is_aimu_key(k.get("api_key"))]
        aimu_pool = (free_ai + paid_ai) if dur <= 10 else paid_ai
        paid_nt = [k for k in all_paid if is_ngoctu_key(k.get("api_key"))]
        free_nt = [k for k in all_free if is_ngoctu_key(k.get("api_key"))]
        nt_pool = (free_nt + paid_nt) if dur <= 10 else paid_nt
        old_is_ngoctu = is_ngoctu_key(old_used_key)

        def _order_diff_first(pool):
            old_k = (old_used_key or "").strip()
            diff_k = [k for k in pool if (k.get("api_key") or "").strip() != old_k]
            same_k = [k for k in pool if (k.get("api_key") or "").strip() == old_k]
            return diff_k + same_k

        def _try_ngoctu(cands, label):
            for k in cands:
                k_status = k.get("status") or "active"
                try:
                    cli = NgoctuMuseClient(k["api_key"])
                    bal, _locked = cli.get_balance_detail()
                    min_vnd = dur * 20
                    if bal < min_vnd:
                        continue
                    gen_res = cli.generate_muse_video(
                        prompt=ctx["muse_prompt"],
                        duration=dur,
                        aspect_ratio=ctx["aspect_ratio"],
                        reference_images=ctx["image_urls"] if ctx["image_urls"] else None,
                    )
                    new_job_id = str(gen_res.get("jobId") or gen_res.get("job_id") or "").strip()
                    if not new_job_id or new_job_id == old_job_id:
                        continue
                    db.mark_grok_key_status(k["id"], k_status, f"[LinhStudio] Còn ~{format_muse_balance(max(0, bal - min_vnd), 'đ')}")
                    db.replace_muse_video_job(old_job_id, new_job_id, k["api_key"])
                    save_muse_retry_ctx(new_job_id, ctx["muse_prompt"], dur, ctx["aspect_ratio"], ctx["image_urls"], retries=cur_retries + 1, used_key=k["api_key"])
                    with MUSE_RETRY_LOCK:
                        MUSE_FAILOVER_DONE.add(old_job_id)
                        MUSE_RETRY_CACHE.pop(old_job_id, None)
                    print(f"[{label}] {old_job_id} ({str(err_msg)[:60]}) -> LinhStudio {new_job_id} (key #{k['id']}, retry {cur_retries + 1}/{MUSE_MAX_TOTAL_RETRIES}, {dur}s)", flush=True)
                    return new_job_id
                except Exception as nt_err:
                    print(f"[{label}] LinhStudio key #{k['id']} failed: {str(nt_err)[:160]}", flush=True)
                    continue
            return None

        def _try_sangtao(cands, label):
            for k in cands:
                k_status = k.get("status") or "active"
                try:
                    cli = SangTaoMuseClient(k["api_key"])
                    bal, _locked = cli.get_balance_detail()
                    if bal < min_credits:
                        continue
                    gen_res = cli.generate_muse_video(
                        prompt=ctx["muse_prompt"],
                        duration=dur,
                        aspect_ratio=ctx["aspect_ratio"],
                        reference_images=ctx["image_urls"] if ctx["image_urls"] else None,
                    )
                    new_job_id = str(gen_res.get("jobId") or gen_res.get("job_id") or "").strip()
                    if not new_job_id or new_job_id == old_job_id:
                        continue
                    est_left = max(0.0, round(bal - min_credits, 1))
                    db.mark_grok_key_status(k["id"], k_status, f"[SangTao.ai] Còn ~{format_muse_balance(est_left, 'credits')}")
                    db.replace_muse_video_job(old_job_id, new_job_id, k["api_key"])
                    save_muse_retry_ctx(new_job_id, ctx["muse_prompt"], dur, ctx["aspect_ratio"], ctx["image_urls"], retries=cur_retries + 1, used_key=k["api_key"])
                    with MUSE_RETRY_LOCK:
                        MUSE_FAILOVER_DONE.add(old_job_id)
                        MUSE_RETRY_CACHE.pop(old_job_id, None)
                    print(f"[{label}] {old_job_id} ({str(err_msg)[:60]}) -> SangTao {new_job_id} (key #{k['id']}, retry {cur_retries + 1}/{MUSE_MAX_TOTAL_RETRIES}, {dur}s)", flush=True)
                    return new_job_id
                except Exception as st_err:
                    print(f"[{label}] SangTao key #{k['id']} failed: {str(st_err)[:160]}", flush=True)
                    continue
            return None

        def _try_aimu(cands, label):
            for k in cands:
                k_status = k.get("status") or "active"
                try:
                    cli = AimuMuseClient(k["api_key"])
                    bal, _locked = cli.get_balance_detail()
                    unit = getattr(cli, "balance_unit", "credits")
                    min_need = 1000.0 if unit == "tokens" else (1.0 if unit in ("đ", "quota") else min_credits)
                    if bal < min_need:
                        continue
                    gen_res = cli.generate_muse_video(
                        prompt=ctx["muse_prompt"],
                        duration=dur,
                        aspect_ratio=ctx["aspect_ratio"],
                        reference_images=ctx["image_urls"] if ctx["image_urls"] else None,
                    )
                    new_job_id = str(gen_res.get("jobId") or gen_res.get("job_id") or "").strip()
                    if not new_job_id or new_job_id == old_job_id:
                        continue
                    db.mark_grok_key_status(k["id"], k_status, f"[Aimu.site] Còn {format_muse_balance(bal, unit)}")
                    db.replace_muse_video_job(old_job_id, new_job_id, k["api_key"])
                    save_muse_retry_ctx(new_job_id, ctx["muse_prompt"], dur, ctx["aspect_ratio"], ctx["image_urls"], retries=cur_retries + 1, used_key=k["api_key"])
                    with MUSE_RETRY_LOCK:
                        MUSE_FAILOVER_DONE.add(old_job_id)
                        MUSE_RETRY_CACHE.pop(old_job_id, None)
                    print(f"[{label}] {old_job_id} ({str(err_msg)[:60]}) -> Aimu {new_job_id} (key #{k['id']}, retry {cur_retries + 1}/{MUSE_MAX_TOTAL_RETRIES}, {dur}s)", flush=True)
                    return new_job_id
                except Exception as ai_err:
                    print(f"[{label}] Aimu key #{k['id']} failed: {str(ai_err)[:160]}", flush=True)
                    continue
            return None

        # Nhánh 0: Job gốc trên LinhStudio -> ưu tiên Aimu.site -> LinhStudio key khác -> SangTao.ai
        if old_is_ngoctu:
            if aimu_pool:
                nid = _try_aimu(_order_diff_first(aimu_pool), "MUSE-NT-TO-AIMU")
                if nid:
                    return nid
            if nt_pool:
                nid = _try_ngoctu(_order_diff_first(nt_pool), "MUSE-RETRY-NT")
                if nid:
                    return nid
            if st_pool:
                return _try_sangtao(_order_diff_first(st_pool), "MUSE-NT-TO-STAI")
            return None

        # Nhánh 1: Job gốc trên SangTao.ai -> ưu tiên LinhStudio -> Aimu.site -> SangTao key khác
        if not old_is_aimu:
            if nt_pool:
                nid = _try_ngoctu(_order_diff_first(nt_pool), "MUSE-STAI-TO-NT")
                if nid:
                    return nid
            if aimu_pool:
                nid = _try_aimu(_order_diff_first(aimu_pool), "MUSE-FAILOVER-TO-AIMU")
                if nid:
                    return nid
            if st_pool:
                return _try_sangtao(_order_diff_first(st_pool), "MUSE-RETRY-STAI")
            return None

        # Nhánh 2: Job gốc trên Aimu.site -> ưu tiên LinhStudio -> Aimu key khác -> SangTao.ai
        if nt_pool:
            nid = _try_ngoctu(nt_pool, "MUSE-AIMU-TO-NT")
            if nid:
                return nid
        if aimu_pool:
            nid = _try_aimu(_order_diff_first(aimu_pool), "MUSE-RETRY-AIMU")
            if nid:
                return nid
        if st_pool:
            return _try_sangtao(st_pool, "MUSE-FAILOVER")
        return None
    finally:
        with MUSE_RETRY_LOCK:
            MUSE_FAILOVER_IN_FLIGHT.discard(old_job_id)


def muse_retry_watchdog_loop():
    """Luồng nền kiểm tra định kỳ các đơn Muse 2 đang chờ — tự tạo lại & trả video ngay cả khi khách đã đóng tab."""
    while True:
        time.sleep(25)
        try:
            now = time.time()
            with MUSE_RETRY_LOCK:
                snapshot = [
                    (jid, dict(ctx))
                    for jid, ctx in MUSE_RETRY_CACHE.items()
                    if (now - ctx.get("created_at", 0) >= 15)
                    and ctx.get("used_key")
                    and jid not in MUSE_FAILOVER_IN_FLIGHT
                    and jid not in MUSE_REFUNDED_JOBS
                ]
            snapshot.sort(key=lambda x: x[1].get("created_at", 0))
            for jid, ctx in snapshot[:12]:
                try:
                    rec = db.get_grok_video_by_call_id(jid)
                    if not rec or rec.get("status") in ("success", "failed"):
                        with MUSE_RETRY_LOCK:
                            MUSE_RETRY_CACHE.pop(jid, None)
                        continue
                    ukey = rec.get("used_key") or ctx.get("used_key") or ""
                    cli = get_muse_client(ukey)
                    st_res = cli.get_video_job(jid)
                    st = str(st_res.get("status") or "processing").lower()
                    vurl = str(st_res.get("resultUrl") or "").strip()
                    if st == "complete" and vurl:
                        if is_video_url_dead(vurl):
                            print(f"[MUSE-WATCHDOG] Dead 404 media for {jid}: {vurl[:80]} -> retry/failover", flush=True)
                            new_jid = try_failover_aimu_job_to_sangtao(jid, ukey, "media_404_not_found")
                            if not new_jid:
                                finalize_muse_failure(jid, rec.get("user_id"), rec.get("cost"))
                            continue
                        db.update_grok_video_url(jid, vurl)
                        with MUSE_RETRY_LOCK:
                            MUSE_RETRY_CACHE.pop(jid, None)
                        print(f"[MUSE-WATCHDOG] Complete {jid} -> saved URL", flush=True)
                    elif st in ("error", "failed", "canceled", "cancelled"):
                        raw_err = f"{st_res.get('error') or ''} {st_res.get('failureKind') or ''}".strip()
                        print(f"[MUSE-WATCHDOG] Detected failed {jid}: {raw_err[:120]}", flush=True)
                        new_jid = try_failover_aimu_job_to_sangtao(jid, ukey, raw_err)
                        if not new_jid:
                            finalize_muse_failure(jid, rec.get("user_id"), rec.get("cost"))
                except Exception:
                    continue
        except Exception as loop_err:
            print(f"[MUSE-WATCHDOG] Loop err: {loop_err}", flush=True)


GROK_USER_AGENT = GROK_TV_UA


def is_sangtao_key_dead_error(err_str):
    """Chỉ trả True khi API Key SangTao.ai CHẮC CHẮN sai hoặc bị thu hồi (HTTP 401). Không xoá key khi gặp lỗi mạng/403/429/5xx tạm thời."""
    low = str(err_str or "").lower()
    return any(w in low for w in ("http 401", "unauthorized", "invalid api key", "invalid_api_key", "api key not found"))


def sanitize_customer_error(msg, fallback="Hệ thống AI đang bận hoặc bảo trì tạm thời. Số dư của bạn đã được hoàn lại, vui lòng thử lại sau ít phút!"):
    """Ẩn tuyệt đối tên nhà cung cấp, URL API, thông tin key/credit nội bộ trước khi trả lỗi về cho khách hàng."""
    s = str(msg or "").strip()
    if not s:
        return fallback
    low = s.lower()
    leak_words = (
        "aimu", "sangtao", "klinggiare", "cinai", "ngoctugroup", "linhstudio", "linh studio", "afanta",
        "stai_", "sk-rs-", "afk_", "kling_sk_", "mk_", "api_key", "api key",
        "key kế tiếp", "tạm ngưng", "kho api", "hết key", "mã tác vụ từ",
        "credit", "availablecredit", "token", "quota", "estimate_cost",
        "insufficient_balance", "wallet balance", "not enough to cover",
        "http 4", "http 5", "https://", "http://", "/v1/", "/v2/", "retry-after",
        "agent_queue_full", "unauthorized", "forbidden", "traceback",
    )
    if any(w in low for w in leak_words):
        return fallback
    return s


def auto_hide_grok_if_empty():
    """Tự động ẩn tab Muse Video khi cả 2 kho (Trả phí & Miễn phí 10s) CHẮC CHẮN hết sạch key (xác nhận 2 lần trực tiếp từ Supabase, tuyệt đối không ẩn nhầm khi lỗi mạng)."""
    try:
        if not db.is_supabase_enabled():
            return False
        for attempt in range(2):
            rows = db.s_req("grok_api_keys?status=in.(active,active_10s)&select=id&limit=1")
            if not isinstance(rows, list) or len(rows) > 0:
                return False
            if attempt == 0:
                time.sleep(0.5)
        cfg = db.get_site_config()
        if cfg.get("showMuse", True):
            new_tab = "image" if cfg.get("defaultTab") == "muse" else cfg.get("defaultTab", "image")
            db.save_site_config(default_tab=new_tab, show_muse=False)
            print("[MUSE] Confirmed 0 active/active_10s keys twice -> auto-hid Muse tab", flush=True)
            return True
    except Exception as e:
        print("[MUSE] auto_hide_grok_if_empty skipped due to DB error:", e, flush=True)
    return False


def upload_image_to_public_host(filename, content_type, file_bytes):
    safe_name = re.sub(r'["\r\n]', "_", filename or "image.jpg")
    ct = content_type or mimetypes.guess_type(safe_name)[0] or "image/jpeg"
    # 1. Litterbox (72h direct URL)
    try:
        boundary = f"----XenoGrokBoundary{uuid.uuid4().hex}"
        body = b"".join([
            f'--{boundary}\r\nContent-Disposition: form-data; name="reqtype"\r\n\r\nfileupload\r\n'.encode("utf-8"),
            f'--{boundary}\r\nContent-Disposition: form-data; name="time"\r\n\r\n72h\r\n'.encode("utf-8"),
            f'--{boundary}\r\nContent-Disposition: form-data; name="fileToUpload"; filename="{safe_name}"\r\nContent-Type: {ct}\r\n\r\n'.encode("utf-8"),
            file_bytes,
            f"\r\n--{boundary}--\r\n".encode("utf-8"),
        ])
        req = urllib.request.Request(
            "https://litterbox.catbox.moe/resources/internals/api.php",
            data=body,
            headers={"User-Agent": GROK_USER_AGENT, "Content-Type": f"multipart/form-data; boundary={boundary}", "Content-Length": str(len(body))},
            method="POST"
        )
        with urllib.request.urlopen(req, timeout=45) as resp:
            url = resp.read().decode("utf-8", errors="replace").strip()
            if resp.status == 200 and url.startswith(("http://", "https://")):
                return True, url
    except Exception:
        pass
    # 2. Uguu.se fallback
    try:
        boundary = f"----XenoGrokBoundary{uuid.uuid4().hex}"
        body = b"".join([
            f'--{boundary}\r\nContent-Disposition: form-data; name="files[]"; filename="{safe_name}"\r\nContent-Type: {ct}\r\n\r\n'.encode("utf-8"),
            file_bytes,
            f"\r\n--{boundary}--\r\n".encode("utf-8"),
        ])
        req = urllib.request.Request(
            "https://uguu.se/upload",
            data=body,
            headers={"User-Agent": GROK_USER_AGENT, "Content-Type": f"multipart/form-data; boundary={boundary}", "Content-Length": str(len(body))},
            method="POST"
        )
        with urllib.request.urlopen(req, timeout=45) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
            files = data.get("files") or []
            if files and files[0].get("url"):
                return True, files[0]["url"]
    except Exception:
        pass
    # 3. Tmpfiles fallback
    try:
        boundary = f"----XenoGrokBoundary{uuid.uuid4().hex}"
        body = b"".join([
            f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{safe_name}"\r\nContent-Type: {ct}\r\n\r\n'.encode("utf-8"),
            file_bytes,
            f"\r\n--{boundary}--\r\n".encode("utf-8"),
        ])
        req = urllib.request.Request(
            "https://tmpfiles.org/api/v1/upload",
            data=body,
            headers={"User-Agent": GROK_USER_AGENT, "Content-Type": f"multipart/form-data; boundary={boundary}", "Content-Length": str(len(body))},
            method="POST"
        )
        with urllib.request.urlopen(req, timeout=45) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
            raw_url = (data.get("data") or {}).get("url") or ""
            if raw_url:
                return True, raw_url.replace("http://", "https://").replace("tmpfiles.org/", "tmpfiles.org/dl/", 1)
    except Exception as e:
        return False, str(e)
    return False, "Không thể tải ảnh lên máy chủ trung gian"

# Token tĩnh cho Admin - đảm bảo không bị logout khi khởi động lại server
ADMIN_STATIC_TOKEN = "xenoecom_adm_" + hashlib.sha256(("xenoecom_admin_salt_" + ADMIN_PASSWORD).encode("utf-8")).hexdigest()[:24]
ADMIN_TOKENS = set([ADMIN_STATIC_TOKEN])

def hash_password(password):
    return hashlib.sha256(("xenoecom_salt_" + password).encode("utf-8")).hexdigest()

def get_kling_wallet_balance(key, force=False):
    now = time.time()
    with KLING_KEY_LOCK:
        cached = KLING_WALLET_CACHE.get(key)
        if not force and cached and (now - cached[1]) < 25:
            return cached[0]
    try:
        rq = urllib.request.Request(
            f"{API_BASE}/api/v1/ext/wallet",
            headers={"Authorization": f"Bearer {key}", "User-Agent": "Mozilla/5.0"}
        )
        with urllib.request.urlopen(rq, timeout=5) as res:
            bal = int(json.loads(res.read().decode("utf-8")).get("balance") or 0)
        with KLING_KEY_LOCK:
            KLING_WALLET_CACHE[key] = (bal, now)
        return bal
    except Exception:
        with KLING_KEY_LOCK:
            return KLING_WALLET_CACHE.get(key, (0, 0))[0]


def get_active_kling_key(min_balance=1000):
    """Ưu tiên dùng key đầu (tiêu hết số dư cũ), tự động chuyển sang key kế tiếp khi hết tiền."""
    for key in KLING_ALL_KEYS:
        if get_kling_wallet_balance(key) >= min_balance:
            return key
    return KLING_ALL_KEYS[-1] if KLING_ALL_KEYS else API_KEY


def remember_kling_object_key(obj_key, api_key):
    if not obj_key or not api_key:
        return
    with KLING_KEY_LOCK:
        if len(KLING_OBJECT_KEY_MAP) > 4000:
            KLING_OBJECT_KEY_MAP.clear()
        KLING_OBJECT_KEY_MAP[str(obj_key)] = api_key


def remember_kling_job_key(job_id, api_key):
    if not job_id or not api_key:
        return
    with KLING_KEY_LOCK:
        if len(KLING_JOB_KEY_MAP) > 4000:
            KLING_JOB_KEY_MAP.clear()
        KLING_JOB_KEY_MAP[str(job_id)] = api_key


def kling_fetch_job_json(job_id, timeout=8):
    """Lấy trạng thái job Kling từ đúng tài khoản đã tạo job (tự thử cả key cũ & mới)."""
    jid = str(job_id)
    with KLING_KEY_LOCK:
        preferred = KLING_JOB_KEY_MAP.get(jid)
    ordered = ([preferred] if preferred else []) + [k for k in KLING_ALL_KEYS if k != preferred]
    last_err = None
    for key in ordered:
        try:
            rq = urllib.request.Request(
                f"{API_BASE}/api/v1/ext/jobs/{jid}",
                headers={"Authorization": f"Bearer {key}", "User-Agent": "Mozilla/5.0"}
            )
            with urllib.request.urlopen(rq, timeout=timeout) as res:
                data = json.loads(res.read().decode("utf-8"))
                remember_kling_job_key(jid, key)
                return data, key
        except urllib.error.HTTPError as he:
            last_err = he
            if he.code in (401, 403, 404):
                continue
            raise
        except Exception as ex:
            last_err = ex
            continue
    if last_err:
        raise last_err
    raise RuntimeError("Không lấy được trạng thái job Kling")


def get_customer_price(model, duration_seconds, is_motion):
    if is_motion:
        return 600
    if model == "4.0":
        return 400
    if model == "3.0":
        return 500
    return 300 if int(duration_seconds) == 5 else 500

class KlingHandler(http.server.SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        pub = os.path.join(os.path.dirname(__file__), "public")
        serve_dir = pub if os.path.exists(pub) and os.path.exists(os.path.join(pub, "index.html")) else os.path.dirname(__file__)
        super().__init__(*args, directory=serve_dir, **kwargs)

    def do_OPTIONS(self):
        self.send_response(200)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization, X-Admin-Token")
        self.end_headers()

    def send_json(self, status_code, data):
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status_code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def get_authenticated_user(self):
        auth_header = self.headers.get("Authorization", "")
        if not auth_header.startswith("Bearer "):
            return None
        token = auth_header.split(" ")[1].strip()
        return db.get_user_by_session_token(token)

    def is_admin_authenticated(self):
        token = self.headers.get("X-Admin-Token", "").strip()
        return bool(token and (token == ADMIN_STATIC_TOKEN or token in ADMIN_TOKENS))

    def _handle_aimu_video(self, external_id, head_only=False, as_download=False):
        eid = str(external_id or "").strip()
        if not eid or not re.match(r"^[A-Za-z0-9._-]+$", eid):
            self.send_json(400, {"error": "Mã video không hợp lệ!"})
            return
        try:
            rec = db.get_grok_video_by_call_id(eid)
        except Exception:
            rec = None
        ukey = (rec or {}).get("used_key") or ""
        if not ukey or not is_aimu_key(ukey):
            self.send_json(404, {"error": "Không tìm thấy video!"})
            return
        target_url = f"{AIMU_API_BASE}/videos/{urllib.parse.quote(eid, safe='')}/content"
        auth_hdrs = {"Authorization": f"Bearer {ukey}", "User-Agent": GROK_TV_UA}
        res = None
        last_code = 502
        max_attempts = 2 if head_only else 3
        for attempt in range(max_attempts):
            try:
                hdrs = dict(auth_hdrs)
                rng = self.headers.get("Range")
                if rng and not head_only:
                    hdrs["Range"] = rng
                req = urllib.request.Request(target_url, headers=hdrs, method=("HEAD" if head_only else "GET"))
                try:
                    res = urllib.request.urlopen(req, timeout=(15 if head_only else 30))
                except urllib.error.HTTPError as he:
                    if head_only and he.code in (403, 404, 405):
                        req = urllib.request.Request(target_url, headers={**auth_hdrs, "Range": "bytes=0-0"}, method="GET")
                        res = urllib.request.urlopen(req, timeout=20)
                    else:
                        raise
                break
            except urllib.error.HTTPError as he:
                last_code = he.code
                if he.code in (429, 500, 502, 503, 504) and attempt < max_attempts - 1:
                    time.sleep(0.8 * (attempt + 1))
                    continue
                break
            except Exception:
                last_code = 503
                if attempt < max_attempts - 1:
                    time.sleep(0.8 * (attempt + 1))
                    continue
                break
        if res is None:
            if head_only:
                self.send_response(last_code if last_code in (404, 410) else 503)
                self.end_headers()
                return
            msg = "Video này đã hết hạn lưu trữ trên máy chủ gốc." if last_code in (404, 410) else "Máy chủ phát video đang bận tạm thời, vui lòng thử lại sau vài giây!"
            self.send_json(last_code if last_code in (404, 410) else 503, {"error": msg})
            return
        try:
            with res:
                status_code = 200 if head_only else (res.status if res.status in (200, 206) else 200)
                self.send_response(status_code)
                self.send_header("Content-Type", "video/mp4")
                disp = 'attachment; filename="xenoecom_video.mp4"' if as_download else "inline"
                self.send_header("Content-Disposition", disp)
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Cache-Control", "no-store" if as_download else "public, max-age=3600")
                cl = res.headers.get("Content-Length")
                cr = res.headers.get("Content-Range")
                if head_only and cr and "/" in cr:
                    total_len = cr.rsplit("/", 1)[-1].strip()
                    if total_len.isdigit():
                        cl = total_len
                if cl:
                    self.send_header("Content-Length", cl)
                if not head_only and status_code == 206 and cr:
                    self.send_header("Content-Range", cr)
                self.send_header("Access-Control-Allow-Origin", "*")
                self.end_headers()
                if not head_only:
                    while True:
                        chunk = res.read(65536)
                        if not chunk:
                            break
                        self.wfile.write(chunk)
        except Exception as e:
            print(f"[AIMU-PROXY] Stream error ({eid}): {str(e)[:120]}", flush=True)

    def _handle_download_video(self, head_only=False):
        from urllib.parse import urlparse, parse_qs
        query = parse_qs(urlparse(self.path).query)
        target_url = query.get("url", [None])[0]
        if not target_url:
            self.send_json(400, {"error": "Thiếu link video để tải!"})
            return
        if target_url.startswith("/api/aimu-video"):
            aq = parse_qs(urlparse(target_url).query)
            self._handle_aimu_video(aq.get("id", [""])[0], head_only=head_only, as_download=True)
            return
        if "aimu.site/v1/videos/" in target_url.lower():
            m_eid = re.search(r"/v1/videos/([^/?#]+)", target_url)
            if m_eid:
                self._handle_aimu_video(m_eid.group(1), head_only=head_only, as_download=True)
                return
        last_err = None
        last_code = 502
        res = None
        max_attempts = 2 if head_only else 3
        for attempt in range(max_attempts):
            try:
                hdrs = {"User-Agent": "Mozilla/5.0"}
                rng = self.headers.get("Range")
                if rng and not head_only:
                    hdrs["Range"] = rng
                req = urllib.request.Request(target_url, headers=hdrs, method=("HEAD" if head_only else "GET"))
                try:
                    res = urllib.request.urlopen(req, timeout=(15 if head_only else 25))
                except urllib.error.HTTPError as he:
                    if head_only and he.code in (403, 404, 405):
                        req = urllib.request.Request(target_url, headers={"User-Agent": "Mozilla/5.0", "Range": "bytes=0-0"}, method="GET")
                        res = urllib.request.urlopen(req, timeout=20)
                    else:
                        raise
                break
            except urllib.error.HTTPError as he:
                last_err = he
                last_code = he.code
                if he.code in (429, 500, 502, 503, 504) and attempt < max_attempts - 1:
                    time.sleep(0.8 * (attempt + 1))
                    continue
                break
            except Exception as e:
                last_err = e
                last_code = 503
                if attempt < max_attempts - 1:
                    time.sleep(0.8 * (attempt + 1))
                    continue
                break

        if res is None:
            print(f"[DOWNLOAD-PROXY] Failed after {max_attempts} attempts ({last_code}): {str(last_err)[:160]}", flush=True)
            if head_only:
                self.send_response(503 if last_code in (500, 502, 503, 504, 429) else 404)
                self.end_headers()
                return
            accept_hdr = (self.headers.get("Accept") or "").lower()
            friendly_msg = "Máy chủ tải video đang quá tải tạm thời. Vui lòng đợi vài giây rồi bấm \"Thử tải lại\" nhé!"
            if "text/html" in accept_hdr:
                page = (
                    "<!DOCTYPE html><html lang='vi'><head><meta charset='utf-8'>"
                    "<meta name='viewport' content='width=device-width,initial-scale=1'>"
                    "<title>Đang bận — Tải Video</title>"
                    "<style>body{margin:0;background:#0b1120;color:#f1f5f9;font-family:-apple-system,BlinkMacSystemFont,sans-serif;display:flex;align-items:center;justify-content:center;min-height:100vh;padding:20px;box-sizing:border-box}"
                    ".card{max-width:420px;width:100%;background:#111827;border:1px solid #1f2937;border-radius:16px;padding:24px;text-align:center}"
                    "h2{margin:0 0 10px;font-size:18px}p{margin:0 0 20px;font-size:14px;color:#94a3b8;line-height:1.5}"
                    "button,a{display:block;width:100%;box-sizing:border-box;padding:12px;border-radius:10px;font-size:14px;font-weight:600;text-decoration:none;border:0;cursor:pointer;margin-top:10px}"
                    ".btn-retry{background:#2563eb;color:#fff}.btn-back{background:#1e293b;color:#e2e8f0}</style></head>"
                    "<body><div class='card'><h2>⏳ Video đang bận tạm thời</h2>"
                    f"<p>{friendly_msg}</p>"
                    "<button class='btn-retry' onclick='location.reload()'>↻ Thử tải lại ngay</button>"
                    "<a class='btn-back' href='/'>← Quay lại trang tạo video</a></div></body></html>"
                ).encode("utf-8")
                self.send_response(503)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(page)))
                self.end_headers()
                self.wfile.write(page)
                return
            self.send_json(503, {"error": friendly_msg})
            return

        try:
            with res:
                status_code = 200 if head_only else (res.status if res.status in (200, 206) else 200)
                self.send_response(status_code)
                self.send_header("Content-Type", "video/mp4")
                self.send_header("Content-Disposition", 'attachment; filename="xenoecom_video.mp4"')
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Cache-Control", "no-store")
                cl = res.headers.get("Content-Length")
                cr = res.headers.get("Content-Range")
                if head_only and cr and "/" in cr:
                    total_len = cr.rsplit("/", 1)[-1].strip()
                    if total_len.isdigit():
                        cl = total_len
                if cl:
                    self.send_header("Content-Length", cl)
                if not head_only and status_code == 206 and cr:
                    self.send_header("Content-Range", cr)
                self.send_header("Access-Control-Allow-Origin", "*")
                self.end_headers()
                if not head_only:
                    while True:
                        chunk = res.read(65536)
                        if not chunk:
                            break
                        self.wfile.write(chunk)
        except Exception as e:
            print(f"[DOWNLOAD-PROXY] Stream error: {str(e)[:160]}", flush=True)

    def do_HEAD(self):
        from urllib.parse import urlparse, parse_qs
        path = self.path.split("?")[0]
        if path == "/api/download-video":
            self._handle_download_video(head_only=True)
            return
        if path == "/api/aimu-video":
            q = parse_qs(urlparse(self.path).query)
            self._handle_aimu_video(q.get("id", [""])[0], head_only=True, as_download=False)
            return
        super().do_HEAD()

    def do_GET(self):
        from urllib.parse import urlparse, parse_qs
        path = self.path.split("?")[0]
        if path == "/api/aimu-video":
            q = parse_qs(urlparse(self.path).query)
            self._handle_aimu_video(q.get("id", [""])[0], head_only=False, as_download=False)
            return

        # ROUTE: Trang chủ (luôn gắn Cache-Control: no-store để iPhone/Zalo nhận bản mới ngay)
        if path in ["/", "/index.html"]:
            idx_file = os.path.join(os.path.dirname(__file__), "public", "index.html")
            if not os.path.exists(idx_file):
                idx_file = os.path.join(os.path.dirname(__file__), "index.html")
            if os.path.exists(idx_file):
                with open(idx_file, "rb") as f:
                    content = f.read()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(content)))
                self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
                self.send_header("Pragma", "no-cache")
                self.end_headers()
                self.wfile.write(content)
                return

        # ROUTE: Trang Admin Panel (/admin)
        if path in ["/admin", "/admin/"]:
            admin_file = os.path.join(os.path.dirname(__file__), "public", "admin.html")
            if not os.path.exists(admin_file):
                admin_file = os.path.join(os.path.dirname(__file__), "admin.html")
            if os.path.exists(admin_file):
                with open(admin_file, "rb") as f:
                    content = f.read()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(content)))
                self.end_headers()
                self.wfile.write(content)
                return

        # API ADMIN: Thống kê tổng quan (/api/admin/stats)
        if path == "/api/admin/stats":
            if not self.is_admin_authenticated():
                self.send_json(401, {"success": False, "error": "Yêu cầu quyền Quản trị viên!"})
                return
            try:
                total_users, total_user_balance, total_videos = db.get_admin_stats()

                # Lấy tổng số dư ví Klinggiare gốc (cộng dồn tất cả các key đang cấu hình)
                kling_balance = 0
                try:
                    for _kk in KLING_ALL_KEYS:
                        kling_balance += get_kling_wallet_balance(_kk, force=True)
                except Exception as e:
                    print("Error fetching Kling wallet:", e)

                self.send_json(200, {
                    "success": True,
                    "totalUsers": total_users,
                    "totalUserBalance": total_user_balance,
                    "totalVideos": total_videos,
                    "klingWalletBalance": kling_balance
                })
            except Exception as e:
                self.send_json(500, {"success": False, "error": str(e)})
            return

        # API ADMIN: Danh sách tất cả khách hàng (/api/admin/users)
        if path == "/api/admin/users":
            if not self.is_admin_authenticated():
                self.send_json(401, {"success": False, "error": "Yêu cầu quyền Quản trị viên!"})
                return
            try:
                user_list = db.get_admin_users()
                self.send_json(200, {"success": True, "users": user_list})
            except Exception as e:
                self.send_json(500, {"success": False, "error": str(e)})
            return

        # API ADMIN: Danh sách tất cả video (/api/admin/videos)
        if path == "/api/admin/videos":
            if not self.is_admin_authenticated():
                self.send_json(401, {"success": False, "error": "Yêu cầu quyền Quản trị viên!"})
                return
            try:
                vid_list = db.get_admin_videos(40)
                self.send_json(200, {"success": True, "videos": vid_list})
            except Exception as e:
                self.send_json(500, {"success": False, "error": str(e)})
            return

        # API ADMIN: Báo cáo doanh thu / chi phí API / lời lỗ theo ngày (chốt sau 00:00 giờ VN)
        if path == "/api/admin/daily-report":
            if not self.is_admin_authenticated():
                self.send_json(401, {"success": False, "error": "Yêu cầu quyền Quản trị viên!"})
                return
            try:
                report = db.get_admin_daily_report()
                self.send_json(200, {"success": True, **report})
            except Exception as e:
                self.send_json(500, {"success": False, "error": str(e)})
            return
        
        # API: Lấy thông tin tài khoản hiện tại
        if path == "/api/auth/me":
            user = self.get_authenticated_user()
            if not user:
                self.send_json(401, {"success": False, "error": "Chưa đăng nhập"})
            else:
                self.send_json(200, {"success": True, "user": user})
            return

        # API PUBLIC: Lấy cấu hình giao diện Web (Tab mặc định, Bật/Tắt Kling & Muse 2, và thời lượng Muse tối đa hiện khả dụng)
        if path == "/api/site-config":
            cfg = db.get_site_config()
            has_paid = True
            try:
                if db.is_supabase_enabled():
                    paid_rows = db.s_req("grok_api_keys?status=eq.active&select=id&limit=1")
                    if isinstance(paid_rows, list):
                        has_paid = len(paid_rows) > 0
            except Exception:
                has_paid = True
            cfg["museMaxDuration"] = 30 if has_paid else 10
            self.send_json(200, {"success": True, **cfg})
            return

        # API ADMIN: Lấy danh sách Mã Gift Code (/api/admin/gift-codes)
        if path == "/api/admin/gift-codes":
            if not self.is_admin_authenticated():
                self.send_json(401, {"success": False, "error": "Yêu cầu quyền Quản trị viên!"})
                return
            self.send_json(200, {"success": True, "gifts": db.list_gift_codes()})
            return

        # API ADMIN: Lấy danh sách & thống kê Kho Key Grok (/api/admin/grok-keys)
        if path == "/api/admin/grok-keys":
            if not self.is_admin_authenticated():
                self.send_json(401, {"success": False, "error": "Yêu cầu quyền Quản trị viên!"})
                return
            summary = db.get_grok_keys_summary()
            self.send_json(200, {"success": True, **summary})
            return

        # API MUSE: Kiểm tra trạng thái job Muse Video (/api/muse/job/<job_id>)
        if path.startswith("/api/muse/job/"):
            job_id = path.replace("/api/muse/job/", "").strip()
            rec = db.get_grok_video_by_call_id(job_id)
            if not rec:
                self.send_json(404, {"success": False, "error": "Không tìm thấy lệnh Muse Video"})
                return
            if rec.get("status") == "success" and rec.get("video_url"):
                self.send_json(200, {"success": True, "status": "success", "videoUrl": rec["video_url"]})
                return
            if rec.get("status") == "failed":
                self.send_json(200, {"success": True, "status": "failed", "error": "Tạo video thất bại (Đã hoàn tiền)"})
                return

            used_key = rec.get("used_key") or ""
            try:
                cli = get_muse_client(used_key)
                st_res = cli.get_video_job(job_id)
                st = str(st_res.get("status") or "processing").lower()
                vurl = str(st_res.get("resultUrl") or "").strip()
                if st == "complete" and vurl:
                    if is_video_url_dead(vurl):
                        print(f"[MUSE-JOB] Dead 404 media for {job_id}: {vurl[:80]} -> retry/failover", flush=True)
                        new_jid = try_failover_aimu_job_to_sangtao(job_id, used_key, "media_404_not_found")
                        if new_jid:
                            self.send_json(200, {"success": True, "status": "processing", "newJobId": new_jid})
                            return
                        finalize_muse_failure(job_id, rec.get("user_id"), rec.get("cost"))
                        self.send_json(200, {"success": True, "status": "failed", "error": "Tạo video không thành công (Đã hoàn tiền)"})
                        return
                    db.update_grok_video_url(job_id, vurl)
                    self.send_json(200, {"success": True, "status": "success", "videoUrl": vurl})
                    return
                if st in ("error", "failed", "canceled", "cancelled"):
                    raw_err = f"{st_res.get('error') or ''} {st_res.get('failureKind') or ''}".strip()
                    if rec.get("status") == "processing":
                        new_jid = try_failover_aimu_job_to_sangtao(job_id, used_key, raw_err)
                        if new_jid:
                            self.send_json(200, {"success": True, "status": "processing", "newJobId": new_jid})
                            return
                        finalize_muse_failure(job_id, rec.get("user_id"), rec.get("cost"))
                    err_msg = sanitize_customer_error(
                        raw_err,
                        fallback="Tạo video không thành công (Đã hoàn tiền)",
                    )
                    self.send_json(200, {"success": True, "status": "failed", "error": err_msg})
                    return
                self.send_json(200, {"success": True, "status": st or "processing"})
            except Exception:
                self.send_json(200, {"success": True, "status": "processing"})
            return

        # API: Lấy lịch sử video của khách (Tự động đồng bộ trạng thái các video đang render từ Klinggiare & Muse 2)
        if path == "/api/user/videos":
            user = self.get_authenticated_user()
            if not user:
                self.send_json(401, {"success": False, "error": "Chưa đăng nhập"})
                return
            videos = db.get_user_videos(user["id"], limit=30)
            # Kiểm tra và cập nhật tối đa 15 video đang ở trạng thái processing gần nhất
            checked = 0
            for v in videos:
                if v.get("status") == "processing" and checked < 15:
                    if v.get("provider") == "muse" and v.get("externalId"):
                        checked += 1
                        jid = v["externalId"]
                        ukey = v.get("usedKey") or ""
                        try:
                            cli = get_muse_client(ukey)
                            st_res = cli.get_video_job(jid)
                            st = str(st_res.get("status") or "").lower()
                            vurl = str(st_res.get("resultUrl") or "").strip()
                            if st == "complete" and vurl:
                                if is_video_url_dead(vurl):
                                    print(f"[MUSE-LIST] Dead 404 media for {jid}: {vurl[:80]} -> retry/failover", flush=True)
                                    new_jid = try_failover_aimu_job_to_sangtao(jid, ukey, "media_404_not_found")
                                    if new_jid:
                                        v["externalId"] = new_jid
                                        v["status"] = "processing"
                                    else:
                                        finalize_muse_failure(jid, user["id"], v.get("cost"))
                                        v["status"] = "failed"
                                else:
                                    db.update_grok_video_url(jid, vurl)
                                    v["videoUrl"] = vurl
                                    v["status"] = "success"
                            elif st in ("error", "failed", "canceled", "cancelled"):
                                raw_err = f"{st_res.get('error') or ''} {st_res.get('failureKind') or ''}".strip()
                                new_jid = try_failover_aimu_job_to_sangtao(jid, ukey, raw_err)
                                if new_jid:
                                    v["externalId"] = new_jid
                                    v["status"] = "processing"
                                else:
                                    finalize_muse_failure(jid, user["id"], v.get("cost"))
                                    v["status"] = "failed"
                        except Exception:
                            pass
                    elif v.get("jobId"):
                        checked += 1
                        jid = v["jobId"]
                        try:
                            jdata, jkey = kling_fetch_job_json(jid, timeout=6)
                            jst = jdata.get("status")
                            if jst == "success":
                                vurl = None
                                try:
                                    vreq = urllib.request.Request(
                                        f"{API_BASE}/api/v1/ext/jobs/{jid}/video-url",
                                        headers={"Authorization": f"Bearer {jkey}", "User-Agent": "Mozilla/5.0"}
                                    )
                                    with urllib.request.urlopen(vreq, timeout=6) as vres:
                                        vurl = json.loads(vres.read().decode("utf-8")).get("url")
                                except Exception:
                                    vurl = jdata.get("providerVideoUrl") or jdata.get("providerCdnUrl")
                                if vurl:
                                    db.update_video_url(jid, vurl)
                                    v["videoUrl"] = vurl
                                    v["status"] = "success"
                            elif jst in ("failed", "canceled"):
                                db.update_video_failed(jid)
                                v["status"] = "failed"
                                if v.get("cost"):
                                    db.adjust_user_balance(user["id"], int(v["cost"]))
                        except Exception:
                            pass
                # Ẩn API key nội bộ trước khi trả về trình duyệt khách hàng
                v.pop("usedKey", None)
            self.send_json(200, {"success": True, "videos": videos})
            return

        # API: Kiểm tra trạng thái bảo trì hệ thống (chỉ riêng Kling — Muse 2 vẫn chạy độc lập!)
        if path == "/api/system/status":
            kling_maint_msg = "Kling (Ảnh Sang Video & Motion Control) đang bảo trì — Muse 2 (Vip) vẫn hoạt động bình thường!"
            try:
                req = urllib.request.Request(
                    f"{API_BASE}/api/v1/system/status",
                    headers={"User-Agent": "Mozilla/5.0"}
                )
                with urllib.request.urlopen(req, timeout=8) as res:
                    data = json.loads(res.read().decode("utf-8"))
                    if isinstance(data, dict) and data.get("maintenance"):
                        data["maintenanceMessage"] = kling_maint_msg
                    self.send_json(200, {"success": True, "status": data})
            except urllib.error.HTTPError as e:
                if e.code == 503:
                    self.send_json(200, {
                        "success": True,
                        "status": {
                            "maintenance": True,
                            "maintenanceMessage": kling_maint_msg
                        }
                    })
                    return
                self.send_json(e.code, {"success": False, "error": str(e)})
            except Exception:
                self.send_json(200, {
                    "success": True,
                    "status": {
                        "maintenance": True,
                        "maintenanceMessage": kling_maint_msg
                    }
                })
            return

        # API: Kiểm tra trạng thái Job (/api/job/501)
        if path.startswith("/api/job/"):
            job_id = path.replace("/api/job/", "").strip()
            try:
                job_data, jkey = kling_fetch_job_json(job_id, timeout=10)
                video_url = None
                if job_data.get("status") == "success":
                    try:
                        v_req = urllib.request.Request(
                            f"{API_BASE}/api/v1/ext/jobs/{job_id}/video-url",
                            headers={
                                "Authorization": f"Bearer {jkey}",
                                "User-Agent": "Mozilla/5.0"
                            }
                        )
                        with urllib.request.urlopen(v_req, timeout=10) as v_res:
                            v_data = json.loads(v_res.read().decode("utf-8"))
                            video_url = v_data.get("url")
                    except Exception:
                        video_url = job_data.get("providerVideoUrl") or job_data.get("providerCdnUrl")

                    # Cập nhật link video vào database nếu có
                    if video_url:
                        db.update_video_url(job_id, video_url)

                self.send_json(200, {
                    "success": True,
                    "job": job_data,
                    "videoUrl": video_url
                })
            except urllib.error.HTTPError as e:
                raw_err = e.read().decode("utf-8", errors="replace")
                print(f"[KLING] HTTP {e.code}: {raw_err[:300]}")
                self.send_json(e.code, {"success": False, "error": sanitize_customer_error(raw_err)})
            except Exception as e:
                print(f"[KLING] Error: {e}")
                self.send_json(500, {"success": False, "error": sanitize_customer_error(e)})
            return

        # API: Tải video MP4 trực tiếp về máy (Hỗ trợ cả HEAD/Range cho iPhone Chrome & Safari)
        if path == "/api/download-video":
            self._handle_download_video(head_only=False)
            return

        super().do_GET()

    def do_POST(self):
        global GROK_RR_INDEX, MUSE_10S_RR_INDEX, AIMU_DOWN_UNTIL
        path = self.path.split("?")[0]
        content_length = int(self.headers.get("Content-Length", 0))

        # API ADMIN: Đăng nhập Admin (/api/admin/login)
        if path == "/api/admin/login":
            body = self.rfile.read(content_length)
            try:
                data = json.loads(body.decode("utf-8"))
                pwd = data.get("password", "")
                if pwd == ADMIN_PASSWORD:
                    token = ADMIN_STATIC_TOKEN
                    ADMIN_TOKENS.add(token)
                    self.send_json(200, {"success": True, "adminToken": token})
                else:
                    self.send_json(400, {"success": False, "error": "Mật khẩu Quản trị Admin không chính xác!"})
            except Exception as e:
                self.send_json(500, {"success": False, "error": str(e)})
            return

        # API ADMIN: Thêm hàng loạt API Key Grok vào kho (/api/admin/grok-keys/add)
        if path == "/api/admin/grok-keys/add":
            if not self.is_admin_authenticated():
                self.send_json(401, {"success": False, "error": "Yêu cầu quyền Quản trị viên!"})
                return
            body = self.rfile.read(content_length)
            try:
                data = json.loads(body.decode("utf-8"))
                keys_text = data.get("keysText", "") or ""
                tier = "free_10s" if data.get("tier") == "free_10s" else "paid"
                raw_keys = [x.strip() for x in re.split(r"[\r\n,;\s]+", keys_text) if x.strip()]
                added = db.add_grok_keys(raw_keys, tier=tier)
                summary = db.get_grok_keys_summary()
                self.send_json(200, {"success": True, "added": added, "tier": tier, **summary})
            except Exception as e:
                self.send_json(500, {"success": False, "error": str(e)})
            return

        # API ADMIN: Xóa API Key Grok hoặc dọn các key đã dùng (/api/admin/grok-keys/delete)
        if path == "/api/admin/grok-keys/delete":
            if not self.is_admin_authenticated():
                self.send_json(401, {"success": False, "error": "Yêu cầu quyền Quản trị viên!"})
                return
            body = self.rfile.read(content_length)
            try:
                data = json.loads(body.decode("utf-8"))
                if data.get("action") == "clear_used":
                    db.clear_used_grok_keys()
                elif data.get("id"):
                    db.delete_grok_key(int(data["id"]))
                auto_hide_grok_if_empty()
                summary = db.get_grok_keys_summary()
                self.send_json(200, {"success": True, **summary})
            except Exception as e:
                self.send_json(500, {"success": False, "error": str(e)})
            return

        # API ADMIN: Tạo Mã Gift Code mới (/api/admin/gift-codes/create)
        if path == "/api/admin/gift-codes/create":
            if not self.is_admin_authenticated():
                self.send_json(401, {"success": False, "error": "Yêu cầu quyền Quản trị viên!"})
                return
            body = self.rfile.read(content_length)
            try:
                data = json.loads(body.decode("utf-8"))
                amount = int(data.get("amount") or 0)
                max_uses = max(1, int(data.get("maxUses") or 1))
                quantity = max(1, min(50, int(data.get("quantity") or 1)))
                custom_code = re.sub(r"[^A-Za-z0-9_-]", "", str(data.get("code") or "").strip()).upper()
                if amount < 100:
                    self.send_json(400, {"success": False, "error": "Số tiền Gift Code phải từ 100 đ trở lên!"})
                    return

                codes_to_create = []
                if custom_code and quantity == 1:
                    codes_to_create.append(custom_code)
                else:
                    prefix = custom_code if custom_code else "XENO"
                    chars = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
                    for _ in range(quantity):
                        suffix = "".join(random.choice(chars) for _ in range(6))
                        codes_to_create.append(f"{prefix}-{suffix}")

                created = db.create_gift_codes(codes_to_create, amount, max_uses)
                if not created:
                    self.send_json(400, {"success": False, "error": "Mã Gift Code đã tồn tại hoặc không hợp lệ!"})
                    return
                self.send_json(200, {"success": True, "created": created, "gifts": db.list_gift_codes()})
            except Exception as e:
                self.send_json(500, {"success": False, "error": str(e)})
            return

        # API ADMIN: Xoá Mã Gift Code (1 mã hoặc nhiều mã cùng lúc) (/api/admin/gift-codes/delete)
        if path == "/api/admin/gift-codes/delete":
            if not self.is_admin_authenticated():
                self.send_json(401, {"success": False, "error": "Yêu cầu quyền Quản trị viên!"})
                return
            body = self.rfile.read(content_length)
            try:
                data = json.loads(body.decode("utf-8"))
                ids = data.get("ids")
                if isinstance(ids, list) and ids:
                    for gid in ids:
                        try:
                            db.delete_gift_code(int(gid))
                        except Exception:
                            pass
                elif data.get("id"):
                    db.delete_gift_code(int(data["id"]))
                self.send_json(200, {"success": True, "gifts": db.list_gift_codes()})
            except Exception as e:
                self.send_json(500, {"success": False, "error": str(e)})
            return

        # API KHÁCH HÀNG: Nhập Mã Gift Code nhận tiền ngay (/api/gift/redeem)
        if path == "/api/gift/redeem":
            user = self.get_authenticated_user()
            if not user:
                self.send_json(401, {"success": False, "error": "Vui lòng đăng nhập tài khoản trước khi nhập mã Gift Code!"})
                return
            body = self.rfile.read(content_length)
            try:
                data = json.loads(body.decode("utf-8"))
                code = str(data.get("code") or "").strip()
                with GIFT_LOCK:
                    ok, msg, amount, new_bal = db.redeem_gift_code(user["id"], user["username"], code)
                if ok:
                    self.send_json(200, {"success": True, "message": msg, "amount": amount, "newBalance": new_bal})
                else:
                    self.send_json(400, {"success": False, "error": msg})
            except Exception as e:
                self.send_json(500, {"success": False, "error": str(e)})
            return

        # API ADMIN: Lưu cấu hình giao diện Web & Thông báo (/api/admin/site-config)
        if path == "/api/admin/site-config":
            if not self.is_admin_authenticated():
                self.send_json(401, {"success": False, "error": "Yêu cầu quyền Quản trị viên!"})
                return
            body = self.rfile.read(content_length)
            try:
                data = json.loads(body.decode("utf-8"))
                cfg = db.save_site_config(
                    default_tab=data.get("defaultTab") if "defaultTab" in data else None,
                    show_muse=data.get("showMuse") if "showMuse" in data else None,
                    show_kling=data.get("showKling") if "showKling" in data else None,
                    announcement_text=data.get("announcementText") if "announcementText" in data else None,
                    announcement_btn_text=data.get("announcementBtnText") if "announcementBtnText" in data else None,
                    announcement_btn_tab=data.get("announcementBtnTab") if "announcementBtnTab" in data else None,
                )
                self.send_json(200, {"success": True, **cfg})
            except Exception as e:
                self.send_json(500, {"success": False, "error": str(e)})
            return

        # API ADMIN: Kiểm tra số dư API Key Muse (SangTao.ai) & TỰ ĐỘNG XOÁ key hết/lỗi (< 4 credits)
        if path in ("/api/admin/grok-keys/check-prune", "/api/admin/muse-keys/check-prune"):
            if not self.is_admin_authenticated():
                self.send_json(401, {"success": False, "error": "Yêu cầu quyền Quản trị viên!"})
                return
            try:
                tier = "all"
                if content_length > 0:
                    try:
                        req_body = json.loads(self.rfile.read(content_length).decode("utf-8"))
                        if req_body.get("tier") in ("paid", "free_10s", "all"):
                            tier = req_body["tier"]
                    except Exception:
                        pass

                if tier == "paid":
                    all_keys = db.get_active_grok_keys()
                elif tier == "free_10s":
                    all_keys = db.get_active_muse_10s_keys()
                else:
                    all_keys = db.get_active_grok_keys() + db.get_active_muse_10s_keys()

                removed = 0
                total_credits = 0.0

                def _vn_now_hm():
                    from datetime import datetime, timezone, timedelta
                    return datetime.now(timezone(timedelta(hours=7))).strftime("%d/%m %H:%M")

                def check_one(k_row):
                    kid = k_row["id"]
                    kval = (k_row.get("api_key") or "").strip()
                    k_status = k_row.get("status") or "active"
                    pool_tag = "10s" if k_status == "active_10s" else "Trả phí"
                    prov = get_muse_provider_name(kval)
                    try:
                        cli = get_muse_client(kval)
                        bal, locked = cli.get_balance_detail()
                        unit = getattr(cli, "balance_unit", "credits")
                        total_bal = bal + locked
                        min_req = 1000.0 if unit == "tokens" else (1.0 if unit in ("đ", "quota") else MUSE_MIN_KEY_CREDITS)
                        # Chỉ tạm ngưng (không xoá mất!) khi tổng (available + locked) thực sự cạn.
                        if total_bal < min_req:
                            bal_fmt = format_muse_balance(total_bal, unit)
                            db.mark_grok_key_status(kid, "invalid", f"[{prov} · {pool_tag} · {_vn_now_hm()}] Hết số dư ({bal_fmt})")
                            return ("removed", 0.0, unit)
                        bal_fmt = format_muse_balance(bal, unit)
                        lock_note = f" (khoá {format_muse_balance(locked, unit)})" if locked > 0 else ""
                        db.mark_grok_key_status(kid, k_status, f"[{prov}] Còn {bal_fmt}{lock_note}")
                        return ("ok", bal if unit == "credits" else 0.0, unit)
                    except Exception as chk_err:
                        # Chỉ tạm ngưng sang Lỗi/Hết (KHÔNG xoá mất) khi chắc chắn key sai/bị thu hồi (HTTP 401).
                        if is_sangtao_key_dead_error(chk_err):
                            db.mark_grok_key_status(kid, "invalid", f"[{prov} · {pool_tag} · {_vn_now_hm()}] HTTP 401: {str(chk_err)[:90]}")
                            return ("removed", 0.0, "credits")
                        return ("skip", 0.0, "credits")

                if all_keys:
                    with ThreadPoolExecutor(max_workers=10) as ex:
                        for st, cr, _u in ex.map(check_one, all_keys):
                            if st == "removed":
                                removed += 1
                            else:
                                total_credits += cr

                auto_hide_grok_if_empty()
                summary = db.get_grok_keys_summary()
                self.send_json(200, {
                    "success": True,
                    "tier": tier,
                    "checked": len(all_keys),
                    "removed": removed,
                    "totalCredits": round(total_credits, 1),
                    **summary,
                })
            except Exception as e:
                self.send_json(500, {"success": False, "error": str(e)})
            return

        # API MUSE: Tải ảnh lên SangTao.ai Presign (/api/muse/upload-image)
        if path == "/api/muse/upload-image":
            content_type = self.headers.get("Content-Type", "")
            body = self.rfile.read(content_length)
            try:
                m = re.search(r"boundary=([^;\s]+)", content_type)
                if not m:
                    raise ValueError("Missing multipart boundary")
                boundary = m.group(1).strip('"').encode("utf-8")
                parts = body.split(b"--" + boundary)
                uploaded_url = None
                for part in parts:
                    if b"Content-Disposition" not in part:
                        continue
                    part = part.lstrip(b"\r\n")
                    if b"\r\n\r\n" not in part:
                        continue
                    header_bytes, file_bytes = part.split(b"\r\n\r\n", 1)
                    if file_bytes.endswith(b"\r\n"):
                        file_bytes = file_bytes[:-2]
                    header_str = header_bytes.decode("utf-8", errors="ignore")
                    fn_match = re.search(r'filename="([^"]+)"', header_str)
                    filename = fn_match.group(1) if fn_match else "image.jpg"
                    ct_match = re.search(r"Content-Type:\s*([^\r\n]+)", header_str, re.IGNORECASE)
                    part_ct = ct_match.group(1).strip() if ct_match else "image/jpeg"

                    raw_cands = db.get_active_muse_10s_keys() + db.get_active_grok_keys()
                    # Ưu tiên presign qua SangTao.ai trước (đã xác nhận hoạt động), rồi mới tới LinhStudio/Aimu.site, cuối cùng host dự phòng
                    candidates = sorted(raw_cands, key=lambda r: 1 if (is_aimu_key(r.get("api_key")) or is_ngoctu_key(r.get("api_key"))) else 0)
                    for k in candidates:
                        try:
                            cli = get_muse_client(k["api_key"])
                            uploaded_url = cli.upload_reference_image(filename, part_ct, file_bytes)
                            if uploaded_url:
                                break
                        except Exception:
                            # Không tự xoá key khi tải ảnh lỗi -> chỉ thử sang key kế tiếp hoặc host dự phòng
                            continue

                    if not uploaded_url:
                        ok, res_url = upload_image_to_public_host(filename, part_ct, file_bytes)
                        if ok:
                            uploaded_url = res_url
                        else:
                            raise ValueError(res_url)
                    break

                if not uploaded_url:
                    raise ValueError("Không nhận được dữ liệu ảnh")
                self.send_json(200, {"success": True, "url": uploaded_url})
            except Exception as e:
                self.send_json(500, {"success": False, "error": str(e)})
            return

        # API MUSE: Tạo video Muse qua SangTao.ai API v2 (10s=400đ, 20s=800đ, 30s=1200đ, tự xoay & tự xoá key hết credit)
        if path == "/api/muse/create-video":
            user = self.get_authenticated_user()
            if not user:
                self.send_json(401, {"success": False, "error": "AUTH_REQUIRED", "message": "Vui lòng đăng nhập hoặc tạo tài khoản trước khi tạo video!"})
                return
            body = self.rfile.read(content_length)
            try:
                req_data = json.loads(body.decode("utf-8"))
                prompt = (req_data.get("prompt") or "").strip()
                raw_urls = req_data.get("imageUrls")
                if isinstance(raw_urls, list):
                    image_urls = [str(u).strip() for u in raw_urls if isinstance(u, str) and u.strip()][:20]
                else:
                    single_url = (req_data.get("imageUrl") or "").strip()
                    image_urls = [single_url] if single_url else []
                aspect_ratio = str(req_data.get("aspectRatio") or "9:16").strip()
                if aspect_ratio not in ("9:16", "3:4", "1:1", "4:3", "16:9", "21:9"):
                    aspect_ratio = "9:16"
                try:
                    req_dur = int(req_data.get("duration") or 10)
                except Exception:
                    req_dur = 10
                muse_duration = max(MUSE_MIN_DURATION, min(MUSE_MAX_DURATION, req_dur))

                if not image_urls and not prompt:
                    self.send_json(400, {"success": False, "error": "Vui lòng chọn ảnh hoặc nhập mô tả (Prompt) cho Muse 2 (Vip)!"})
                    return
                if not prompt:
                    prompt = "Chuyển động tự nhiên, mượt mà, điện ảnh sắc nét"

                # Tự động gắn thêm "1080p full HD" vào prompt gửi sang Muse nếu khách chưa nhập (giúp hình nét hơn, không tốn thêm credit)
                muse_prompt = prompt if re.search(r"\b(1080p|full\s*hd)\b", prompt, re.IGNORECASE) else f"{prompt}, 1080p full HD"

                cost = muse_duration * MUSE_PRICE_PER_SEC
                min_credits = round(muse_duration * MUSE_CREDIT_PER_SEC, 1)
                if user["balance"] < cost:
                    self.send_json(402, {
                        "success": False,
                        "error": "INSUFFICIENT_BALANCE",
                        "message": f"Số dư của bạn không đủ ({user['balance']} đ). Lượt Muse Video {muse_duration}s cần {cost:,} đ. Vui lòng nạp thêm tiền!".replace(",", ".")
                    })
                    return

                paid_keys = db.get_active_grok_keys()
                free_10s_keys = db.get_active_muse_10s_keys()

                # Định tuyến 2 kho API + Ưu tiên Aimu.site trước, tự động dự phòng sang SangTao.ai khi Aimu lỗi:
                # - Khách chọn 6s–10s: ưu tiên kho API Miễn Phí (chỉ 10s) trước, hết/lỗi mới tự chuyển sang kho Trả Phí
                # - Khách chọn 11s–30s: CHỈ dùng kho API Trả Phí (không bao giờ đụng vào kho Miễn Phí 10s)
                # - Trong mỗi kho: luôn ưu tiên Aimu.site trước; nếu Aimu đang lỗi (502/5xx/timeout) -> nhảy thẳng sang SangTao.ai!
                now_ts = time.time()
                aimu_is_down = now_ts < AIMU_DOWN_UNTIL

                def _order_pool(pool_keys, rr_idx):
                    if not pool_keys:
                        return []
                    nt_list = [x for x in pool_keys if is_ngoctu_key(x.get("api_key"))]
                    aimu_list = [x for x in pool_keys if is_aimu_key(x.get("api_key"))]
                    st_list = [x for x in pool_keys if (not is_aimu_key(x.get("api_key"))) and (not is_ngoctu_key(x.get("api_key")))]
                    if nt_list:
                        ni = rr_idx % len(nt_list)
                        nt_list = nt_list[ni:] + nt_list[:ni]
                    if aimu_list:
                        ai = rr_idx % len(aimu_list)
                        aimu_list = aimu_list[ai:] + aimu_list[:ai]
                    if st_list:
                        si = rr_idx % len(st_list)
                        st_list = st_list[si:] + st_list[:si]
                    # Ưu tiên LinhStudio -> Aimu.site -> SangTao.ai
                    return nt_list + aimu_list + st_list

                with GROK_RR_LOCK:
                    idx10 = MUSE_10S_RR_INDEX
                    if free_10s_keys:
                        MUSE_10S_RR_INDEX += 1
                    idx_paid = GROK_RR_INDEX
                    if paid_keys:
                        GROK_RR_INDEX += 1
                rot_free_10s = _order_pool(free_10s_keys, idx10)
                rot_paid = _order_pool(paid_keys, idx_paid)

                if muse_duration <= 10:
                    candidates = rot_free_10s + rot_paid
                    if not candidates:
                        auto_hide_grok_if_empty()
                        self.send_json(503, {
                            "success": False,
                            "error": "Máy chủ Muse 2 (Vip) đang tạm bảo trì. Quý khách vui lòng thử lại sau ít phút!"
                        })
                        return
                else:
                    candidates = rot_paid
                    if not candidates:
                        if not free_10s_keys:
                            auto_hide_grok_if_empty()
                            self.send_json(503, {
                                "success": False,
                                "error": "Máy chủ Muse 2 (Vip) đang tạm bảo trì. Quý khách vui lòng thử lại sau ít phút!"
                            })
                        else:
                            self.send_json(503, {
                                "success": False,
                                "error": "Gói trên 10 giây đang tạm bảo trì. Quý khách vui lòng chọn từ 6s–10s hoặc thử lại sau ít phút!"
                            })
                        return

                new_balance = db.adjust_user_balance(user["id"], -cost)

                last_err = "Hệ thống AI đang bận hoặc bảo trì tạm thời. Số dư của bạn đã được hoàn lại, vui lòng thử lại sau ít phút!"
                aimu_failed_this_req = False
                nt_fails_this_req = 0
                for k in candidates:
                    k_status = k.get("status") or "active"
                    pool_tag = "10s" if k_status == "active_10s" else "Trả phí"
                    prov = get_muse_provider_name(k["api_key"])
                    is_aimu = is_aimu_key(k["api_key"])
                    is_nt = is_ngoctu_key(k["api_key"])
                    if aimu_failed_this_req and is_aimu:
                        # Đã biết Aimu đang sập/lỗi trong chính lượt này -> bỏ qua các key Aimu còn lại!
                        continue
                    if nt_fails_this_req >= 2 and is_nt:
                        # Đã thử 2 key LinhStudio đều bận/đầy luồng/timeout -> bỏ qua các key còn lại, nhảy thẳng sang Aimu.site!
                        continue
                    unit = "credits"
                    try:
                        cli = get_muse_client(k["api_key"])
                        bal, locked = cli.get_balance_detail()
                        unit = getattr(cli, "balance_unit", "credits")
                        min_need = 1000.0 if unit == "tokens" else ((muse_duration * 20) if unit == "đ" else (1.0 if unit == "quota" else min_credits))
                        min_key_keep = 1000.0 if unit == "tokens" else (120.0 if unit == "đ" else (1.0 if unit == "quota" else MUSE_MIN_KEY_CREDITS))
                        if bal < min_need:
                            bal_fmt = format_muse_balance(bal, unit)
                            if (bal + locked) < min_key_keep:
                                from datetime import datetime, timezone, timedelta
                                ts = datetime.now(timezone(timedelta(hours=7))).strftime("%d/%m %H:%M")
                                db.mark_grok_key_status(k["id"], "invalid", f"[{prov} · {pool_tag} · {ts}] Hết số dư ({bal_fmt})")
                            else:
                                lock_note = f" (đang giữ {format_muse_balance(locked, unit)})" if locked > 0 else ""
                                db.mark_grok_key_status(k["id"], k_status, f"[{prov}] Còn {bal_fmt}{lock_note}")
                            print(f"[MUSE] Skip key #{k['id']} ({prov}): bal={bal_fmt} < min_need={min_need}")
                            last_err = "Máy chủ Muse 2 (Vip) đang tạm hết suất xử lý. Số dư của bạn đã được hoàn lại, vui lòng thử lại sau ít phút!"
                            continue

                        gen_res = cli.generate_muse_video(
                            prompt=muse_prompt,
                            duration=muse_duration,
                            aspect_ratio=aspect_ratio,
                            reference_images=image_urls if image_urls else None,
                        )
                        job_id = str(gen_res.get("jobId") or gen_res.get("job_id") or "").strip()
                        if not job_id:
                            raise RuntimeError(f"Không nhận được mã tác vụ từ {prov}: {gen_res}")

                        if unit == "credits":
                            est_left = max(0.0, round(bal - min_credits, 1))
                            db.mark_grok_key_status(k["id"], k_status, f"[{prov}] Còn ~{format_muse_balance(est_left, unit)}")
                        else:
                            db.mark_grok_key_status(k["id"], k_status, f"[{prov}] Còn {format_muse_balance(bal, unit)}")

                        save_muse_retry_ctx(job_id, muse_prompt, muse_duration, aspect_ratio, image_urls, retries=0, used_key=k["api_key"])

                        db.add_muse_video(user["id"], job_id, f"[Muse {muse_duration}s] {prompt}", cost, k["api_key"])
                        self.send_json(200, {
                            "success": True,
                            "callId": job_id,
                            "remainingBalance": new_balance,
                        })
                        return
                    except Exception as api_err:
                        err_s = str(api_err)
                        low = err_s.lower()
                        print(f"[MUSE] Error on key #{k['id']} ({prov}): {err_s[:300]}")
                        if is_sangtao_key_dead_error(err_s):
                            # Xác minh lại qua get_balance_detail() trước khi tạm ngưng (TUYỆT ĐỐI không xoá mất!)
                            try:
                                cli.get_balance_detail()
                                last_err = "Hệ thống AI đang bận hoặc lỗi tạm thời. Số dư của bạn đã được hoàn lại, vui lòng thử lại sau ít phút!"
                                continue
                            except Exception as verify_err:
                                if is_sangtao_key_dead_error(verify_err):
                                    from datetime import datetime, timezone, timedelta
                                    ts = datetime.now(timezone(timedelta(hours=7))).strftime("%d/%m %H:%M")
                                    db.mark_grok_key_status(k["id"], "invalid", f"[{prov} · {pool_tag} · {ts}] HTTP 401: {err_s[:90]}")
                                last_err = "Máy chủ Muse 2 (Vip) đang tạm bảo trì. Số dư của bạn đã được hoàn lại, vui lòng thử lại sau ít phút!"
                                continue
                        if any(w in low for w in ("insufficient", "credit", "balance", "402")):
                            # Kiểm tra lại số dư thật (bao gồm lockedCredit) — chỉ tạm ngưng (KHÔNG xoá mất) khi thực sự cạn!
                            try:
                                real_bal, real_locked = cli.get_balance_detail()
                                real_unit = getattr(cli, "balance_unit", unit)
                                real_min = 1000.0 if real_unit == "tokens" else (1.0 if real_unit in ("đ", "quota") else MUSE_MIN_KEY_CREDITS)
                                bal_fmt = format_muse_balance(real_bal, real_unit)
                                if (real_bal + real_locked) < real_min:
                                    from datetime import datetime, timezone, timedelta
                                    ts = datetime.now(timezone(timedelta(hours=7))).strftime("%d/%m %H:%M")
                                    db.mark_grok_key_status(k["id"], "invalid", f"[{prov} · {pool_tag} · {ts}] Hết số dư ({bal_fmt})")
                                else:
                                    lock_note = f" (đang giữ {format_muse_balance(real_locked, real_unit)})" if real_locked > 0 else ""
                                    db.mark_grok_key_status(k["id"], k_status, f"[{prov}] Còn {bal_fmt}{lock_note}")
                            except Exception:
                                pass
                            last_err = "Máy chủ Muse 2 (Vip) đang tạm hết suất xử lý. Số dư của bạn đã được hoàn lại, vui lòng thử lại sau ít phút!"
                            continue
                        if any(w in low for w in ("agent_queue_full", "429", "quota", "timeout", "500", "502", "503", "504", "403", "bad gateway", "lỗi kết nối", "không hợp lệ", "eof", "ssl", "reset", "timed out", "đủ số luồng", "giới hạn")):
                            if is_aimu:
                                # Aimu đang sập/lỗi -> đánh dấu nghỉ 2 phút & nhảy thẳng sang SangTao.ai!
                                AIMU_DOWN_UNTIL = time.time() + AIMU_COOLDOWN_SEC
                                aimu_failed_this_req = True
                                print(f"[MUSE] Aimu circuit breaker OPEN for {AIMU_COOLDOWN_SEC}s -> failing over to SangTao.ai")
                            if is_nt:
                                nt_fails_this_req += 1
                                if nt_fails_this_req >= 2:
                                    print(f"[MUSE] LinhStudio hit {nt_fails_this_req} errors/limits this req -> jumping straight to Aimu.site")
                            last_err = "Hệ thống AI đang quá tải hoặc bảo trì tạm thời. Số dư của bạn đã được hoàn lại, vui lòng thử lại sau ít phút!"
                            continue
                        if is_nt:
                            nt_fails_this_req += 1
                            last_err = "Hệ thống AI đang quá tải hoặc bảo trì tạm thời. Số dư của bạn đã được hoàn lại, vui lòng thử lại sau ít phút!"
                            continue
                        if is_aimu:
                            # Mọi lỗi khác từ Aimu (kể cả lỗi prompt/400) -> không dừng giữa chừng, thử ngay sang SangTao.ai!
                            aimu_failed_this_req = True
                            last_err = "Hệ thống AI đang quá tải hoặc bảo trì tạm thời. Số dư của bạn đã được hoàn lại, vui lòng thử lại sau ít phút!"
                            continue
                        last_err = sanitize_customer_error(
                            err_s,
                            fallback="Yêu cầu tạo video tạm thời không xử lý được. Số dư của bạn đã được hoàn lại, vui lòng kiểm tra lại ảnh/mô tả hoặc thử lại sau!",
                        )
                        break

                auto_hide_grok_if_empty()
                db.adjust_user_balance(user["id"], cost)
                self.send_json(500, {"success": False, "error": sanitize_customer_error(last_err)})
            except Exception as e:
                print(f"[MUSE] Unhandled create-video error: {e}")
                self.send_json(500, {"success": False, "error": sanitize_customer_error(e)})
            return

        # API ADMIN: Nạp / Cộng / Trừ tiền khách hàng (/api/admin/users/adjust-balance)
        if path == "/api/admin/users/adjust-balance":
            if not self.is_admin_authenticated():
                self.send_json(401, {"success": False, "error": "Yêu cầu quyền Quản trị viên!"})
                return
            body = self.rfile.read(content_length)
            try:
                data = json.loads(body.decode("utf-8"))
                user_id = data.get("userId")
                amount = int(data.get("amount", 0))
                action = data.get("action", "add")

                if not user_id or amount <= 0:
                    self.send_json(400, {"success": False, "error": "Dữ liệu không hợp lệ!"})
                    return

                diff = amount if action == "add" else -amount
                new_bal = db.adjust_user_balance(user_id, diff)

                if new_bal is None:
                    self.send_json(404, {"success": False, "error": "Không tìm thấy khách hàng!"})
                    return

                self.send_json(200, {"success": True, "newBalance": new_bal})
            except Exception as e:
                self.send_json(500, {"success": False, "error": str(e)})
            return

        # API: ĐĂNG KÝ TÀI KHOẢN MỚI
        if path == "/api/auth/register":
            body = self.rfile.read(content_length)
            try:
                data = json.loads(body.decode("utf-8"))
                username = data.get("username", "").strip()
                email = data.get("email", "").strip()
                password = data.get("password", "")

                if not username or not email or not password:
                    self.send_json(400, {"success": False, "error": "Vui lòng điền đủ tên đăng nhập, email và mật khẩu!"})
                    return

                if len(password) < 6:
                    self.send_json(400, {"success": False, "error": "Mật khẩu tối thiểu phải từ 6 ký tự!"})
                    return

                # Kiểm tra trùng lặp
                if db.find_user_by_login(username) or db.find_user_by_login(email):
                    self.send_json(400, {"success": False, "error": "Tên đăng nhập hoặc Email này đã được sử dụng!"})
                    return

                # Khách mới đăng ký: số dư = 0đ (bắt buộc nạp tiền mới được tạo video, chống spam SLL)
                initial_balance = 0 
                pwd_hash = hash_password(password)
                user = db.create_user(username, email, pwd_hash, initial_balance)

                # Tạo session token
                token = str(uuid.uuid4())
                db.create_session(token, user["id"])

                self.send_json(200, {
                    "success": True,
                    "token": token,
                    "user": {"id": user["id"], "username": username, "email": email, "balance": initial_balance}
                })
            except Exception as e:
                self.send_json(500, {"success": False, "error": str(e)})
            return

        # API: ĐĂNG NHẬP
        if path == "/api/auth/login":
            body = self.rfile.read(content_length)
            try:
                data = json.loads(body.decode("utf-8"))
                username = data.get("username", "").strip()
                password = data.get("password", "")

                if not username or not password:
                    self.send_json(400, {"success": False, "error": "Vui lòng nhập tên đăng nhập và mật khẩu!"})
                    return

                pwd_hash = hash_password(password)
                user = db.find_user_by_login(username)
                if not user or user.get("password_hash") != pwd_hash:
                    self.send_json(400, {"success": False, "error": "Tên đăng nhập hoặc mật khẩu không chính xác!"})
                    return

                token = str(uuid.uuid4())
                db.create_session(token, user["id"])

                self.send_json(200, {
                    "success": True,
                    "token": token,
                    "user": {"id": user["id"], "username": user["username"], "email": user["email"], "balance": user["balance"]}
                })
            except Exception as e:
                self.send_json(500, {"success": False, "error": str(e)})
            return

        # API: ĐĂNG XUẤT
        if path == "/api/auth/logout":
            auth_header = self.headers.get("Authorization", "")
            if auth_header.startswith("Bearer "):
                token = auth_header.split(" ")[1].strip()
                db.delete_session(token)
            self.send_json(200, {"success": True})
            return

        # API: TẠO VIDEO (CÓ KIỂM TRA & TRỪ TIỀN KHÁCH HÀNG)
        if path == "/api/create-video":
            if not db.get_site_config().get("showKling", True):
                self.send_json(503, {
                    "success": False,
                    "error": "Hệ thống Kling (Ảnh Sang Video & Motion Control) đang bảo trì. Quý khách vui lòng dùng tab Muse 2 (Vip)!"
                })
                return
            user = self.get_authenticated_user()
            if not user:
                self.send_json(401, {"success": False, "error": "AUTH_REQUIRED", "message": "Vui lòng đăng nhập hoặc tạo tài khoản trước khi tạo video!"})
                return

            body = self.rfile.read(content_length)
            try:
                req_data = json.loads(body.decode("utf-8"))
                model = req_data.get("model", "4.0-flash")
                duration = int(req_data.get("durationSeconds", 5))
                is_motion = bool(req_data.get("motionVideoObjectKey"))

                # Tính giá bán lẻ cho khách (Gấp đôi giá gốc để có lợi nhuận)
                cost = get_customer_price(model, duration, is_motion)

                # Kiểm tra số dư của khách hàng
                if user["balance"] < cost:
                    self.send_json(402, {
                        "success": False,
                        "error": "INSUFFICIENT_BALANCE",
                        "message": f"Số dư của bạn không đủ ({user['balance']} đ). Lượt này cần {cost} đ. Vui lòng nạp thêm tiền để tiếp tục!"
                    })
                    return

                # Trừ tiền tài khoản của khách trước
                new_balance = db.adjust_user_balance(user["id"], -cost)

                # Chuẩn bị payload gửi sang Klinggiare
                batch_payload = {
                    "prompt": req_data.get("prompt") or "Video chất lượng cao",
                    "settings": {
                        "model": model,
                        "durationSeconds": duration,
                        "aspectRatio": req_data.get("aspectRatio", "16:9"),
                        "resolution": "720p",
                        "audio": bool(req_data.get("audio", True))
                    }
                }
                
                if req_data.get("imageKeys"):
                    batch_payload["imageKeys"] = req_data.get("imageKeys")
                if req_data.get("endFrameKey"):
                    batch_payload["endFrameKey"] = req_data.get("endFrameKey")

                # TỰ ĐỘNG HIỆU CHỈNH THÔNG SỐ ĐẢM BẢO KHÔNG BỊ LỖI API:
                if is_motion:
                    batch_payload["jobType"] = "motion_control"
                    batch_payload["motionVideoObjectKey"] = req_data.get("motionVideoObjectKey")
                    batch_payload["keepOriginalSound"] = req_data.get("keepOriginalSound", True)
                    batch_payload["settings"]["model"] = "2.6"
                    batch_payload["settings"]["durationSeconds"] = 0
                else:
                    # Model 4.0 Pro cố định 5s
                    if model == "4.0":
                        batch_payload["settings"]["durationSeconds"] = 5
                    # Model 3.0 cố định 10s
                    elif model == "3.0":
                        batch_payload["settings"]["durationSeconds"] = 10

                    # Model 2.6 và 3.0 KHÔNG hỗ trợ audio=True (Kling API từ chối nếu gửi audio=true)
                    if model in ["2.6", "3.0"]:
                        batch_payload["settings"]["audio"] = False

                    # Model 2.1 chỉ hỗ trợ Ảnh sang Video
                    if model == "2.1" and not req_data.get("imageKeys"):
                        db.adjust_user_balance(user["id"], cost)
                        self.send_json(400, {
                            "success": False,
                            "error": "Mô hình Kling 2.1 chỉ hỗ trợ chế độ 'Ảnh Sang Video'. Vui lòng chọn tab Ảnh Sang Video hoặc chuyển sang Kling 4.0 Flash."
                        })
                        return

                idempotency_key = str(uuid.uuid4())

                # Chọn đúng key Kling đã upload ảnh/video (hoặc key còn tiền nếu tạo text-to-video)
                kling_req_key = None
                _ref_objs = list(req_data.get("imageKeys") or [])
                if req_data.get("endFrameKey"):
                    _ref_objs.append(req_data.get("endFrameKey"))
                if req_data.get("motionVideoObjectKey"):
                    _ref_objs.append(req_data.get("motionVideoObjectKey"))
                with KLING_KEY_LOCK:
                    for _ok in _ref_objs:
                        if str(_ok) in KLING_OBJECT_KEY_MAP:
                            kling_req_key = KLING_OBJECT_KEY_MAP[str(_ok)]
                            break
                if not kling_req_key:
                    kling_req_key = get_active_kling_key(min_balance=max(300, cost // 2))

                # Gọi API Klinggiare
                req = urllib.request.Request(
                    f"{API_BASE}/api/v1/ext/batches",
                    data=json.dumps(batch_payload).encode("utf-8"),
                    headers={
                        "Authorization": f"Bearer {kling_req_key}",
                        "Content-Type": "application/json",
                        "Idempotency-Key": idempotency_key,
                        "User-Agent": "Mozilla/5.0"
                    }
                )
                
                try:
                    with urllib.request.urlopen(req, timeout=15) as res:
                        batch_data = json.loads(res.read().decode("utf-8"))
                        jobs = batch_data.get("jobs", [])
                        job_id = jobs[0].get("id") if jobs else None
                        if job_id:
                            remember_kling_job_key(job_id, kling_req_key)
                        
                        # Lưu lịch sử tạo video vào DB đám mây
                        db.add_user_video(user["id"], job_id, batch_payload["prompt"], cost, "processing")

                        self.send_json(200, {
                            "success": True, 
                            "batch": batch_data,
                            "jobId": job_id,
                            "remainingBalance": new_balance
                        })
                except Exception as api_err:
                    # NẾU API LỖI -> HOÀN LẠI TIỀN CHO KHÁCH NGAY LẬP TỨC!
                    db.adjust_user_balance(user["id"], cost)
                    raise api_err

            except urllib.error.HTTPError as e:
                raw_err = e.read().decode("utf-8", errors="replace")
                print(f"[KLING] HTTP {e.code}: {raw_err[:300]}")
                self.send_json(e.code, {"success": False, "error": sanitize_customer_error(raw_err)})
            except Exception as e:
                print(f"[KLING] Error: {e}")
                self.send_json(500, {"success": False, "error": sanitize_customer_error(e)})
            return

        # API: Bước 1 Upload thẳng từ trình duyệt lên Cloudflare R2 (không tốn băng thông Render)
        if path == "/api/upload-init":
            body = self.rfile.read(content_length)
            try:
                req_data = json.loads(body.decode("utf-8"))
                filename = (req_data.get("filename") or "upload.jpg").strip()
                raw_ct = (req_data.get("contentType") or "").strip().lower()
                size_bytes = int(req_data.get("sizeBytes") or 0)
                ext = filename.lower().rsplit(".", 1)[-1] if "." in filename else ""
                allowed = ("image/jpeg", "image/png", "image/webp", "image/gif", "video/mp4", "video/quicktime", "video/webm")
                if raw_ct in allowed:
                    mime = raw_ct
                elif ext in ("jpg", "jpeg"):
                    mime = "image/jpeg"
                elif ext == "png":
                    mime = "image/png"
                elif ext == "webp":
                    mime = "image/webp"
                elif ext == "gif":
                    mime = "image/gif"
                elif ext == "mov":
                    mime = "video/quicktime"
                elif ext == "webm":
                    mime = "video/webm"
                elif ext in ("mp4", "m4v", "3gp"):
                    mime = "video/mp4"
                else:
                    mime = "video/mp4" if "video" in raw_ct else "image/jpeg"

                init_payload = {
                    "files": [{
                        "filename": filename,
                        "contentType": mime,
                        "sizeBytes": size_bytes
                    }]
                }
                kling_up_key = get_active_kling_key(min_balance=300)
                req1 = urllib.request.Request(
                    f"{API_BASE}/api/v1/ext/batches/uploads/init",
                    data=json.dumps(init_payload).encode("utf-8"),
                    headers={"Authorization": f"Bearer {kling_up_key}", "Content-Type": "application/json", "User-Agent": "Mozilla/5.0"}
                )
                with urllib.request.urlopen(req1, timeout=30) as res1:
                    init_data = json.loads(res1.read().decode("utf-8"))
                    item = init_data["items"][0]
                    remember_kling_object_key(item.get("objectKey"), kling_up_key)
                self.send_json(200, {"success": True, "item": item})
            except urllib.error.HTTPError as e:
                err_text = e.read().decode("utf-8", errors="ignore")
                self.send_json(e.code, {"success": False, "error": err_text})
            except Exception as e:
                self.send_json(500, {"success": False, "error": str(e)})
            return

        # API: Bước 3 Xác nhận hoàn tất upload thẳng lên R2 (~100 bytes)
        if path == "/api/upload-complete":
            body = self.rfile.read(content_length)
            try:
                req_data = json.loads(body.decode("utf-8"))
                object_key = (req_data.get("objectKey") or "").strip()
                if not object_key:
                    raise ValueError("Thiếu objectKey")
                comp_payload = {"items": [{"objectKey": object_key}]}
                with KLING_KEY_LOCK:
                    _pref = KLING_OBJECT_KEY_MAP.get(object_key)
                _ordered = ([_pref] if _pref else []) + [k for k in KLING_ALL_KEYS if k != _pref]
                upload_res = None
                _last_he = None
                for _ck in _ordered:
                    try:
                        req3 = urllib.request.Request(
                            f"{API_BASE}/api/v1/ext/batches/uploads/complete",
                            data=json.dumps(comp_payload).encode("utf-8"),
                            headers={"Authorization": f"Bearer {_ck}", "Content-Type": "application/json", "User-Agent": "Mozilla/5.0"}
                        )
                        with urllib.request.urlopen(req3, timeout=30) as res3:
                            upload_res = json.loads(res3.read().decode("utf-8"))
                            remember_kling_object_key(object_key, _ck)
                            break
                    except urllib.error.HTTPError as _he:
                        _last_he = _he
                        continue
                if upload_res is None:
                    raise _last_he if _last_he else RuntimeError("Không xác nhận được upload")
                self.send_json(200, {"success": True, "data": upload_res})
            except urllib.error.HTTPError as e:
                err_text = e.read().decode("utf-8", errors="ignore")
                self.send_json(e.code, {"success": False, "error": err_text})
            except Exception as e:
                self.send_json(500, {"success": False, "error": str(e)})
            return

        # API: Tải ảnh/video lên Klinggiare (Fallback qua server nếu trình duyệt bị chặn R2 trực tiếp)
        if path == "/api/upload-image":
            content_type = self.headers.get("Content-Type", "")
            body = self.rfile.read(content_length)
            try:
                m = re.search(r"boundary=([^;\s]+)", content_type)
                if not m:
                    raise ValueError("Missing multipart boundary")
                boundary = m.group(1).strip('"').encode("utf-8")
                parts = body.split(b"--" + boundary)
                upload_res = None

                for part in parts:
                    if b"Content-Disposition" not in part:
                        continue
                    part = part.lstrip(b"\r\n")
                    if b"\r\n\r\n" not in part:
                        continue
                    header_bytes, file_bytes = part.split(b"\r\n\r\n", 1)
                    if file_bytes.endswith(b"\r\n"):
                        file_bytes = file_bytes[:-2]
                    header_str = header_bytes.decode("utf-8", errors="ignore")
                    fn_match = re.search(r'filename="([^"]+)"', header_str)
                    filename = fn_match.group(1) if fn_match else "upload.mp4"
                    ct_match = re.search(r"Content-Type:\s*([^\r\n]+)", header_str, re.IGNORECASE)
                    part_ct = ct_match.group(1).strip().lower() if ct_match else ""

                    ext = filename.lower().rsplit(".", 1)[-1] if "." in filename else ""
                    if file_bytes.startswith(b"\xff\xd8\xff"):
                        mime = "image/jpeg"
                    elif file_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
                        mime = "image/png"
                    elif file_bytes[:4] == b"RIFF" and file_bytes[8:12] == b"WEBP":
                        mime = "image/webp"
                    elif file_bytes.startswith((b"GIF87a", b"GIF89a")):
                        mime = "image/gif"
                    elif file_bytes.startswith(b"\x1a\x45\xdf\xa3"):
                        mime = "video/webm"
                    elif len(file_bytes) >= 12 and file_bytes[4:8] in (b"ftyp", b"moov", b"wide", b"mdat"):
                        if ext == "mov" or file_bytes[8:12] == b"qt  ":
                            mime = "video/quicktime"
                        else:
                            mime = "video/mp4"
                    elif ext in ("jpg", "jpeg"):
                        mime = "image/jpeg"
                    elif ext == "png":
                        mime = "image/png"
                    elif ext == "webp":
                        mime = "image/webp"
                    elif ext == "gif":
                        mime = "image/gif"
                    elif ext == "mov":
                        mime = "video/quicktime"
                    elif ext == "webm":
                        mime = "video/webm"
                    elif ext in ("mp4", "m4v", "3gp", "mov"):
                        mime = "video/mp4"
                    elif part_ct in ("image/jpeg", "image/png", "image/webp", "image/gif", "video/mp4", "video/quicktime", "video/webm"):
                        mime = part_ct
                    else:
                        mime = "video/mp4" if "video" in part_ct else "image/jpeg"

                    # Bước 1: Lấy Presigned Upload URL từ Klinggiare
                    init_payload = {
                        "files": [{
                            "filename": filename,
                            "contentType": mime,
                            "sizeBytes": len(file_bytes)
                        }]
                    }
                    kling_up_key = get_active_kling_key(min_balance=300)
                    req1 = urllib.request.Request(
                        f"{API_BASE}/api/v1/ext/batches/uploads/init",
                        data=json.dumps(init_payload).encode("utf-8"),
                        headers={"Authorization": f"Bearer {kling_up_key}", "Content-Type": "application/json", "User-Agent": "Mozilla/5.0"}
                    )
                    with urllib.request.urlopen(req1, timeout=30) as res1:
                        init_data = json.loads(res1.read().decode("utf-8"))
                        item = init_data["items"][0]
                        remember_kling_object_key(item.get("objectKey"), kling_up_key)

                    # Bước 2: PUT trực tiếp dữ liệu file lên kho lưu trữ Cloudflare R2
                    req2 = urllib.request.Request(
                        item["uploadUrl"],
                        data=file_bytes,
                        headers={"Content-Type": item["contentType"], "User-Agent": "Mozilla/5.0"},
                        method="PUT"
                    )
                    with urllib.request.urlopen(req2, timeout=180) as res2:
                        _ = res2.read()

                    # Bước 3: Xác nhận hoàn tất upload (uploads/complete)
                    comp_payload = {"items": [{"objectKey": item["objectKey"]}]}
                    req3 = urllib.request.Request(
                        f"{API_BASE}/api/v1/ext/batches/uploads/complete",
                        data=json.dumps(comp_payload).encode("utf-8"),
                        headers={"Authorization": f"Bearer {kling_up_key}", "Content-Type": "application/json", "User-Agent": "Mozilla/5.0"}
                    )
                    with urllib.request.urlopen(req3, timeout=30) as res3:
                        upload_res = json.loads(res3.read().decode("utf-8"))
                    break

                if not upload_res:
                    raise ValueError("Không tìm thấy dữ liệu tệp tải lên")

                self.send_json(200, {"success": True, "data": upload_res})
            except urllib.error.HTTPError as e:
                err_text = e.read().decode("utf-8")
                try:
                    err_json = json.loads(err_text)
                    err_msg = err_json.get("error", {}).get("message") or err_text
                except Exception:
                    err_msg = err_text
                self.send_json(e.code, {"success": False, "error": err_msg})
            except Exception as e:
                self.send_json(500, {"success": False, "error": str(e)})
            return

        self.send_json(404, {"error": "Not Found"})

class MultiThreadedHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True

def run():
    os.chdir(os.path.dirname(os.path.abspath(__file__)))
    threading.Thread(target=muse_retry_watchdog_loop, daemon=True).start()
    with MultiThreadedHTTPServer(("", PORT), KlingHandler) as httpd:
        print(f"🚀 XENOECOM KLING AI WEB SERVER (MULTI-THREADED) DANG CHAY TAI:")
        print(f"👉 http://localhost:{PORT}")
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            print("\nDa dung server.")

if __name__ == "__main__":
    run()
