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
GIFT_LOCK = threading.Lock()

PORT = int(os.environ.get("PORT", 8080))
API_BASE = "https://klinggiare.com"
API_KEY = os.environ.get("KLING_API_KEY", "kling_sk_6bV7-Nvtk9GruKUDL-uMl0OfUXQEldZt_3lQF0MyLhE")
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "Theanh2025@")

# Cấu hình Muse Video (SangTao.ai API v2 - tự xoay vòng & tự xoá key hết credit)
SANGTAO_API_BASE = "https://api.sangtao.ai/v2"
MUSE_MIN_DURATION = 6
MUSE_MAX_DURATION = 30
MUSE_PRICE_PER_SEC = 40      # 40đ/giây -> 6s=240đ, 10s=400đ, 15s=600đ, 20s=800đ, 25s=1.000đ, 30s=1.200đ
MUSE_CREDIT_PER_SEC = 0.4    # 0.4 credit/giây -> 6s=2.4cr, 10s=4cr, 20s=8cr, 30s=12cr
MUSE_MIN_KEY_CREDITS = 2.4   # Dưới 2.4 credits không tạo được video 6s nào nữa -> tự xoá key
MUSE_PRICE_MAP = {d: d * MUSE_PRICE_PER_SEC for d in range(MUSE_MIN_DURATION, MUSE_MAX_DURATION + 1)}
MUSE_CREDIT_MAP = {d: round(d * MUSE_CREDIT_PER_SEC, 1) for d in range(MUSE_MIN_DURATION, MUSE_MAX_DURATION + 1)}

# Cấu hình Grok Video & Veo 3.1 Lite (legacy - giữ tương thích cho lịch sử video cũ)
CINAI_TV_MCP_URL = "https://api.cinai.tv/api/mcp"
GROK_TV_MODEL_ID = "6a30db1d92bbf9d79700005a"
VEO_TV_MODEL_ID = "6b1d56dfd92aacb810000949"
GROK_TV_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
GROK_PRICE_6S = 300
VEO_PRICE_6S = 300
GROK_PRICE_10S = 500
GROK_PRICE_15S = 700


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

    def get_balance(self):
        d = self._request("GET", "/account/balance", timeout=20)
        raw = d.get("availableCredit")
        return float(raw) if raw is not None else 0.0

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

# Cấu hình legacy (giữ tương thích cho Veo 3 / video cũ)
CINAI_ORIGIN = "https://cinai.app"
CINAI_API_BASE = f"{CINAI_ORIGIN}/api/v1"
GROK_MODEL_SLUG = "minimax-h3-rh-enhanced"
GROK_VIDEO_PRICE = 700
VEO_MODEL_SLUG = "gemini-omni-1-2"
VEO_VIDEO_PRICE = 500
GROK_USER_AGENT = GROK_TV_UA


class CinaiTvMcpClient:
    """Client đồng bộ gọi CinAI.tv MCP JSON-RPC (https://api.cinai.tv/api/mcp)."""

    def __init__(self, api_key):
        self.api_key = (api_key or "").strip()
        self.session_id = ""
        self.req_id = 1

    def _rpc(self, method, params=None, timeout=45):
        rid = self.req_id
        self.req_id += 1
        headers = {
            "User-Agent": GROK_TV_UA,
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "Authorization": f"Bearer {self.api_key}",
        }
        if self.session_id:
            headers["Mcp-Session-Id"] = self.session_id
        payload = {"jsonrpc": "2.0", "id": rid, "method": method, "params": params or {}}
        req = urllib.request.Request(
            CINAI_TV_MCP_URL,
            data=json.dumps(payload).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                new_sid = resp.headers.get("Mcp-Session-Id")
                if new_sid:
                    self.session_id = new_sid
                text = resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as e:
            err_body = e.read().decode("utf-8", errors="replace")[:260]
            raise RuntimeError(f"CinAI MCP HTTP {e.code}: {err_body}")
        except Exception as e:
            raise RuntimeError(f"Lỗi kết nối CinAI.tv: {e}")

        data_str = text
        if "data:" in text:
            for line in text.splitlines():
                if line.startswith("data:"):
                    data_str = line[5:].strip()
                    break
        obj = json.loads(data_str)
        if "error" in obj:
            err_o = obj["error"]
            msg = err_o.get("message", err_o) if isinstance(err_o, dict) else err_o
            raise RuntimeError(f"MCP Error: {msg}")
        return obj.get("result", {})

    def initialize(self):
        self._rpc(
            "initialize",
            {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "xenoecom-web", "version": "1.0"},
            },
            timeout=20,
        )

    def call_tool(self, name, arguments=None, timeout=60):
        if not self.session_id:
            self.initialize()
        res = self._rpc("tools/call", {"name": name, "arguments": arguments or {}}, timeout=timeout)
        content = res.get("content") or []
        raw_text = ""
        for item in content:
            if isinstance(item, dict) and item.get("type") == "text":
                raw_text += str(item.get("text", ""))
        is_err = bool(res.get("isError"))
        parsed = None
        if raw_text.strip().startswith(("{", "[")):
            try:
                parsed = json.loads(raw_text)
            except Exception:
                parsed = None
        if is_err:
            msg = (parsed.get("error") or parsed.get("message")) if isinstance(parsed, dict) else raw_text
            raise RuntimeError(str(msg or "CinAI MCP Tool Error"))
        return parsed if isinstance(parsed, dict) else {"text": raw_text}

    def whoami(self):
        return self.call_tool("whoami", {"profile": False}, timeout=20)

    def upload_file(self, filename, mime_type, file_bytes):
        if len(file_bytes) > 10 * 1024 * 1024:
            raise RuntimeError("Ảnh vượt quá 10MB")
        mime = (mime_type or "").lower().strip()
        if mime not in ("image/png", "image/jpeg", "image/webp", "image/gif", "image/avif"):
            mime = "image/jpeg"
        b64 = base64.b64encode(file_bytes).decode("ascii")
        res = self.call_tool(
            "upload_file",
            {"filename": filename or "image.jpg", "mime_type": mime, "data_base64": b64},
            timeout=60,
        )
        url = res.get("url") or res.get("public_url") or res.get("file_url")
        if not url:
            m = re.search(r"https://[^\s\"']+", json.dumps(res))
            url = m.group(0) if m else ""
        if not url:
            raise RuntimeError(f"Upload ảnh không trả về URL: {res}")
        return str(url)

    def generate_grok_video(self, prompt, duration="6", aspect_ratio="9:16", image_urls=None):
        args = {
            "model_id": GROK_TV_MODEL_ID,
            "prompt": prompt,
            "idempotency_key": f"grok-{uuid.uuid4().hex}",
            "settings": {
                "duration": str(duration),
                "aspect_ratio": str(aspect_ratio),
                "resolution": "720p",
            },
        }
        if image_urls:
            args["image_urls"] = image_urls
        return self.call_tool("generate", args, timeout=60)

    def generate_veo_lite_video(self, prompt, aspect_ratio="9:16", image_urls=None):
        args = {
            "model_id": VEO_TV_MODEL_ID,
            "prompt": prompt,
            "idempotency_key": f"veo-{uuid.uuid4().hex}",
            "settings": {
                "duration": "6s",
                "aspect_ratio": str(aspect_ratio),
                "download_resolution": "720p",
                "no_watermark": True,
            },
        }
        if image_urls:
            args["image_urls"] = image_urls
        return self.call_tool("generate", args, timeout=60)

    def get_job(self, job_id):
        return self.call_tool("get_job", {"job_id": str(job_id)}, timeout=25)


def extract_cinai_tv_credits(info):
    if not isinstance(info, dict):
        return None
    for field in ("credits_available", "credits_balance", "credits", "credit_balance", "balance"):
        if field in info and info[field] is not None:
            try:
                return float(info[field])
            except Exception:
                pass
    return None


def is_cinai_key_exhausted_error(err_str):
    low = str(err_str or "").lower()
    return any(w in low for w in ("credit", "insufficient", "balance", "budget", "quota", "402", "401", "403", "unauthorized", "invalid api key", "forbidden"))


def is_sangtao_key_dead_error(err_str):
    """Chỉ trả True khi API Key SangTao.ai CHẮC CHẮN sai hoặc bị thu hồi (HTTP 401). Không xoá key khi gặp lỗi mạng/403/429/5xx tạm thời."""
    low = str(err_str or "").lower()
    return any(w in low for w in ("http 401", "unauthorized", "invalid api key", "invalid_api_key", "api key not found"))


def auto_hide_grok_if_empty():
    """Tự động ẩn tab Muse Video (và chuyển tab mặc định về Ảnh Sang Video nếu đang chọn Muse) khi cả 2 kho (Trả phí & Miễn phí 10s) đều hết sạch key."""
    try:
        if not db.get_active_grok_keys() and not db.get_active_muse_10s_keys():
            cfg = db.get_site_config()
            if cfg.get("showMuse", True):
                new_tab = "image" if cfg.get("defaultTab") == "muse" else cfg.get("defaultTab", "image")
                db.save_site_config(default_tab=new_tab, show_muse=False)
                return True
    except Exception as e:
        print("[MUSE] auto_hide_grok_if_empty error:", e)
    return False


def extract_cinai_tv_video_url(job):
    if not isinstance(job, dict):
        return ""
    for k in ("video_url", "output_url", "media_url", "url", "result_url"):
        v = job.get(k)
        if isinstance(v, str) and v.startswith("http"):
            return v
    for list_key in ("outputs", "output", "results", "media", "assets", "files"):
        val = job.get(list_key)
        if isinstance(val, list):
            for item in val:
                if isinstance(item, str) and item.startswith("http"):
                    return item
                if isinstance(item, dict):
                    for k in ("video_url", "url", "output_url", "download_url", "src"):
                        u = item.get(k)
                        if isinstance(u, str) and u.startswith("http"):
                            return u
        elif isinstance(val, dict):
            for k in ("video_url", "url", "output_url", "download_url"):
                u = val.get(k)
                if isinstance(u, str) and u.startswith("http"):
                    return u
    raw = json.dumps(job)
    m = re.search(r"https://[^\s\"']+\.mp4[^\s\"']*", raw, re.IGNORECASE)
    if m:
        return m.group(0)
    m2 = re.search(r"https://[^\s\"']+(?:video|media|output|r2|cloudflare|cinai)[^\s\"']*", raw, re.IGNORECASE)
    return m2.group(0) if m2 else ""

def cinai_json_request(method, path, api_key, payload=None, timeout=45):
    url = f"{CINAI_API_BASE}{path}"
    headers = {"User-Agent": GROK_USER_AGENT, "Accept": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    body = None
    if payload is not None:
        headers["Content-Type"] = "application/json"
        body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            try:
                data = json.loads(raw)
            except Exception:
                data = {"raw": raw}
            return resp.status, data
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", errors="replace")
        try:
            data = json.loads(raw)
        except Exception:
            data = {"error": raw or str(e)}
        return e.code, data
    except Exception as e:
        return 502, {"error": f"Không kết nối được tới máy chủ Grok AI: {e}"}

def extract_cinai_video_urls(obj):
    urls = []
    def walk(node):
        if isinstance(node, str):
            s = node.strip()
            if s.startswith(("/api/", "/media/", "/uploads/")):
                s = f"{CINAI_ORIGIN}{s}"
            if s.startswith(("http://", "https://")) and s not in urls:
                urls.append(s)
        elif isinstance(node, dict):
            priority = ("resultUrls", "result_urls", "video_url", "video", "videos", "output", "outputs", "urls", "url", "files", "media", "result")
            for k in priority:
                if k in node:
                    walk(node[k])
            for k, v in node.items():
                if k not in priority:
                    walk(v)
        elif isinstance(node, list):
            for item in node:
                walk(item)
    walk(obj)
    return urls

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

    def do_GET(self):
        path = self.path.split("?")[0]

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

                # Lấy số dư ví Klinggiare gốc
                kling_balance = 0
                try:
                    req = urllib.request.Request(
                        f"{API_BASE}/api/v1/ext/wallet",
                        headers={"Authorization": f"Bearer {API_KEY}", "User-Agent": "Mozilla/5.0"}
                    )
                    with urllib.request.urlopen(req, timeout=5) as res:
                        w_data = json.loads(res.read().decode("utf-8"))
                        kling_balance = w_data.get("balance", 0)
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

        # API PUBLIC: Lấy cấu hình giao diện Web (Tab mặc định & Bật/Tắt Grok Video)
        if path == "/api/site-config":
            auto_hide_grok_if_empty()
            cfg = db.get_site_config()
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
                cli = SangTaoMuseClient(used_key)
                st_res = cli.get_video_job(job_id)
                st = str(st_res.get("status") or "processing").lower()
                vurl = str(st_res.get("resultUrl") or "").strip()
                if st == "complete" and vurl:
                    db.update_grok_video_url(job_id, vurl)
                    self.send_json(200, {"success": True, "status": "success", "videoUrl": vurl})
                    return
                if st in ("error", "failed", "canceled", "cancelled"):
                    if rec.get("status") == "processing":
                        db.update_grok_video_failed(job_id)
                        if rec.get("user_id") and rec.get("cost"):
                            db.adjust_user_balance(rec["user_id"], int(rec["cost"]))
                    err_msg = str(st_res.get("error") or st_res.get("failureKind") or "Lỗi xử lý")
                    self.send_json(200, {"success": True, "status": "failed", "error": err_msg})
                    return
                self.send_json(200, {"success": True, "status": st or "processing"})
            except Exception:
                self.send_json(200, {"success": True, "status": "processing"})
            return

        # API GROK: Kiểm tra trạng thái job Grok Video (/api/grok/job/<call_id>)
        if path.startswith("/api/grok/job/"):
            call_id = path.replace("/api/grok/job/", "").strip()
            rec = db.get_grok_video_by_call_id(call_id)
            if not rec:
                self.send_json(404, {"success": False, "error": "Không tìm thấy lệnh Grok Video"})
                return
            if rec.get("status") == "success" and rec.get("video_url"):
                self.send_json(200, {"success": True, "status": "success", "videoUrl": rec["video_url"]})
                return
            if rec.get("status") == "failed":
                self.send_json(200, {"success": True, "status": "failed", "error": "Tạo video thất bại (Đã hoàn tiền)"})
                return

            used_key = rec.get("used_key") or ""
            # CinAI.tv MCP API (key cinai_sk_...)
            if used_key.startswith("cinai_sk_"):
                try:
                    cli = CinaiTvMcpClient(used_key)
                    st_res = cli.get_job(call_id)
                    cst = str(st_res.get("status") or st_res.get("state") or "processing").lower()
                    vurl = extract_cinai_tv_video_url(st_res)
                    if vurl and cst in ("", "completed", "succeeded", "done", "success", "finished"):
                        db.update_grok_video_url(call_id, vurl)
                        self.send_json(200, {"success": True, "status": "success", "videoUrl": vurl})
                        return
                    if cst in ("failed", "canceled", "cancelled", "error"):
                        if rec.get("status") == "processing":
                            db.update_grok_video_failed(call_id)
                            if rec.get("user_id") and rec.get("cost"):
                                db.adjust_user_balance(rec["user_id"], int(rec["cost"]))
                        self.send_json(200, {"success": True, "status": "failed", "error": str(st_res.get("error") or st_res.get("message") or "Lỗi xử lý")})
                        return
                    self.send_json(200, {"success": True, "status": cst or "processing"})
                    return
                except Exception:
                    self.send_json(200, {"success": True, "status": "processing"})
                    return

            # Legacy cinai.app fallback
            st_code, cdata = cinai_json_request("GET", f"/calls/{urllib.parse.quote(call_id)}", used_key, timeout=15)
            call_obj = None
            if isinstance(cdata, dict):
                call_obj = (cdata.get("data") or {}).get("call") if isinstance(cdata.get("data"), dict) else cdata.get("call")
            if isinstance(call_obj, dict):
                cst = (call_obj.get("status") or "processing").lower()
                if cst == "succeeded":
                    urls = extract_cinai_video_urls(call_obj.get("output"))
                    vurl = urls[0] if urls else None
                    if vurl:
                        db.update_grok_video_url(call_id, vurl)
                        self.send_json(200, {"success": True, "status": "success", "videoUrl": vurl})
                        return
                elif cst in ("failed", "canceled", "cancelled", "error"):
                    if rec.get("status") == "processing":
                        db.update_grok_video_failed(call_id)
                        if rec.get("user_id") and rec.get("cost"):
                            db.adjust_user_balance(rec["user_id"], int(rec["cost"]))
                    self.send_json(200, {"success": True, "status": "failed", "error": str(call_obj.get("error") or "Lỗi xử lý")})
                    return
                self.send_json(200, {"success": True, "status": cst})
                return
            self.send_json(200, {"success": True, "status": "processing"})
            return

        # API: Lấy lịch sử video của khách (Tự động đồng bộ trạng thái các video đang render từ Klinggiare & Grok)
        if path == "/api/user/videos":
            user = self.get_authenticated_user()
            if not user:
                self.send_json(401, {"success": False, "error": "Chưa đăng nhập"})
                return
            videos = db.get_user_videos(user["id"], limit=30)
            # Kiểm tra và cập nhật tối đa 5 video đang ở trạng thái processing gần nhất
            checked = 0
            for v in videos:
                if v.get("status") == "processing" and checked < 5:
                    if v.get("provider") == "muse" and v.get("externalId"):
                        checked += 1
                        jid = v["externalId"]
                        ukey = v.get("usedKey") or ""
                        try:
                            cli = SangTaoMuseClient(ukey)
                            st_res = cli.get_video_job(jid)
                            st = str(st_res.get("status") or "").lower()
                            vurl = str(st_res.get("resultUrl") or "").strip()
                            if st == "complete" and vurl:
                                db.update_grok_video_url(jid, vurl)
                                v["videoUrl"] = vurl
                                v["status"] = "success"
                            elif st in ("error", "failed", "canceled", "cancelled"):
                                db.update_grok_video_failed(jid)
                                if v.get("cost"):
                                    db.adjust_user_balance(user["id"], int(v["cost"]))
                                v["status"] = "failed"
                        except Exception:
                            pass
                    elif v.get("provider") == "grok" and v.get("externalId"):
                        checked += 1
                        cid = v["externalId"]
                        ukey = v.get("usedKey") or ""
                        try:
                            if ukey.startswith("cinai_sk_"):
                                cli = CinaiTvMcpClient(ukey)
                                st_res = cli.get_job(cid)
                                cst = str(st_res.get("status") or st_res.get("state") or "").lower()
                                vurl = extract_cinai_tv_video_url(st_res)
                                if vurl and cst in ("", "completed", "succeeded", "done", "success", "finished"):
                                    db.update_grok_video_url(cid, vurl)
                                    v["videoUrl"] = vurl
                                    v["status"] = "success"
                                elif cst in ("failed", "canceled", "cancelled", "error"):
                                    db.update_grok_video_failed(cid)
                                    if v.get("cost"):
                                        db.adjust_user_balance(user["id"], int(v["cost"]))
                                    v["status"] = "failed"
                            else:
                                _, cdata = cinai_json_request("GET", f"/calls/{urllib.parse.quote(cid)}", ukey, timeout=8)
                                call_obj = (cdata.get("data") or {}).get("call") if isinstance(cdata, dict) and isinstance(cdata.get("data"), dict) else (cdata.get("call") if isinstance(cdata, dict) else None)
                                if isinstance(call_obj, dict):
                                    cst = (call_obj.get("status") or "").lower()
                                    if cst == "succeeded":
                                        urls = extract_cinai_video_urls(call_obj.get("output"))
                                        if urls:
                                            db.update_grok_video_url(cid, urls[0])
                                            v["videoUrl"] = urls[0]
                                            v["status"] = "success"
                                    elif cst in ("failed", "canceled", "cancelled", "error"):
                                        db.update_grok_video_failed(cid)
                                        v["status"] = "failed"
                                        if v.get("cost"):
                                            db.adjust_user_balance(user["id"], int(v["cost"]))
                        except Exception:
                            pass
                    elif v.get("jobId"):
                        checked += 1
                        jid = v["jobId"]
                        try:
                            jreq = urllib.request.Request(
                                f"{API_BASE}/api/v1/ext/jobs/{jid}",
                                headers={"Authorization": f"Bearer {API_KEY}", "User-Agent": "Mozilla/5.0"}
                            )
                            with urllib.request.urlopen(jreq, timeout=6) as jres:
                                jdata = json.loads(jres.read().decode("utf-8"))
                            jst = jdata.get("status")
                            if jst == "success":
                                vurl = None
                                try:
                                    vreq = urllib.request.Request(
                                        f"{API_BASE}/api/v1/ext/jobs/{jid}/video-url",
                                        headers={"Authorization": f"Bearer {API_KEY}", "User-Agent": "Mozilla/5.0"}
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

        # API: Kiểm tra trạng thái bảo trì hệ thống
        if path == "/api/system/status":
            try:
                req = urllib.request.Request(
                    f"{API_BASE}/api/v1/system/status",
                    headers={"User-Agent": "Mozilla/5.0"}
                )
                with urllib.request.urlopen(req, timeout=8) as res:
                    data = json.loads(res.read().decode("utf-8"))
                    self.send_json(200, {"success": True, "status": data})
            except urllib.error.HTTPError as e:
                if e.code == 503:
                    self.send_json(200, {
                        "success": True,
                        "status": {
                            "maintenance": True,
                            "maintenanceMessage": "Hệ thống đang bảo trì để nâng cấp (dự kiến hoàn tất trong khoảng 10 phút). Video đang render vẫn tiếp tục bình thường."
                        }
                    })
                    return
                self.send_json(e.code, {"success": False, "error": str(e)})
            except Exception as e:
                self.send_json(200, {
                    "success": True,
                    "status": {
                        "maintenance": True,
                        "maintenanceMessage": "Máy chủ AI đang bảo trì định kỳ. Quý khách vui lòng quay lại sau ít phút!"
                    }
                })
            return

        # API: Kiểm tra trạng thái Job (/api/job/501)
        if path.startswith("/api/job/"):
            job_id = path.replace("/api/job/", "").strip()
            try:
                req = urllib.request.Request(
                    f"{API_BASE}/api/v1/ext/jobs/{job_id}",
                    headers={
                        "Authorization": f"Bearer {API_KEY}",
                        "User-Agent": "Mozilla/5.0"
                    }
                )
                with urllib.request.urlopen(req, timeout=10) as res:
                    job_data = json.loads(res.read().decode("utf-8"))
                    video_url = None
                    if job_data.get("status") == "success":
                        try:
                            v_req = urllib.request.Request(
                                f"{API_BASE}/api/v1/ext/jobs/{job_id}/video-url",
                                headers={
                                    "Authorization": f"Bearer {API_KEY}",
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
                self.send_json(e.code, {"success": False, "error": e.read().decode("utf-8")})
            except Exception as e:
                self.send_json(500, {"success": False, "error": str(e)})
            return

        # API: Tải video MP4 trực tiếp về máy (Đảm bảo điện thoại iPhone/Android tải file MP4 thật, không ra file web)
        if path == "/api/download-video":
            from urllib.parse import urlparse, parse_qs
            query = parse_qs(urlparse(self.path).query)
            target_url = query.get("url", [None])[0]
            if not target_url:
                self.send_json(400, {"error": "Thiếu link video để tải!"})
                return
            try:
                req = urllib.request.Request(target_url, headers={"User-Agent": "Mozilla/5.0"})
                with urllib.request.urlopen(req, timeout=60) as res:
                    self.send_response(200)
                    self.send_header("Content-Type", "video/mp4")
                    self.send_header("Content-Disposition", 'attachment; filename="kling_video.mp4"')
                    cl = res.headers.get("Content-Length")
                    if cl:
                        self.send_header("Content-Length", cl)
                    self.send_header("Access-Control-Allow-Origin", "*")
                    self.end_headers()
                    while True:
                        chunk = res.read(65536)
                        if not chunk:
                            break
                        self.wfile.write(chunk)
            except Exception as e:
                self.send_json(500, {"error": str(e)})
            return

        super().do_GET()

    def do_POST(self):
        global GROK_RR_INDEX, MUSE_10S_RR_INDEX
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

                def check_one(k_row):
                    kid = k_row["id"]
                    kval = (k_row.get("api_key") or "").strip()
                    k_status = k_row.get("status") or "active"
                    try:
                        cli = SangTaoMuseClient(kval)
                        bal = cli.get_balance()
                        # Muse Video tối thiểu 6s tốn 2.4 credits -> dưới 2.4 credits không tạo được video nào nữa -> tự xoá luôn
                        if bal < MUSE_MIN_KEY_CREDITS:
                            db.delete_grok_key(kid)
                            return ("removed", 0.0)
                        bal_txt = str(int(bal)) if float(bal).is_integer() else f"{bal:.1f}"
                        db.mark_grok_key_status(kid, k_status, f"Còn {bal_txt} credits")
                        return ("ok", bal)
                    except Exception as chk_err:
                        # Chỉ xoá khi chắc chắn key sai/bị thu hồi (401). Lỗi mạng / timeout / 429 / 5xx tuyệt đối giữ nguyên key!
                        if is_sangtao_key_dead_error(chk_err):
                            db.delete_grok_key(kid)
                            return ("removed", 0.0)
                        return ("skip", 0.0)

                if all_keys:
                    with ThreadPoolExecutor(max_workers=10) as ex:
                        for st, cr in ex.map(check_one, all_keys):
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

                    candidates = db.get_active_muse_10s_keys() + db.get_active_grok_keys()
                    for k in candidates:
                        try:
                            cli = SangTaoMuseClient(k["api_key"])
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

                # Định tuyến 2 kho API:
                # - Khách chọn 10s: ưu tiên dùng kho API Miễn Phí (chỉ 10s) trước, hết/bận mới tự chuyển sang kho Trả Phí
                # - Khách chọn 20s / 30s: CHỈ dùng kho API Trả Phí (không bao giờ đụng vào kho Miễn Phí 10s)
                with GROK_RR_LOCK:
                    if free_10s_keys:
                        idx10 = MUSE_10S_RR_INDEX % len(free_10s_keys)
                        MUSE_10S_RR_INDEX += 1
                        rot_free_10s = free_10s_keys[idx10:] + free_10s_keys[:idx10]
                    else:
                        rot_free_10s = []
                    if paid_keys:
                        idx_paid = GROK_RR_INDEX % len(paid_keys)
                        GROK_RR_INDEX += 1
                        rot_paid = paid_keys[idx_paid:] + paid_keys[:idx_paid]
                    else:
                        rot_paid = []

                if muse_duration <= 10:
                    candidates = rot_free_10s + rot_paid
                    if not candidates:
                        auto_hide_grok_if_empty()
                        self.send_json(503, {
                            "success": False,
                            "error": "Kho máy chủ Muse Video tạm thời hết key khả dụng (hệ thống đã tự ẩn). Vui lòng dùng Ảnh Sang Video hoặc Motion Control!"
                        })
                        return
                else:
                    candidates = rot_paid
                    if not candidates:
                        if not free_10s_keys:
                            auto_hide_grok_if_empty()
                            self.send_json(503, {
                                "success": False,
                                "error": "Kho máy chủ Muse Video tạm thời hết key khả dụng (hệ thống đã tự ẩn). Vui lòng dùng Ảnh Sang Video hoặc Motion Control!"
                            })
                        else:
                            self.send_json(503, {
                                "success": False,
                                "error": f"Kho API Trả phí (dùng cho video trên 10s) đang tạm hết key. Quý khách vui lòng chọn từ 6s–10s (vẫn hoạt động bình thường) hoặc dùng Ảnh Sang Video!"
                            })
                        return

                new_balance = db.adjust_user_balance(user["id"], -cost)

                last_err = "Không thể tạo Muse Video lúc này"
                for k in candidates:
                    k_status = k.get("status") or "active"
                    try:
                        cli = SangTaoMuseClient(k["api_key"])
                        bal = cli.get_balance()
                        if bal < min_credits:
                            if bal < MUSE_MIN_KEY_CREDITS:
                                db.delete_grok_key(k["id"])
                            else:
                                bal_txt = str(int(bal)) if float(bal).is_integer() else f"{bal:.1f}"
                                db.mark_grok_key_status(k["id"], k_status, f"Còn {bal_txt} credits")
                            last_err = f"Key chỉ còn {bal} credits -> đang tự chuyển sang key kế tiếp"
                            continue

                        gen_res = cli.generate_muse_video(
                            prompt=muse_prompt,
                            duration=muse_duration,
                            aspect_ratio=aspect_ratio,
                            reference_images=image_urls if image_urls else None,
                        )
                        job_id = str(gen_res.get("jobId") or gen_res.get("job_id") or "").strip()
                        if not job_id:
                            raise RuntimeError(f"Không nhận được mã tác vụ từ Muse: {gen_res}")

                        est_left = max(0.0, round(bal - min_credits, 1))
                        left_txt = str(int(est_left)) if float(est_left).is_integer() else f"{est_left:.1f}"
                        db.mark_grok_key_status(k["id"], k_status, f"Còn ~{left_txt} credits")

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
                        if is_sangtao_key_dead_error(err_s):
                            db.delete_grok_key(k["id"])
                            last_err = f"Key không hợp lệ (đã tự xoá): {err_s}"
                            continue
                        if any(w in low for w in ("insufficient", "credit", "balance", "402")):
                            # Kiểm tra lại số dư thật trước khi xoá — chỉ xoá khi chắc chắn dưới 2.4 credits!
                            try:
                                real_bal = cli.get_balance()
                                if real_bal < MUSE_MIN_KEY_CREDITS:
                                    db.delete_grok_key(k["id"])
                                else:
                                    bal_txt = str(int(real_bal)) if float(real_bal).is_integer() else f"{real_bal:.1f}"
                                    db.mark_grok_key_status(k["id"], k_status, f"Còn {bal_txt} credits")
                            except Exception:
                                pass
                            last_err = f"Key không đủ credit cho lượt này -> đang thử key kế tiếp"
                            continue
                        if any(w in low for w in ("agent_queue_full", "429", "quota", "timeout", "502", "503", "504", "403", "lỗi kết nối")):
                            # Lỗi tạm thời / bận hàng đợi -> KHÔNG xoá key, chỉ xoay sang key kế tiếp
                            last_err = f"Key đang bận hoặc lỗi tạm thời -> thử key kế tiếp"
                            continue
                        last_err = err_s
                        break

                auto_hide_grok_if_empty()
                db.adjust_user_balance(user["id"], cost)
                self.send_json(500, {"success": False, "error": str(last_err)})
            except Exception as e:
                self.send_json(500, {"success": False, "error": str(e)})
            return

        # API GROK: Tải ảnh lên CinAI.tv MCP (hoặc host dự phòng) cho Grok Video (/api/grok/upload-image)
        if path == "/api/grok/upload-image":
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

                    # Ưu tiên upload trực tiếp qua CinAI.tv MCP upload_file
                    candidates = db.get_active_grok_keys()
                    for k in candidates:
                        try:
                            cli = CinaiTvMcpClient(k["api_key"])
                            uploaded_url = cli.upload_file(filename, part_ct, file_bytes)
                            if uploaded_url:
                                break
                        except Exception as up_err:
                            if is_cinai_key_exhausted_error(up_err):
                                db.delete_grok_key(k["id"])
                                continue
                            break

                    # Fallback host trung gian nếu kho key đang trống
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

        # API GROK: Tạo video Grok qua CinAI.tv MCP (6s=300đ, cố định 720p, tự xoá key hết credit)
        if path == "/api/grok/create-video":
            user = self.get_authenticated_user()
            if not user:
                self.send_json(401, {"success": False, "error": "AUTH_REQUIRED", "message": "Vui lòng đăng nhập hoặc tạo tài khoản trước khi tạo video!"})
                return
            body = self.rfile.read(content_length)
            try:
                req_data = json.loads(body.decode("utf-8"))
                prompt = (req_data.get("prompt") or "").strip()
                image_url = (req_data.get("imageUrl") or "").strip()
                aspect_ratio = str(req_data.get("aspectRatio") or "9:16").strip()
                if aspect_ratio not in ("9:16", "2:3", "1:1", "3:2", "16:9"):
                    aspect_ratio = "9:16"
                # CinAI.tv Free plan cố định 6 giây (~30 credits)
                grok_duration = 6

                if not image_url and not prompt:
                    self.send_json(400, {"success": False, "error": "Vui lòng chọn ảnh hoặc nhập mô tả (Prompt) cho Grok Video!"})
                    return
                if not prompt:
                    prompt = "Chuyển động tự nhiên, mượt mà, sắc nét"

                cost = GROK_PRICE_6S
                if user["balance"] < cost:
                    self.send_json(402, {
                        "success": False,
                        "error": "INSUFFICIENT_BALANCE",
                        "message": f"Số dư của bạn không đủ ({user['balance']} đ). Lượt Grok Video {grok_duration}s cần {cost} đ. Vui lòng nạp thêm tiền!"
                    })
                    return

                candidates = db.get_active_grok_keys()
                if not candidates:
                    auto_hide_grok_if_empty()
                    self.send_json(503, {
                        "success": False,
                        "error": "Kho máy chủ Grok Video tạm thời hết key khả dụng (hệ thống đã tự ẩn tab Grok). Vui lòng dùng Ảnh Sang Video hoặc Motion Control!"
                    })
                    return

                # Xoay vòng (Round-Robin) qua tất cả key trong kho để mỗi video chạy 1 key riêng biệt,
                # tránh dồn nhiều video vào chung 1 key gây lỗi parallel limit (chờ quá 12 phút) trên cinai.tv!
                with GROK_RR_LOCK:
                    start_idx = GROK_RR_INDEX % len(candidates)
                    GROK_RR_INDEX += 1
                candidates = candidates[start_idx:] + candidates[:start_idx]

                # Trừ tiền khách trước
                new_balance = db.adjust_user_balance(user["id"], -cost)
                # Giá thực tế trên cinai.tv: Grok 6s = ~30 credits
                min_credits_needed = 30

                last_err = "Không thể tạo Grok Video lúc này"
                for k in candidates:
                    try:
                        cli = CinaiTvMcpClient(k["api_key"])
                        # Lớp 1: Kiểm tra số dư key trước khi gửi lệnh
                        info = cli.whoami()
                        bal = extract_cinai_tv_credits(info)
                        if bal is not None and bal < min_credits_needed:
                            # Dưới 30 credits không đủ tạo video 6s -> tự xoá hẳn key khỏi kho
                            db.delete_grok_key(k["id"])
                            last_err = f"Key chỉ còn {bal} credits -> đang tự chuyển sang key kế tiếp"
                            continue

                        gen_res = cli.generate_grok_video(
                            prompt=prompt,
                            duration=str(grok_duration),
                            aspect_ratio=aspect_ratio,
                            image_urls=[image_url] if image_url else None,
                        )
                        job_id = str(gen_res.get("job_id") or gen_res.get("id") or "").strip()
                        if not job_id:
                            raise RuntimeError(f"Không nhận được mã tác vụ từ Grok: {gen_res}")

                        # Lớp 2: Đợi 5 giây kiểm tra estimate_cost từ cinai.tv — nếu thiếu credit thì tự xoá & xoay ngay sang key khác!
                        time.sleep(5)
                        try:
                            st_check = cli.get_job(job_id)
                            cst = str(st_check.get("status") or st_check.get("state") or "").lower()
                            if cst in ("failed", "error", "canceled", "cancelled"):
                                err_msg = str(st_check.get("error") or st_check.get("message") or st_check)
                                if is_cinai_key_exhausted_error(err_msg) or "estimate_cost" in err_msg.lower():
                                    db.delete_grok_key(k["id"])
                                    last_err = f"Key không đủ credit ({err_msg}) -> đã tự xoay key"
                                    continue
                                raise RuntimeError(err_msg)
                        except RuntimeError:
                            raise
                        except Exception:
                            pass

                        # Cập nhật số dư còn lại vào ghi chú key
                        if bal is not None:
                            est_left = max(0, int(bal - min_credits_needed))
                            db.mark_grok_key_status(k["id"], "active", f"Còn ~{est_left} credits")

                        db.add_grok_video(user["id"], job_id, f"[Grok {grok_duration}s] {prompt}", cost, k["api_key"])
                        self.send_json(200, {
                            "success": True,
                            "callId": job_id,
                            "remainingBalance": new_balance,
                        })
                        return
                    except Exception as api_err:
                        err_s = str(api_err)
                        if is_cinai_key_exhausted_error(err_s) or "estimate_cost" in err_s.lower():
                            # Tự động XOÁ hẳn key hết credit / lỗi khỏi kho Supabase và xoay ngay sang key kế tiếp
                            db.delete_grok_key(k["id"])
                            last_err = f"Key hết credit/lỗi (đã tự xoá): {err_s}"
                            continue
                        last_err = err_s
                        break

                # Hoàn tiền ngay nếu không tạo được video + tự ẩn tab Grok nếu đã hết sạch key active
                auto_hide_grok_if_empty()
                db.adjust_user_balance(user["id"], cost)
                self.send_json(500, {"success": False, "error": str(last_err)})
            except Exception as e:
                self.send_json(500, {"success": False, "error": str(e)})
            return

        # API VEO 3.1 LITE: Tạo video Veo 3.1 Lite qua CinAI.tv MCP (6s có tiếng · 300đ · dùng chung kho Key cinai_sk_...)
        if path == "/api/veo/create-video":
            user = self.get_authenticated_user()
            if not user:
                self.send_json(401, {"success": False, "error": "AUTH_REQUIRED", "message": "Vui lòng đăng nhập hoặc tạo tài khoản trước khi tạo video!"})
                return
            body = self.rfile.read(content_length)
            try:
                req_data = json.loads(body.decode("utf-8"))
                prompt = (req_data.get("prompt") or "").strip()
                image_urls = [u.strip() for u in (req_data.get("imageUrls") or []) if isinstance(u, str) and u.strip()][:1]
                aspect_ratio = req_data.get("aspectRatio") or "9:16"
                if aspect_ratio not in ("16:9", "9:16"):
                    aspect_ratio = "9:16"

                if not prompt:
                    if image_urls:
                        prompt = "Chuyển động tự nhiên, sống động, có âm thanh chân thực"
                    else:
                        self.send_json(400, {"success": False, "error": "Vui lòng nhập mô tả video (Prompt) hoặc tải lên ảnh đầu vào cho Veo 3.1 Lite!"})
                        return

                cost = VEO_PRICE_6S
                if user["balance"] < cost:
                    self.send_json(402, {
                        "success": False,
                        "error": "INSUFFICIENT_BALANCE",
                        "message": f"Số dư của bạn không đủ ({user['balance']} đ). Lượt Veo 3.1 Lite (6s có tiếng) cần {cost} đ. Vui lòng nạp thêm tiền!"
                    })
                    return

                candidates = db.get_active_grok_keys()
                if not candidates:
                    auto_hide_grok_if_empty()
                    self.send_json(503, {
                        "success": False,
                        "error": "Kho máy chủ Veo 3.1 Lite / Grok tạm thời hết key khả dụng (hệ thống đã tự ẩn). Vui lòng dùng Ảnh Sang Video hoặc Motion Control!"
                    })
                    return

                # Xoay vòng (Round-Robin) qua tất cả key trong kho
                with GROK_RR_LOCK:
                    start_idx = GROK_RR_INDEX % len(candidates)
                    GROK_RR_INDEX += 1
                candidates = candidates[start_idx:] + candidates[:start_idx]

                # Trừ tiền khách trước
                new_balance = db.adjust_user_balance(user["id"], -cost)
                min_credits_needed = 20

                last_err = "Không thể tạo video Veo 3.1 Lite lúc này"
                for k in candidates:
                    try:
                        cli = CinaiTvMcpClient(k["api_key"])
                        info = cli.whoami()
                        bal = extract_cinai_tv_credits(info)
                        if bal is not None and bal < min_credits_needed:
                            db.delete_grok_key(k["id"])
                            last_err = f"Key chỉ còn {bal} credits -> đang tự chuyển sang key kế tiếp"
                            continue

                        gen_res = cli.generate_veo_lite_video(
                            prompt=prompt,
                            aspect_ratio=aspect_ratio,
                            image_urls=image_urls if image_urls else None,
                        )
                        job_id = str(gen_res.get("job_id") or gen_res.get("id") or "").strip()
                        if not job_id:
                            raise RuntimeError(f"Không nhận được mã tác vụ từ Veo 3.1 Lite: {gen_res}")

                        # Đợi 5 giây xác nhận estimate_cost từ cinai.tv
                        time.sleep(5)
                        try:
                            st_check = cli.get_job(job_id)
                            cst = str(st_check.get("status") or st_check.get("state") or "").lower()
                            if cst in ("failed", "error", "canceled", "cancelled"):
                                err_msg = str(st_check.get("error") or st_check.get("message") or st_check)
                                if is_cinai_key_exhausted_error(err_msg) or "estimate_cost" in err_msg.lower():
                                    db.delete_grok_key(k["id"])
                                    last_err = f"Key không đủ credit ({err_msg}) -> đã tự xoay key"
                                    continue
                                raise RuntimeError(err_msg)
                        except RuntimeError:
                            raise
                        except Exception:
                            pass

                        if bal is not None:
                            est_left = max(0, int(bal - min_credits_needed))
                            db.mark_grok_key_status(k["id"], "active", f"Còn ~{est_left} credits")

                        db.add_grok_video(user["id"], job_id, f"[Veo 3.1 Lite 6s] {prompt}", cost, k["api_key"])
                        self.send_json(200, {
                            "success": True,
                            "callId": job_id,
                            "remainingBalance": new_balance,
                        })
                        return
                    except Exception as api_err:
                        err_s = str(api_err)
                        if is_cinai_key_exhausted_error(err_s) or "estimate_cost" in err_s.lower():
                            db.delete_grok_key(k["id"])
                            last_err = f"Key hết credit/lỗi (đã tự xoá): {err_s}"
                            continue
                        last_err = err_s
                        break

                auto_hide_grok_if_empty()
                db.adjust_user_balance(user["id"], cost)
                self.send_json(500, {"success": False, "error": str(last_err)})
            except Exception as e:
                self.send_json(500, {"success": False, "error": str(e)})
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

                # Gọi API Klinggiare
                req = urllib.request.Request(
                    f"{API_BASE}/api/v1/ext/batches",
                    data=json.dumps(batch_payload).encode("utf-8"),
                    headers={
                        "Authorization": f"Bearer {API_KEY}",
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
                self.send_json(e.code, {"success": False, "error": e.read().decode("utf-8")})
            except Exception as e:
                self.send_json(500, {"success": False, "error": str(e)})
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
                req1 = urllib.request.Request(
                    f"{API_BASE}/api/v1/ext/batches/uploads/init",
                    data=json.dumps(init_payload).encode("utf-8"),
                    headers={"Authorization": f"Bearer {API_KEY}", "Content-Type": "application/json", "User-Agent": "Mozilla/5.0"}
                )
                with urllib.request.urlopen(req1, timeout=30) as res1:
                    init_data = json.loads(res1.read().decode("utf-8"))
                    item = init_data["items"][0]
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
                req3 = urllib.request.Request(
                    f"{API_BASE}/api/v1/ext/batches/uploads/complete",
                    data=json.dumps(comp_payload).encode("utf-8"),
                    headers={"Authorization": f"Bearer {API_KEY}", "Content-Type": "application/json", "User-Agent": "Mozilla/5.0"}
                )
                with urllib.request.urlopen(req3, timeout=30) as res3:
                    upload_res = json.loads(res3.read().decode("utf-8"))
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
                    req1 = urllib.request.Request(
                        f"{API_BASE}/api/v1/ext/batches/uploads/init",
                        data=json.dumps(init_payload).encode("utf-8"),
                        headers={"Authorization": f"Bearer {API_KEY}", "Content-Type": "application/json", "User-Agent": "Mozilla/5.0"}
                    )
                    with urllib.request.urlopen(req1, timeout=30) as res1:
                        init_data = json.loads(res1.read().decode("utf-8"))
                        item = init_data["items"][0]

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
                        headers={"Authorization": f"Bearer {API_KEY}", "Content-Type": "application/json", "User-Agent": "Mozilla/5.0"}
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
    with MultiThreadedHTTPServer(("", PORT), KlingHandler) as httpd:
        print(f"🚀 XENOECOM KLING AI WEB SERVER (MULTI-THREADED) DANG CHAY TAI:")
        print(f"👉 http://localhost:{PORT}")
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            print("\nDa dung server.")

if __name__ == "__main__":
    run()
