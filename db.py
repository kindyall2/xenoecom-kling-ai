"""
Database Layer for Kling AI Web - Xenoecom Studio
Hỗ trợ cả Supabase Cloud Database (Vĩnh Viễn) và SQLite (Local Fallback)
"""

import os
import sqlite3
import json
import time
import urllib.request
import urllib.error
from datetime import datetime, timezone, timedelta

SUPABASE_URL = os.environ.get("SUPABASE_URL", "https://zcydimrutzdajwcbcrzh.supabase.co")
SUPABASE_KEY = os.environ.get("SUPABASE_KEY", "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJpc3MiOiJzdXBhYmFzZSIsInJlZiI6InpjeWRpbXJ1dHpkYWp3Y2JjcnpoIiwicm9sZSI6InNlcnZpY2Vfcm9sZSIsImlhdCI6MTc5NDg0MjA0OCwiZXhwIjoyMTEwNDE4MDQ4fQ.Uv2Znb5Qef8KPMkR4iwF4398pofmzkvdnW5aj1llYss")

DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "users.db")

def is_supabase_enabled():
    return bool(SUPABASE_URL and SUPABASE_KEY)

def s_req(path, method="GET", data=None, extra_headers=None):
    headers = {
        "apikey": SUPABASE_KEY,
        "Authorization": f"Bearer {SUPABASE_KEY}",
        "Content-Type": "application/json"
    }
    if extra_headers:
        headers.update(extra_headers)
    body = json.dumps(data).encode("utf-8") if data is not None else None
    max_attempts = 3
    for attempt in range(max_attempts):
        req = urllib.request.Request(f"{SUPABASE_URL}/rest/v1/{path}", data=body, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=12) as res:
                content = res.read().decode("utf-8")
                return json.loads(content) if content else None
        except urllib.error.HTTPError as e:
            if e.code in (429, 500, 502, 503, 504) and attempt < max_attempts - 1:
                time.sleep(0.4 * (attempt + 1))
                continue
            raise
        except Exception:
            if method != "POST" and attempt < max_attempts - 1:
                time.sleep(0.4 * (attempt + 1))
                continue
            raise

def s_count(path):
    """Đếm chính xác tổng số dòng trên Supabase (không bị giới hạn 1000 dòng mặc định)."""
    headers = {
        "apikey": SUPABASE_KEY,
        "Authorization": f"Bearer {SUPABASE_KEY}",
        "Prefer": "count=exact",
        "Range": "0-0"
    }
    req = urllib.request.Request(f"{SUPABASE_URL}/rest/v1/{path}", headers=headers, method="HEAD")
    with urllib.request.urlopen(req, timeout=10) as res:
        cr = res.headers.get("Content-Range", "")
        if "/" in cr:
            total = cr.split("/")[-1]
            if total.isdigit():
                return int(total)
    return 0

def s_req_all(path, page_size=1000):
    """Lấy toàn bộ dòng từ Supabase bằng phân trang (vượt giới hạn 1000 dòng/lần)."""
    all_rows = []
    offset = 0
    while True:
        rows = s_req(path, extra_headers={"Range": f"{offset}-{offset + page_size - 1}"}) or []
        all_rows.extend(rows)
        if len(rows) < page_size:
            break
        offset += page_size
    return all_rows

def get_sqlite():
    conn = sqlite3.connect(DB_PATH)
    return conn

def init_db():
    conn = get_sqlite()
    c = conn.cursor()
    c.execute("""
    CREATE TABLE IF NOT EXISTS users (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        username TEXT UNIQUE NOT NULL,
        email TEXT UNIQUE NOT NULL,
        password_hash TEXT NOT NULL,
        balance INTEGER DEFAULT 0,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    )
    """)
    c.execute("""
    CREATE TABLE IF NOT EXISTS sessions (
        token TEXT PRIMARY KEY,
        user_id INTEGER NOT NULL,
        created_at INTEGER NOT NULL
    )
    """)
    c.execute("""
    CREATE TABLE IF NOT EXISTS user_videos (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER NOT NULL,
        job_id INTEGER,
        prompt TEXT,
        video_url TEXT,
        cost INTEGER,
        status TEXT,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    )
    """)
    conn.commit()
    conn.close()

# 1. Tìm user theo username hoặc email
def find_user_by_login(identifier):
    import urllib.parse
    identifier = identifier.strip()
    if is_supabase_enabled():
        enc = urllib.parse.quote(identifier, safe="")
        q = f"users?or=(username.ilike.{enc},email.ilike.{enc})&select=*"
        res = s_req(q)
        return res[0] if res else None
    
    conn = get_sqlite()
    c = conn.cursor()
    c.execute("SELECT id, username, email, password_hash, balance, created_at FROM users WHERE LOWER(username) = LOWER(?) OR LOWER(email) = LOWER(?)", (identifier, identifier))
    row = c.fetchone()
    conn.close()
    if row:
        return {"id": row[0], "username": row[1], "email": row[2], "password_hash": row[3], "balance": row[4], "created_at": row[5]}
    return None

# 2. Tạo user mới
def create_user(username, email, password_hash, initial_balance=0):
    username = username.strip()
    email = email.strip()
    if is_supabase_enabled():
        payload = {
            "username": username,
            "email": email,
            "password_hash": password_hash,
            "balance": initial_balance
        }
        res = s_req("users", method="POST", data=payload, extra_headers={"Prefer": "return=representation"})
        if res and len(res) > 0:
            return res[0]
        raise RuntimeError("Không thể tạo tài khoản trên hệ thống đám mây, vui lòng thử lại!")
    
    conn = get_sqlite()
    c = conn.cursor()
    c.execute("INSERT INTO users (username, email, password_hash, balance) VALUES (?, ?, ?, ?)",
              (username, email, password_hash, initial_balance))
    user_id = c.lastrowid
    conn.commit()
    conn.close()
    return {"id": user_id, "username": username, "email": email, "balance": initial_balance}

# 3. Quản lý Session
def create_session(token, user_id):
    if is_supabase_enabled():
        s_req("sessions", method="POST", data={"token": token, "user_id": user_id, "created_at": int(time.time())})
        return True
    
    conn = get_sqlite()
    c = conn.cursor()
    c.execute("INSERT INTO sessions (token, user_id, created_at) VALUES (?, ?, ?)", (token, user_id, int(time.time())))
    conn.commit()
    conn.close()
    return True

def get_user_by_session_token(token):
    if not token:
        return None
    token = token.strip()
    if is_supabase_enabled():
        try:
            q = f"sessions?token=eq.{token}&select=token,user_id,users(id,username,email,balance)"
            res = s_req(q)
            if res and len(res) > 0 and res[0].get("users"):
                u = res[0]["users"]
                return {"id": u["id"], "username": u["username"], "email": u["email"], "balance": u["balance"], "token": token}
            return None
        except Exception as e:
            print("[DB] Supabase get_user_by_session_token error:", e)
            return None
    
    conn = get_sqlite()
    c = conn.cursor()
    c.execute("SELECT users.id, users.username, users.email, users.balance FROM sessions JOIN users ON sessions.user_id = users.id WHERE sessions.token = ?", (token,))
    row = c.fetchone()
    conn.close()
    if row:
        return {"id": row[0], "username": row[1], "email": row[2], "balance": row[3], "token": token}
    return None

def delete_session(token):
    if is_supabase_enabled():
        try:
            s_req(f"sessions?token=eq.{token}", method="DELETE")
            return True
        except Exception as e:
            print("[DB] Supabase delete_session error:", e)
            return False
    conn = get_sqlite()
    c = conn.cursor()
    c.execute("DELETE FROM sessions WHERE token = ?", (token,))
    conn.commit()
    conn.close()
    return True

# 4. Quản lý số dư (Balance)
def adjust_user_balance(user_id, amount_diff):
    if is_supabase_enabled():
        u_res = s_req(f"users?id=eq.{user_id}&select=balance")
        if u_res and len(u_res) > 0:
            current_bal = int(u_res[0].get("balance", 0))
            new_bal = max(0, current_bal + amount_diff)
            up_res = s_req(f"users?id=eq.{user_id}", method="PATCH", data={"balance": new_bal}, extra_headers={"Prefer": "return=representation"})
            if up_res and len(up_res) > 0:
                return new_bal
        raise RuntimeError(f"Không tìm thấy tài khoản #{user_id} trên hệ thống đám mây!")

    conn = get_sqlite()
    c = conn.cursor()
    c.execute("UPDATE users SET balance = MAX(0, balance + ?) WHERE id = ?", (amount_diff, user_id))
    c.execute("SELECT balance FROM users WHERE id = ?", (user_id,))
    row = c.fetchone()
    conn.commit()
    conn.close()
    return row[0] if row else None

# 5. Lịch sử Video của người dùng
def add_user_video(user_id, job_id, prompt, cost, status="processing"):
    if is_supabase_enabled():
        payload = {
            "user_id": user_id,
            "job_id": job_id,
            "prompt": prompt,
            "cost": cost,
            "status": status
        }
        s_req("user_videos", method="POST", data=payload)
        return True
    
    conn = get_sqlite()
    c = conn.cursor()
    c.execute("INSERT INTO user_videos (user_id, job_id, prompt, cost, status) VALUES (?, ?, ?, ?, ?)",
              (user_id, job_id, prompt, cost, status))
    conn.commit()
    conn.close()
    return True

def update_video_url(job_id, video_url):
    if is_supabase_enabled():
        try:
            s_req(f"user_videos?job_id=eq.{job_id}", method="PATCH", data={"video_url": video_url, "status": "success"})
            return True
        except Exception as e:
            print("[DB] Supabase update_video_url error:", e)
            return False

    conn = get_sqlite()
    c = conn.cursor()
    c.execute("UPDATE user_videos SET video_url = ?, status = 'success' WHERE job_id = ?", (video_url, job_id))
    conn.commit()
    conn.close()
    return True

def update_video_failed(job_id):
    if is_supabase_enabled():
        try:
            s_req(f"user_videos?job_id=eq.{job_id}", method="PATCH", data={"status": "failed"})
            return True
        except Exception as e:
            print("[DB] Supabase update_video_failed error:", e)
            return False

    conn = get_sqlite()
    c = conn.cursor()
    c.execute("UPDATE user_videos SET status = 'failed' WHERE job_id = ?", (job_id,))
    conn.commit()
    conn.close()
    return True

def get_user_videos(user_id, limit=20):
    if is_supabase_enabled():
        try:
            q = f"user_videos?user_id=eq.{user_id}&order=id.desc&limit={limit}&select=job_id,prompt,video_url,cost,status,created_at,provider,external_id,used_key"
            rows = s_req(q)
            if rows is not None:
                return [{
                    "jobId": r.get("job_id"),
                    "prompt": r.get("prompt"),
                    "videoUrl": r.get("video_url"),
                    "cost": r.get("cost"),
                    "status": r.get("status"),
                    "time": r.get("created_at"),
                    "provider": r.get("provider") or "kling",
                    "externalId": r.get("external_id"),
                    "usedKey": r.get("used_key"),
                } for r in rows]
            return []
        except Exception as e:
            print("[DB] Supabase get_user_videos error:", e)
            return []

    conn = get_sqlite()
    c = conn.cursor()
    c.execute("SELECT job_id, prompt, video_url, cost, status, created_at FROM user_videos WHERE user_id = ? ORDER BY id DESC LIMIT ?", (user_id, limit))
    rows = c.fetchall()
    conn.close()
    return [{"jobId": r[0], "prompt": r[1], "videoUrl": r[2], "cost": r[3], "status": r[4], "time": r[5], "provider": "kling", "externalId": None, "usedKey": None} for r in rows]

# 5b. Grok Video (CinAI Minimax 15s 1080p) & Kho API Key (15 credits/key -> dùng 1 lần tự bỏ)
def mask_key(key):
    key = (key or "").strip()
    if len(key) <= 10:
        return "*" * len(key)
    return f"{key[:6]}...{key[-4:]}"

def add_grok_video(user_id, call_id, prompt, cost, used_key):
    if is_supabase_enabled():
        try:
            payload = {
                "user_id": user_id,
                "prompt": prompt,
                "cost": cost,
                "status": "processing",
                "provider": "grok",
                "external_id": str(call_id),
                "used_key": used_key,
            }
            s_req("user_videos", method="POST", data=payload)
            return True
        except Exception as e:
            print("[DB] Supabase add_grok_video error:", e)
    return False

def add_muse_video(user_id, job_id, prompt, cost, used_key):
    if is_supabase_enabled():
        try:
            payload = {
                "user_id": user_id,
                "prompt": prompt,
                "cost": cost,
                "status": "processing",
                "provider": "muse",
                "external_id": str(job_id),
                "used_key": used_key,
            }
            s_req("user_videos", method="POST", data=payload)
            return True
        except Exception as e:
            print("[DB] Supabase add_muse_video error:", e)
    return False

def get_grok_video_by_call_id(call_id):
    if is_supabase_enabled():
        try:
            import urllib.parse
            q = f"user_videos?external_id=eq.{urllib.parse.quote(str(call_id))}&select=id,user_id,prompt,video_url,cost,status,used_key&limit=1"
            rows = s_req(q)
            return rows[0] if rows else None
        except Exception as e:
            print("[DB] Supabase get_grok_video_by_call_id error:", e)
    return None

def update_grok_video_url(call_id, video_url):
    if is_supabase_enabled():
        try:
            import urllib.parse
            s_req(f"user_videos?external_id=eq.{urllib.parse.quote(str(call_id))}", method="PATCH", data={"video_url": video_url, "status": "success"})
            return True
        except Exception as e:
            print("[DB] Supabase update_grok_video_url error:", e)
    return False

def update_grok_video_failed(call_id):
    if is_supabase_enabled():
        try:
            import urllib.parse
            s_req(f"user_videos?external_id=eq.{urllib.parse.quote(str(call_id))}", method="PATCH", data={"status": "failed"})
            return True
        except Exception as e:
            print("[DB] Supabase update_grok_video_failed error:", e)
    return False

def replace_muse_video_job(old_call_id, new_call_id, new_used_key):
    """Chuyển tiếp cùng 1 đơn video sang job mới (SangTao.ai) khi Aimu.site lỗi timeout — không tạo dòng trùng, không trừ thêm tiền."""
    if is_supabase_enabled():
        try:
            import urllib.parse
            s_req(
                f"user_videos?external_id=eq.{urllib.parse.quote(str(old_call_id))}",
                method="PATCH",
                data={"external_id": str(new_call_id), "used_key": str(new_used_key), "status": "processing"},
            )
            return True
        except Exception as e:
            print("[DB] Supabase replace_muse_video_job error:", e)
    return False

def get_grok_keys_summary():
    if is_supabase_enabled():
        try:
            rows = s_req("grok_api_keys?status=not.in.(config,gift_active,gift_used)&select=id,api_key,status,note,created_at&order=id.asc") or []
            active_count = sum(1 for r in rows if r.get("status") == "active")
            free_10s_count = sum(1 for r in rows if r.get("status") == "active_10s")
            used_count = sum(1 for r in rows if r.get("status") not in ("active", "active_10s"))
            paid_keys = []
            free_10s_keys = []
            for r in rows:
                st = r.get("status", "active")
                item = {
                    "id": r["id"],
                    "maskedKey": mask_key(r.get("api_key", "")),
                    "status": st,
                    "tier": "free_10s" if st == "active_10s" else "paid",
                    "note": r.get("note", ""),
                    "created_at": r.get("created_at", ""),
                }
                if st == "active_10s":
                    free_10s_keys.append(item)
                else:
                    paid_keys.append(item)
            return {
                "activeCount": active_count,
                "free10sActiveCount": free_10s_count,
                "totalActiveCount": active_count + free_10s_count,
                "usedCount": used_count,
                "totalCount": len(rows),
                "keys": paid_keys,
                "free10sKeys": free_10s_keys,
            }
        except Exception as e:
            print("[DB] Supabase get_grok_keys_summary error:", e)
    return {
        "activeCount": 0,
        "free10sActiveCount": 0,
        "totalActiveCount": 0,
        "usedCount": 0,
        "totalCount": 0,
        "keys": [],
        "free10sKeys": [],
    }

def add_grok_keys(raw_keys, tier="paid"):
    added = 0
    is_free_10s = (tier == "free_10s")
    target_status = "active_10s" if is_free_10s else "active"
    if is_supabase_enabled():
        existing = s_req("grok_api_keys?select=api_key") or []
        exist_set = set(r.get("api_key", "").strip() for r in existing)
        to_insert = []
        seen = set()
        for k in raw_keys:
            k = k.strip()
            if len(k) < 8 or k in exist_set or k in seen:
                continue
            seen.add(k)
            prov = "Aimu.site" if k.startswith("sk-rs-") else "SangTao.ai"
            target_note = (
                f"Miễn phí · Chỉ 10s ({prov})"
                if is_free_10s
                else f"Trả phí · 10s/20s/30s ({prov})"
            )
            to_insert.append({"api_key": k, "status": target_status, "note": target_note})
        if to_insert:
            try:
                s_req("grok_api_keys", method="POST", data=to_insert)
                added = len(to_insert)
            except Exception as e:
                print("[DB] Supabase add_grok_keys error:", e)
    return added

def get_active_grok_keys():
    if is_supabase_enabled():
        try:
            return s_req("grok_api_keys?status=eq.active&select=id,api_key,status&order=id.asc") or []
        except Exception as e:
            print("[DB] Supabase get_active_grok_keys error:", e)
    return []

def get_active_muse_10s_keys():
    if is_supabase_enabled():
        try:
            return s_req("grok_api_keys?status=eq.active_10s&select=id,api_key,status&order=id.asc") or []
        except Exception as e:
            print("[DB] Supabase get_active_muse_10s_keys error:", e)
    return []

def mark_grok_key_status(key_id, status, note=""):
    if is_supabase_enabled():
        try:
            s_req(f"grok_api_keys?id=eq.{key_id}", method="PATCH", data={"status": status, "note": note})
            return True
        except Exception as e:
            print("[DB] Supabase mark_grok_key_status error:", e)
    return False

def delete_grok_key(key_id):
    if is_supabase_enabled():
        try:
            s_req(f"grok_api_keys?id=eq.{key_id}", method="DELETE")
            return True
        except Exception as e:
            print("[DB] Supabase delete_grok_key error:", e)
    return False

def clear_used_grok_keys():
    if is_supabase_enabled():
        try:
            s_req("grok_api_keys?status=in.(used,invalid)", method="DELETE")
            return True
        except Exception as e:
            print("[DB] Supabase clear_used_grok_keys error:", e)
    return False

# 5c. Cấu hình giao diện Web (Tab mặc định, Bật/Tắt Muse Video & Thông báo Admin — lưu vĩnh viễn trên Supabase)
def get_site_config():
    cfg = {
        "defaultTab": "image",
        "showMuse": True,
        "showKling": True,
        "announcementText": "",
        "announcementBtnText": "Tạo ngay Muse",
        "announcementBtnTab": "muse",
        "announcementId": "",
    }
    if is_supabase_enabled():
        try:
            rows = s_req("grok_api_keys?api_key=eq.__SITE_CONFIG__&select=id,note&limit=1") or []
            if rows and rows[0].get("note"):
                saved = json.loads(rows[0]["note"])
                if saved.get("defaultTab") in ("image", "muse", "motion"):
                    cfg["defaultTab"] = saved["defaultTab"]
                if "showMuse" in saved:
                    cfg["showMuse"] = bool(saved["showMuse"])
                if "showKling" in saved:
                    cfg["showKling"] = bool(saved["showKling"])
                if "announcementText" in saved:
                    cfg["announcementText"] = str(saved.get("announcementText") or "")
                if "announcementBtnText" in saved:
                    cfg["announcementBtnText"] = str(saved.get("announcementBtnText") or "")
                if saved.get("announcementBtnTab") in ("muse", "image", "motion", ""):
                    cfg["announcementBtnTab"] = saved["announcementBtnTab"]
                if "announcementId" in saved:
                    cfg["announcementId"] = str(saved.get("announcementId") or "")
        except Exception as e:
            print("[DB] Supabase get_site_config error:", e)
    if not cfg["showMuse"] and cfg["defaultTab"] == "muse" and cfg["showKling"]:
        cfg["defaultTab"] = "image"
    if not cfg["showKling"] and cfg["defaultTab"] in ("image", "motion") and cfg["showMuse"]:
        cfg["defaultTab"] = "muse"
    return cfg

def save_site_config(default_tab=None, show_muse=None, show_kling=None, announcement_text=None, announcement_btn_text=None, announcement_btn_tab=None):
    cfg = get_site_config()
    if default_tab is not None:
        cfg["defaultTab"] = default_tab if default_tab in ("image", "muse", "motion") else "image"
    if show_muse is not None:
        cfg["showMuse"] = bool(show_muse)
    if show_kling is not None:
        cfg["showKling"] = bool(show_kling)
    if not cfg["showMuse"] and cfg["defaultTab"] == "muse" and cfg["showKling"]:
        cfg["defaultTab"] = "image"
    if not cfg["showKling"] and cfg["defaultTab"] in ("image", "motion") and cfg["showMuse"]:
        cfg["defaultTab"] = "muse"
    if announcement_text is not None:
        new_txt = str(announcement_text).strip()
        if new_txt != cfg.get("announcementText"):
            cfg["announcementId"] = str(int(time.time())) if new_txt else ""
        cfg["announcementText"] = new_txt
    if announcement_btn_text is not None:
        cfg["announcementBtnText"] = str(announcement_btn_text).strip()
    if announcement_btn_tab is not None:
        cfg["announcementBtnTab"] = announcement_btn_tab if announcement_btn_tab in ("muse", "image", "motion", "") else "muse"

    if is_supabase_enabled():
        try:
            rows = s_req("grok_api_keys?api_key=eq.__SITE_CONFIG__&select=id&limit=1") or []
            note_str = json.dumps(cfg, ensure_ascii=False)
            if rows:
                s_req(f"grok_api_keys?id=eq.{rows[0]['id']}", method="PATCH", data={"status": "config", "note": note_str})
            else:
                s_req("grok_api_keys", method="POST", data={"api_key": "__SITE_CONFIG__", "status": "config", "note": note_str})
        except Exception as e:
            print("[DB] Supabase save_site_config error:", e)
    return cfg

# 5d. Hệ thống Mã Gift Code (Tặng tiền cho khách — lưu vĩnh viễn trên Supabase)
def list_gift_codes():
    if is_supabase_enabled():
        try:
            rows = s_req("grok_api_keys?status=in.(gift_active,gift_used)&select=id,api_key,status,note,created_at&order=id.desc") or []
            result = []
            for r in rows:
                try:
                    meta = json.loads(r.get("note") or "{}")
                except Exception:
                    meta = {}
                code = meta.get("code") or str(r.get("api_key", "")).replace("__GIFT__:", "")
                result.append({
                    "id": r["id"],
                    "code": code,
                    "amount": int(meta.get("amount") or 0),
                    "maxUses": int(meta.get("maxUses") or 1),
                    "usedCount": int(meta.get("usedCount") or 0),
                    "usedBy": meta.get("usedBy") or [],
                    "status": r.get("status", "gift_active"),
                    "created_at": r.get("created_at", ""),
                })
            return result
        except Exception as e:
            print("[DB] Supabase list_gift_codes error:", e)
    return []

def create_gift_codes(codes, amount, max_uses=1):
    created = []
    if is_supabase_enabled():
        existing = s_req("grok_api_keys?status=in.(gift_active,gift_used)&select=api_key") or []
        exist_set = set(r.get("api_key", "").upper() for r in existing)
        to_insert = []
        for raw_code in codes:
            c = str(raw_code or "").strip().upper()
            if len(c) < 3:
                continue
            key_str = f"__GIFT__:{c}"
            if key_str.upper() in exist_set:
                continue
            exist_set.add(key_str.upper())
            meta = {"code": c, "amount": int(amount), "maxUses": max(1, int(max_uses)), "usedCount": 0, "usedBy": []}
            to_insert.append({"api_key": key_str, "status": "gift_active", "note": json.dumps(meta, ensure_ascii=False)})
            created.append(c)
        if to_insert:
            try:
                s_req("grok_api_keys", method="POST", data=to_insert)
            except Exception as e:
                print("[DB] Supabase create_gift_codes error:", e)
                return []
    return created

def delete_gift_code(gift_id):
    return delete_grok_key(gift_id)

def redeem_gift_code(user_id, username, raw_code):
    import urllib.parse
    code = str(raw_code or "").strip().upper()
    if not code:
        return False, "Vui lòng nhập mã Gift Code!", 0, None
    if not is_supabase_enabled():
        return False, "Hệ thống chưa kết nối cơ sở dữ liệu đám mây!", 0, None
    try:
        key_str = f"__GIFT__:{code}"
        rows = s_req(f"grok_api_keys?api_key=eq.{urllib.parse.quote(key_str)}&select=id,status,note&limit=1") or []
        if not rows:
            return False, "Mã Gift Code không tồn tại hoặc đã bị xoá!", 0, None
        row = rows[0]
        try:
            meta = json.loads(row.get("note") or "{}")
        except Exception:
            meta = {}
        amount = int(meta.get("amount") or 0)
        max_uses = max(1, int(meta.get("maxUses") or 1))
        used_count = int(meta.get("usedCount") or 0)
        used_by = list(meta.get("usedBy") or [])
        if row.get("status") != "gift_active" or used_count >= max_uses:
            return False, "Mã Gift Code này đã được sử dụng hết lượt!", 0, None
        user_tag = f"{username} (#{user_id})"
        if any(str(u).endswith(f"(#{user_id})") or str(u) == username for u in used_by):
            return False, "Bạn đã sử dụng mã Gift Code này rồi!", 0, None
        if amount <= 0:
            return False, "Mã Gift Code không hợp lệ!", 0, None

        used_count += 1
        used_by.append(user_tag)
        meta["usedCount"] = used_count
        meta["usedBy"] = used_by
        new_status = "gift_used" if used_count >= max_uses else "gift_active"

        old_status = row.get("status")
        old_note = row.get("note") or "{}"
        patched = s_req(
            f"grok_api_keys?id=eq.{row['id']}&status=eq.gift_active",
            method="PATCH",
            data={"status": new_status, "note": json.dumps(meta, ensure_ascii=False)},
            extra_headers={"Prefer": "return=representation"},
        )
        if not patched or len(patched) == 0:
            return False, "Mã Gift Code này đã được sử dụng hết lượt!", 0, None
        try:
            new_bal = adjust_user_balance(user_id, amount)
        except Exception as bal_err:
            # Hoàn tác trạng thái gift code nếu cộng tiền thất bại để khách không mất mã!
            try:
                s_req(f"grok_api_keys?id=eq.{row['id']}", method="PATCH", data={"status": old_status, "note": old_note})
            except Exception:
                pass
            print("[DB] redeem_gift_code rollback:", bal_err)
            return False, "Hệ thống đang bận, chưa cộng được tiền. Mã Gift Code vẫn còn nguyên, vui lòng thử lại!", 0, None
        return True, f"Nhận thành công {amount:,} đ từ mã Gift Code {code}!".replace(",", "."), amount, new_bal
    except Exception as e:
        print("[DB] Supabase redeem_gift_code error:", e)
        return False, f"Lỗi hệ thống: {e}", 0, None

# 6. Các hàm dành cho Admin
def get_admin_stats():
    if is_supabase_enabled():
        try:
            users = s_req_all("users?select=id,balance")
            total_users = len(users)
            total_user_balance = sum(int(u.get("balance") or 0) for u in users)
            total_videos = s_count("user_videos?status=eq.success&select=id")
            return total_users, total_user_balance, total_videos
        except Exception as e:
            print("[DB] Supabase get_admin_stats error:", e)
            return 0, 0, 0

    conn = get_sqlite()
    c = conn.cursor()
    c.execute("SELECT COUNT(*), COALESCE(SUM(balance), 0) FROM users")
    total_users, total_user_balance = c.fetchone()
    c.execute("SELECT COUNT(*) FROM user_videos WHERE status = 'success'")
    total_videos = c.fetchone()[0]
    conn.close()
    return total_users, total_user_balance, total_videos

def get_admin_users():
    if is_supabase_enabled():
        try:
            users = s_req_all("users?select=id,username,email,balance,created_at&order=id.desc")
            vids = s_req_all("user_videos?status=eq.success&select=user_id")
            counts = {}
            for v in vids:
                uid = v.get("user_id")
                counts[uid] = counts.get(uid, 0) + 1
            for u in users:
                u["videoCount"] = counts.get(u["id"], 0)
            return users
        except Exception as e:
            print("[DB] Supabase get_admin_users error:", e)
            return []

    conn = get_sqlite()
    c = conn.cursor()
    c.execute("""
        SELECT u.id, u.username, u.email, u.balance, u.created_at, COUNT(v.id) as video_count
        FROM users u
        LEFT JOIN user_videos v ON u.id = v.user_id AND v.status = 'success'
        GROUP BY u.id
        ORDER BY u.id DESC
    """)
    rows = c.fetchall()
    conn.close()
    return [
        {"id": r[0], "username": r[1], "email": r[2], "balance": r[3], "created_at": r[4], "videoCount": r[5]}
        for r in rows
    ]

def get_admin_videos(limit=40):
    if is_supabase_enabled():
        try:
            q = f"user_videos?select=prompt,video_url,cost,created_at,users(username)&video_url=not.is.null&order=id.desc&limit={limit}"
            vids = s_req(q) or []
            result = []
            for v in vids:
                username = v.get("users", {}).get("username") if isinstance(v.get("users"), dict) else "Khách"
                result.append({
                    "username": username,
                    "prompt": v.get("prompt"),
                    "videoUrl": v.get("video_url"),
                    "cost": v.get("cost"),
                    "time": v.get("created_at")
                })
            return result
        except Exception as e:
            print("[DB] Supabase get_admin_videos error:", e)
            return []

    conn = get_sqlite()
    c = conn.cursor()
    c.execute("""
        SELECT u.username, v.prompt, v.video_url, v.cost, v.created_at
        FROM user_videos v
        JOIN users u ON v.user_id = u.id
        WHERE v.video_url IS NOT NULL AND v.video_url != ''
        ORDER BY v.id DESC LIMIT ?
    """, (limit,))
    rows = c.fetchall()
    conn.close()
    return [{"username": r[0], "prompt": r[1], "videoUrl": r[2], "cost": r[3], "time": r[4]} for r in rows]

def _parse_vn_day(created_at_str):
    if not created_at_str:
        return None
    s = str(created_at_str).strip().replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        dt_vn = dt.astimezone(timezone(timedelta(hours=7)))
        return dt_vn.strftime("%Y-%m-%d")
    except Exception:
        return s[:10] if len(s) >= 10 else None

def get_admin_daily_report():
    vn_tz = timezone(timedelta(hours=7))
    now_vn = datetime.now(vn_tz)
    today_str = now_vn.strftime("%Y-%m-%d")
    yesterday_str = (now_vn - timedelta(days=1)).strftime("%Y-%m-%d")

    rows = []
    if is_supabase_enabled():
        try:
            rows = s_req_all("user_videos?select=cost,status,provider,created_at&order=id.desc")
        except Exception as e:
            print("[DB] Supabase get_admin_daily_report error:", e)
    else:
        conn = get_sqlite()
        c = conn.cursor()
        c.execute("SELECT cost, status, created_at FROM user_videos ORDER BY id DESC")
        rows = [{"cost": r[0], "status": r[1], "provider": "kling", "created_at": r[2]} for r in c.fetchall()]
        conn.close()

    by_day = {}

    def ensure_day(d_key):
        if d_key not in by_day:
            by_day[d_key] = {
                "date": d_key,
                "successCount": 0,
                "failedCount": 0,
                "processingCount": 0,
                "revenue": 0,
                "apiCost": 0,
                "profit": 0,
                "isToday": (d_key == today_str),
                "isClosed": (d_key < today_str),
            }
        return by_day[d_key]

    ensure_day(today_str)
    ensure_day(yesterday_str)

    for r in rows:
        d_key = _parse_vn_day(r.get("created_at"))
        if not d_key:
            continue
        item = ensure_day(d_key)
        status = (r.get("status") or "").lower()
        cost = int(r.get("cost") or 0)
        provider = (r.get("provider") or "kling").lower()

        if status == "success":
            item["successCount"] += 1
            item["revenue"] += cost
            # Klinggiare gốc = 50% giá thu khách; Grok/Muse dùng kho key riêng = 0đ ví Klinggiare
            api_fee = 0 if provider in ("grok", "muse") else (cost // 2)
            item["apiCost"] += api_fee
            item["profit"] += (cost - api_fee)
        elif status == "failed":
            item["failedCount"] += 1
        else:
            item["processingCount"] += 1

    sorted_days = sorted(by_day.values(), key=lambda x: x["date"], reverse=True)
    total = {
        "successCount": sum(d["successCount"] for d in sorted_days),
        "failedCount": sum(d["failedCount"] for d in sorted_days),
        "processingCount": sum(d["processingCount"] for d in sorted_days),
        "revenue": sum(d["revenue"] for d in sorted_days),
        "apiCost": sum(d["apiCost"] for d in sorted_days),
        "profit": sum(d["profit"] for d in sorted_days),
    }

    return {
        "today": by_day[today_str],
        "yesterday": by_day[yesterday_str],
        "total": total,
        "days": sorted_days,
        "serverTimeVn": now_vn.strftime("%d/%m/%Y %H:%M"),
    }

init_db()
