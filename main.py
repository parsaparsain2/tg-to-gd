import os
import re
import gc
import json
import time
import hmac
import base64
import hashlib
import asyncio
import threading
import http.client
from urllib.parse import urlparse, parse_qs, urlencode, urlunparse, quote

import requests
import uvicorn
from fastapi import FastAPI
from pyrogram import Client, filters
from pyrogram.types import InlineKeyboardMarkup, InlineKeyboardButton, ReplyKeyboardMarkup
import urllib3

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

_raw_admins = os.environ.get("ADMIN_IDS") or os.environ.get("ADMIN_ID") or "7042880676"
ADMIN_IDS = {int(x.strip()) for x in _raw_admins.split(",") if x.strip().lstrip("-").isdigit()}
LINK_SECRET = os.environ.get("LINK_SECRET", "ParsaLinkSecret2026")

API_ID = int(os.environ["API_ID"])
API_HASH = os.environ["API_HASH"]
BOT_TOKEN = os.environ["BOT_TOKEN"]

CUSTOM_DOMAIN = os.environ.get("CUSTOM_DOMAIN", "").strip().rstrip("/")
_raw_folder = os.environ.get("DROPBOX_FOLDER", "").strip().strip("/")
CLOUD_FOLDER = f"/{_raw_folder}" if _raw_folder else ""

# =========================
# حساب‌های نوع ۲ (فضای کمتر - d1..d3)
# =========================
DEFAULT_APP_KEY = os.environ.get("DROPBOX_APP_KEY", "").strip()
DEFAULT_APP_SECRET = os.environ.get("DROPBOX_APP_SECRET", "").strip()

DBX_ACCOUNTS: dict[str, dict] = {}
for idx in ("1", "2", "3"):
    app_key = os.environ.get(f"DROPBOX_APP_KEY_{idx}", DEFAULT_APP_KEY).strip()
    app_secret = os.environ.get(f"DROPBOX_APP_SECRET_{idx}", DEFAULT_APP_SECRET).strip()
    refresh_token = os.environ.get(f"DROPBOX_REFRESH_TOKEN_{idx}", "").strip()
    if idx == "1" and not refresh_token:
        refresh_token = os.environ.get("DROPBOX_REFRESH_TOKEN", "").strip()
    if app_key and app_secret and refresh_token:
        DBX_ACCOUNTS[f"d{idx}"] = {
            "app_key": app_key,
            "app_secret": app_secret,
            "refresh_token": refresh_token,
            "lock": threading.Lock(),
            "access_token": None,
            "expires_at": 0.0,
        }

# =========================
# حساب‌های نوع ۱ (فضای بیشتر - k1..k2)
# =========================
KOOFR_ACCOUNTS: dict[str, dict] = {}
for idx in ("1", "2", "3", "4", "5"):
    email = os.environ.get(f"KOOFR_EMAIL_{idx}", "").strip()
    app_pass = os.environ.get(f"KOOFR_PASS_{idx}", "").strip()
    if idx == "1" and not email:
        email = os.environ.get("KOOFR_EMAIL", "").strip()
    if idx == "1" and not app_pass:
        app_pass = os.environ.get("KOOFR_PASS", "").strip()
    if email and app_pass:
        auth_b64 = base64.b64encode(f"{email}:{app_pass}".encode("utf-8")).decode("ascii")
        KOOFR_ACCOUNTS[f"k{idx}"] = {
            "email": email,
            "auth": f"Basic {auth_b64}",
            "mount_id": None,
            "lock": threading.Lock(),
        }

file_registry: dict[str, dict] = {}


def register_file(acc: str, file_id: str, name: str = "", size: int = 0) -> str:
    ref = hashlib.md5(f"{acc}:{file_id}".encode("utf-8")).hexdigest()[:12]
    if len(file_registry) > 800:
        file_registry.clear()
    file_registry[ref] = {"acc": acc, "id": file_id, "name": name, "size": size}
    return ref


# =========================
# توابع حساب‌های نوع ۲ (d1..d3)
# =========================
def get_dbx_token(acc: str, force_refresh: bool = False) -> str:
    cfg = DBX_ACCOUNTS[acc]
    with cfg["lock"]:
        now = time.time()
        if not force_refresh and cfg["access_token"] and now < cfg["expires_at"]:
            return cfg["access_token"]
        res = requests.post(
            "https://api.dropboxapi.com/oauth2/token",
            data={
                "grant_type": "refresh_token",
                "refresh_token": cfg["refresh_token"],
                "client_id": cfg["app_key"],
                "client_secret": cfg["app_secret"],
            },
            timeout=30,
        )
        if res.status_code != 200:
            raise Exception(f"خطای دسترسی به سرور ({res.status_code})")
        data = res.json()
        cfg["access_token"] = data["access_token"]
        cfg["expires_at"] = now + max(int(data.get("expires_in", 14400)) - 120, 60)
        return cfg["access_token"]


def dbx_rpc(acc: str, endpoint: str, payload: dict | None = None):
    url = f"https://api.dropboxapi.com/2/{endpoint}"
    res = None
    for attempt in range(2):
        token = get_dbx_token(acc, force_refresh=(attempt == 1))
        headers = {"Authorization": f"Bearer {token}"}
        if payload is not None:
            headers["Content-Type"] = "application/json"
            res = requests.post(url, headers=headers, json=payload, timeout=30)
        else:
            res = requests.post(url, headers=headers, timeout=30)
        if res.status_code == 401 and attempt == 0:
            continue
        return res
    return res


def set_url_param(url: str, key: str, value: str) -> str:
    parsed = urlparse(url)
    qs = parse_qs(parsed.query, keep_blank_values=True)
    qs.pop("dl", None)
    qs.pop("raw", None)
    qs[key] = [value]
    return urlunparse(parsed._replace(query=urlencode(qs, doseq=True)))


def dbx_shared_link(acc: str, file_id: str) -> str:
    res = dbx_rpc(acc, "sharing/create_shared_link_with_settings", {"path": file_id, "settings": {"requested_visibility": "public"}})
    if res.status_code == 200:
        return res.json()["url"]
    if res.status_code == 409:
        try:
            existing = res.json().get("error", {}).get("shared_link_already_exists", {}).get("metadata", {}).get("url")
            if existing:
                return existing
        except Exception:
            pass
        list_res = dbx_rpc(acc, "sharing/list_shared_links", {"path": file_id, "direct_only": True})
        if list_res.status_code == 200 and list_res.json().get("links"):
            return list_res.json()["links"][0]["url"]
    raise Exception("خطا در ساخت لینک پشتیبان")


def dbx_space(acc: str) -> tuple[int, int] | None:
    try:
        res = dbx_rpc(acc, "users/get_space_usage", None)
        if res.status_code == 200:
            d = res.json()
            return int(d.get("used", 0)), int(d.get("allocation", {}).get("allocated", 0))
    except Exception:
        pass
    return None


def dbx_list(acc: str) -> list[dict]:
    files = []
    res = dbx_rpc(acc, "files/list_folder", {"path": CLOUD_FOLDER, "recursive": False, "include_deleted": False})
    if res.status_code == 409 and "path/not_found" in res.text:
        return []
    if res.status_code != 200:
        return []
    data = res.json()
    for e in data.get("entries", []):
        if e.get(".tag") == "file":
            files.append({"acc": acc, "id": e["id"], "name": e["name"], "size": e.get("size", 0)})
    while data.get("has_more"):
        res = dbx_rpc(acc, "files/list_folder/continue", {"cursor": data["cursor"]})
        if res.status_code != 200:
            break
        data = res.json()
        for e in data.get("entries", []):
            if e.get(".tag") == "file":
                files.append({"acc": acc, "id": e["id"], "name": e["name"], "size": e.get("size", 0)})
    return files


def dbx_delete(acc: str, file_id: str):
    res = dbx_rpc(acc, "files/delete_v2", {"path": file_id})
    if res.status_code != 200:
        raise Exception(f"خطا در حذف فایل ({res.status_code})")


def pick_best_dbx(file_size: int) -> str:
    if not DBX_ACCOUNTS:
        raise Exception("هیچ سروری برای این فضای ابری تنظیم نشده است.")
    best_acc, best_free = None, -1
    for acc in sorted(DBX_ACCOUNTS.keys()):
        info = dbx_space(acc)
        if info:
            free = max(info[1] - info[0], 0)
            if free > best_free:
                best_free = free
                best_acc = acc
        elif best_acc is None:
            best_acc = acc
    if best_free >= 0 and best_free < file_size:
        raise Exception("فضای کافی در سرورهای این بخش باقی نمانده است.")
    return best_acc or sorted(DBX_ACCOUNTS.keys())[0]


# =========================
# توابع حساب‌های نوع ۱ (k1..k2)
# =========================
def koofr_get_primary_mount(acc: str) -> dict:
    cfg = KOOFR_ACCOUNTS[acc]
    res = requests.get("https://app.koofr.net/api/v2/mounts", headers={"Authorization": cfg["auth"]}, timeout=30)
    if res.status_code != 200:
        raise Exception(f"خطای اتصال به سرور ابری ({res.status_code})")
    raw = res.json()
    mounts = raw.get("mounts", raw) if isinstance(raw, dict) else raw
    primary = next((m for m in mounts if m.get("isPrimary")), mounts[0] if mounts else None)
    if not primary:
        raise Exception("فضای اصلی در این سرور یافت نشد.")
    cfg["mount_id"] = primary["id"]
    return primary


def koofr_mount_id(acc: str) -> str:
    cfg = KOOFR_ACCOUNTS[acc]
    with cfg["lock"]:
        if cfg["mount_id"]:
            return cfg["mount_id"]
        return koofr_get_primary_mount(acc)["id"]


def koofr_space(acc: str) -> tuple[int, int] | None:
    try:
        m = koofr_get_primary_mount(acc)
        total = int(m.get("spaceTotal", 0))
        used = int(m.get("spaceUsed", 0))
        if 0 < total < 10_000_000:  # در برخی نسخه‌ها بر حسب مگابایت برمی‌گردد
            total *= 1024 * 1024
            used *= 1024 * 1024
        return used, total
    except Exception:
        return None


def koofr_list(acc: str) -> list[dict]:
    mid = koofr_mount_id(acc)
    folder = CLOUD_FOLDER or "/"
    res = requests.get(
        f"https://app.koofr.net/api/v2/mounts/{mid}/files/list",
        params={"path": folder},
        headers={"Authorization": KOOFR_ACCOUNTS[acc]["auth"]},
        timeout=30,
    )
    if res.status_code != 200:
        return []
    raw = res.json()
    items = raw.get("files", raw) if isinstance(raw, dict) else raw
    prefix = "" if folder == "/" else folder.rstrip("/")
    out = []
    for f in items:
        if f.get("type") == "file":
            out.append({
                "acc": acc,
                "id": f"{prefix}/{f['name']}",
                "name": f["name"],
                "size": int(f.get("size", 0)),
            })
    return out


def koofr_delete(acc: str, file_path: str):
    mid = koofr_mount_id(acc)
    res = requests.delete(
        f"https://app.koofr.net/api/v2/mounts/{mid}/files/remove",
        params={"path": file_path},
        headers={"Authorization": KOOFR_ACCOUNTS[acc]["auth"]},
        timeout=30,
    )
    if res.status_code not in (200, 204):
        raise Exception(f"خطا در حذف فایل ({res.status_code})")


def pick_best_koofr(file_size: int) -> str:
    if not KOOFR_ACCOUNTS:
        raise Exception("هیچ سروری برای این فضای ابری تنظیم نشده است.")
    best_acc, best_free = None, -1
    for acc in sorted(KOOFR_ACCOUNTS.keys()):
        info = koofr_space(acc)
        if info:
            free = max(info[1] - info[0], 0)
            if free > best_free:
                best_free = free
                best_acc = acc
        elif best_acc is None:
            best_acc = acc
    if best_free >= 0 and best_free < file_size:
        raise Exception("فضای کافی در سرورهای این بخش باقی نمانده است.")
    return best_acc or sorted(KOOFR_ACCOUNTS.keys())[0]


# =========================
# وب‌سرور سبک Health Check
# =========================
api = FastAPI()


@api.get("/")
@api.get("/health")
def read_root():
    return {"status": "Running"}


def run_web_server():
    port = int(os.environ.get("PORT", 8000))
    uvicorn.run(api, host="0.0.0.0", port=port, log_level="warning")


# =========================
# تنظیم ربات Pyrogram
# =========================
loop = asyncio.new_event_loop()
asyncio.set_event_loop(loop)

app = Client("my_bot", api_id=API_ID, api_hash=API_HASH, bot_token=BOT_TOKEN, workers=4, in_memory=True)

transfer_semaphore = asyncio.Semaphore(1)
CHUNK_SIZE = 4 * 1024 * 1024

pending_files = {}
user_state = {}

KNOWN_EXTS = {
    ".mp4", ".mkv", ".webm", ".mov", ".m4v", ".avi",
    ".mp3", ".ogg", ".wav", ".flac", ".m4a",
    ".zip", ".rar", ".7z", ".pdf", ".apk", ".exe", ".txt", ".srt", ".jpg", ".png",
}
MENU_TEXTS = {"📂 لیست فایل‌ها", "ℹ️ راهنما", "👤 مشخصات سازنده"}


def is_admin(user):
    return user is not None and user.id in ADMIN_IDS


def to_english_digits(text: str) -> str:
    for i in range(10):
        text = text.replace("۰۱۲۳۴۵۶۷۸۹"[i], str(i)).replace("٠١٢٣٤٥٦٧٨٩"[i], str(i))
    return text


def make_hmac(msg: str) -> str:
    return hmac.new(LINK_SECRET.encode("utf-8"), msg.encode("utf-8"), hashlib.sha256).hexdigest()[:16]


def make_pw_hash(acc: str, file_id: str, password: str) -> str:
    return hashlib.sha256(f"{acc}:{file_id}:{password}:{LINK_SECRET}".encode("utf-8")).hexdigest()[:16]


def progress_bar(current, total):
    pct = (current * 100 / total) if total else 0
    done = int(pct // 10)
    return "🟩" * done + "⬜" * (10 - done) + f" {round(pct, 1)}%"


def human_size(bytes_num):
    bytes_num = float(bytes_num or 0)
    for unit in ["B", "KB", "MB", "GB"]:
        if bytes_num < 1024:
            return f"{round(bytes_num, 2)} {unit}"
        bytes_num /= 1024
    return f"{round(bytes_num, 2)} TB"


def is_video_file(mime_type, filename):
    ext = os.path.splitext(filename)[1].lower()
    return (mime_type and mime_type.startswith("video/")) or ext in [".mp4", ".mkv", ".webm", ".mov", ".m4v"]


def sanitize_filename(name: str, orig_ext: str) -> str:
    cleaned = re.sub(r'[\\/:*?"<>|]+', "_", name).strip().strip(".")
    if not cleaned:
        cleaned = f"file_{int(time.time())}"
    _, new_ext = os.path.splitext(cleaned)
    if orig_ext and new_ext.lower() not in KNOWN_EXTS:
        cleaned += orig_ext
    return cleaned


def acc_display_tag(acc: str) -> str:
    return f"۱-{acc[1:]}" if acc.startswith("k") else f"۲-{acc[1:]}"


def build_public_links(acc: str, remote_id: str):
    if acc.startswith("k"):
        encoded = quote(remote_id.lstrip("/"), safe="/")
    else:
        encoded = quote(remote_id, safe=":")
    return f"{CUSTOM_DOMAIN}/dl/{acc}/{encoded}", f"{CUSTOM_DOMAIN}/watch/{acc}/{encoded}"


# =========================
# آپلود استریم نوع ۲ (d1..d3)
# =========================
def dbx_start(acc: str, sess: requests.Session) -> str:
    for attempt in range(4):
        try:
            token = get_dbx_token(acc, force_refresh=(attempt > 0))
            res = sess.post(
                "https://content.dropboxapi.com/2/files/upload_session/start",
                headers={"Authorization": f"Bearer {token}", "Dropbox-API-Arg": '{"close": false}', "Content-Type": "application/octet-stream"},
                data=b"", timeout=60,
            )
            if res.status_code == 200:
                return res.json()["session_id"]
        except requests.RequestException:
            pass
        time.sleep(2 * (attempt + 1))
    raise Exception("خطای شروع آپلود در فضای ابری")


def dbx_append(acc: str, sess: requests.Session, sid: str, offset: int, part: bytes):
    arg = json.dumps({"cursor": {"session_id": sid, "offset": offset}, "close": False}, ensure_ascii=True)
    last_res = None
    for attempt in range(5):
        try:
            token = get_dbx_token(acc, force_refresh=(attempt == 1 and last_res is not None and last_res.status_code == 401))
            last_res = sess.post(
                "https://content.dropboxapi.com/2/files/upload_session/append_v2",
                headers={"Authorization": f"Bearer {token}", "Dropbox-API-Arg": arg, "Content-Type": "application/octet-stream"},
                data=part, timeout=120,
            )
            if last_res.status_code == 200:
                return
            if last_res.status_code == 409:
                err = last_res.json().get("error", {})
                if err.get("incorrect_offset", {}).get("correct_offset") == offset + len(part):
                    return
            if last_res.status_code == 429:
                time.sleep(int(last_res.headers.get("Retry-After", 5)))
                continue
        except requests.RequestException:
            pass
        time.sleep(2 * (attempt + 1))
    raise Exception("خطای ارسال تکه به سرور ابری")


def dbx_finish(acc: str, sess: requests.Session, sid: str, total_size: int, path: str) -> dict:
    arg = json.dumps({"cursor": {"session_id": sid, "offset": total_size}, "commit": {"path": path, "mode": "add", "autorename": True, "mute": False}}, ensure_ascii=True)
    last_res = None
    for attempt in range(4):
        try:
            token = get_dbx_token(acc, force_refresh=(attempt == 1 and last_res is not None and last_res.status_code == 401))
            last_res = sess.post(
                "https://content.dropboxapi.com/2/files/upload_session/finish",
                headers={"Authorization": f"Bearer {token}", "Dropbox-API-Arg": arg, "Content-Type": "application/octet-stream"},
                data=b"", timeout=120,
            )
            if last_res.status_code == 200:
                return last_res.json()
            if last_res.status_code == 429:
                time.sleep(int(last_res.headers.get("Retry-After", 5)))
                continue
        except requests.RequestException:
            pass
        time.sleep(2 * (attempt + 1))
    raise Exception("خطای نهایی‌سازی فایل در فضای ابری")


async def stream_to_dbx(acc: str, file_id: str, file_size: int, path: str, status_msg) -> dict:
    queue = asyncio.Queue(maxsize=2)
    uploaded = 0
    last_ui = 0.0
    final_meta = None

    async def dl():
        buf = bytearray()
        offset = 0
        try:
            async for chunk in app.stream_media(file_id):
                buf.extend(chunk)
                while len(buf) >= CHUNK_SIZE:
                    part = bytes(buf[:CHUNK_SIZE])
                    del buf[:CHUNK_SIZE]
                    await queue.put((part, offset))
                    offset += len(part)
            if buf:
                part = bytes(buf)
                buf.clear()
                await queue.put((part, offset))
                offset += len(part)
            if offset != file_size:
                raise Exception("انتقال ناقص از تلگرام")
        finally:
            await queue.put(None)

    async def ul():
        nonlocal uploaded, last_ui, final_meta
        with requests.Session() as sess:
            sid = await asyncio.to_thread(dbx_start, acc, sess)
            while True:
                item = await queue.get()
                if item is None:
                    break
                part, offset = item
                await asyncio.to_thread(dbx_append, acc, sess, sid, offset, part)
                uploaded += len(part)
                del part
                now = time.time()
                if now - last_ui >= 7 or uploaded == file_size:
                    last_ui = now
                    try:
                        await status_msg.edit_text(
                            f"🚀 **در حال انتقال مستقیم به فضای ابری...**\n\n"
                            f"{progress_bar(uploaded, file_size)}\n"
                            f"📊 {human_size(uploaded)} از {human_size(file_size)}"
                        )
                    except Exception:
                        pass
            final_meta = await asyncio.to_thread(dbx_finish, acc, sess, sid, file_size, path)

    t1, t2 = asyncio.create_task(dl()), asyncio.create_task(ul())
    done, pending = await asyncio.wait([t1, t2], return_when=asyncio.FIRST_EXCEPTION)
    for t in pending:
        t.cancel()
        try:
            await t
        except asyncio.CancelledError:
            pass
    for t in done:
        if t.exception():
            raise t.exception()
    return final_meta


# =========================
# آپلود استریم نوع ۱ (k1..k2) بدون اشغال رم
# =========================
async def stream_to_koofr(acc: str, file_id: str, file_size: int, folder: str, filename: str, mime_type: str, status_msg) -> dict:
    mid = await asyncio.to_thread(koofr_mount_id, acc)
    if folder != "/":
        try:
            await asyncio.to_thread(
                requests.post,
                f"https://app.koofr.net/api/v2/mounts/{mid}/files/folder",
                params={"path": "/"},
                json={"name": folder.strip("/")},
                headers={"Authorization": KOOFR_ACCOUNTS[acc]["auth"]},
                timeout=20,
            )
        except Exception:
            pass

    boundary = f"----CloudBoundary{int(time.time() * 1000)}"
    part_header = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="file"; filename="upload.bin"\r\n'
        f"Content-Type: {mime_type or 'application/octet-stream'}\r\n\r\n"
    ).encode("utf-8")
    part_footer = f"\r\n--{boundary}--\r\n".encode("utf-8")
    total_len = len(part_header) + file_size + len(part_footer)

    qs = urlencode({"path": folder, "filename": filename, "autorename": "true", "overwrite": "false", "info": "true"})
    endpoint_path = f"/content/api/v2/mounts/{mid}/files/put?{qs}"

    queue = asyncio.Queue(maxsize=2)
    uploaded = 0
    last_ui = 0.0
    result_meta = {}

    async def dl():
        buf = bytearray()
        sent = 0
        try:
            async for chunk in app.stream_media(file_id):
                buf.extend(chunk)
                while len(buf) >= CHUNK_SIZE:
                    part = bytes(buf[:CHUNK_SIZE])
                    del buf[:CHUNK_SIZE]
                    await queue.put(part)
                    sent += len(part)
            if buf:
                part = bytes(buf)
                buf.clear()
                await queue.put(part)
                sent += len(part)
            if sent != file_size:
                raise Exception("انتقال ناقص از تلگرام")
        finally:
            await queue.put(None)

    def send_slice(conn: http.client.HTTPSConnection, data: bytes):
        mv = memoryview(data)
        step = 262144
        for pos in range(0, len(mv), step):
            conn.send(mv[pos:pos + step])

    async def ul():
        nonlocal uploaded, last_ui, result_meta
        conn = http.client.HTTPSConnection("app.koofr.net", timeout=120)
        try:
            def open_req():
                conn.putrequest("POST", endpoint_path)
                conn.putheader("Authorization", KOOFR_ACCOUNTS[acc]["auth"])
                conn.putheader("Content-Type", f"multipart/form-data; boundary={boundary}")
                conn.putheader("Content-Length", str(total_len))
                conn.endheaders()
                conn.send(part_header)

            await asyncio.to_thread(open_req)

            while True:
                part = await queue.get()
                if part is None:
                    break
                await asyncio.to_thread(send_slice, conn, part)
                uploaded += len(part)
                del part
                now = time.time()
                if now - last_ui >= 7 or uploaded == file_size:
                    last_ui = now
                    try:
                        await status_msg.edit_text(
                            f"🚀 **در حال انتقال مستقیم به فضای ابری...**\n\n"
                            f"{progress_bar(uploaded, file_size)}\n"
                            f"📊 {human_size(uploaded)} از {human_size(file_size)}"
                        )
                    except Exception:
                        pass

            def finish_req():
                conn.send(part_footer)
                resp = conn.getresponse()
                body = resp.read().decode("utf-8", errors="ignore")
                if resp.status not in (200, 201):
                    raise Exception(f"خطای آپلود در فضای ابری ({resp.status})")
                return json.loads(body) if body.strip().startswith("{") else {"name": filename}

            result_meta = await asyncio.to_thread(finish_req)
        finally:
            try:
                conn.close()
            except Exception:
                pass

    t1, t2 = asyncio.create_task(dl()), asyncio.create_task(ul())
    done, pending = await asyncio.wait([t1, t2], return_when=asyncio.FIRST_EXCEPTION)
    for t in pending:
        t.cancel()
        try:
            await t
        except asyncio.CancelledError:
            pass
    for t in done:
        if t.exception():
            raise t.exception()
    return result_meta


# =========================
# اجرای آپلود و ساخت پیام خروجی
# =========================
def build_exp_prompt(unit: str):
    if unit == "minutes":
        text = "⏳ **ساخت لینک زمان‌دار**\n\n⏱️ مقیاس فعلی: **دقیقه**\n\nلطفاً مدت اعتبار لینک را به **عدد** بفرستید (مثلاً `15` یا `90`):"
        kb = InlineKeyboardMarkup([[InlineKeyboardButton("🔄 تغییر مقیاس به: ساعت", callback_data="set_unit_hours")], [InlineKeyboardButton("❌ لغو", callback_data="cancel_state")]])
    else:
        text = "⏳ **ساخت لینک زمان‌دار**\n\n🕒 مقیاس فعلی: **ساعت**\n\nلطفاً مدت اعتبار لینک را به **عدد** بفرستید (مثلاً `2` یا `24`):"
        kb = InlineKeyboardMarkup([[InlineKeyboardButton("🔄 تغییر مقیاس به: دقیقه", callback_data="set_unit_minutes")], [InlineKeyboardButton("❌ لغو", callback_data="cancel_state")]])
    return text, kb


async def run_upload_job(item: dict, final_filename: str, cloud_type: str, status_msg):
    file_id = item["file_id"]
    file_size = item["file_size"]
    mime_type = item["mime_type"]
    chat_id = item["chat_id"]

    if transfer_semaphore.locked():
        try:
            await status_msg.edit_text(f"⏳ **فایل `{final_filename}` در صف انتظار قرار گرفت...**")
        except Exception:
            pass

    async with transfer_semaphore:
        try:
            if cloud_type == "big":
                acc = await asyncio.to_thread(pick_best_koofr, file_size)
                folder = CLOUD_FOLDER or "/"
                await status_msg.edit_text(f"🚀 **شروع انتقال به فضای ابری ({human_size(file_size)})...**")
                meta = await stream_to_koofr(acc, file_id, file_size, folder, final_filename, mime_type, status_msg)
                actual_name = meta.get("name", final_filename)
                prefix = "" if folder == "/" else folder.rstrip("/")
                remote_id = f"{prefix}/{actual_name}"
                backup_dl = None
            else:
                acc = await asyncio.to_thread(pick_best_dbx, file_size)
                path = f"{CLOUD_FOLDER}/{final_filename}"
                await status_msg.edit_text(f"🚀 **شروع انتقال به فضای ابری ({human_size(file_size)})...**")
                meta = await stream_to_dbx(acc, file_id, file_size, path, status_msg)
                remote_id = meta.get("id")
                actual_name = meta.get("name", final_filename)
                shared_url = await asyncio.to_thread(dbx_shared_link, acc, remote_id)
                backup_dl = set_url_param(shared_url, "dl", "1")

            if not remote_id:
                return await status_msg.edit_text("❌ خطا: سرور ابری شناسه معتبری صادر نکرد.")

            ref = register_file(acc, remote_id, actual_name, file_size)
            kb = []
            text = (
                f"✅ **فایل با موفقیت ذخیره شد!**\n\n"
                f"☁️ سرور ذخیره‌سازی: **#{acc_display_tag(acc)}**\n"
                f"📦 نام: `{actual_name}`\n"
                f"📐 حجم: `{human_size(file_size)}`"
            )

            if CUSTOM_DOMAIN:
                dl_link, watch_link = build_public_links(acc, remote_id)
                if is_video_file(mime_type, actual_name):
                    kb.append([InlineKeyboardButton("🎬 پخش آنلاین", url=watch_link)])
                    text += f"\n\n🎬 **پخش آنلاین:**\n`{watch_link}`"
                kb.append([InlineKeyboardButton("⚡ دانلود پر سرعت تر", url=dl_link)])
                text += f"\n\n⚡ **دانلود پر سرعت تر:**\n`{dl_link}`"

            if backup_dl:
                kb.append([InlineKeyboardButton("📥 لینک مستقیم پشتیبان", url=backup_dl)])
                if not CUSTOM_DOMAIN:
                    text += f"\n\n📥 **لینک مستقیم:**\n`{backup_dl}`"

            if CUSTOM_DOMAIN:
                kb.append([
                    InlineKeyboardButton("⏳ لینک زمان‌دار", callback_data=f"exp_{ref}"),
                    InlineKeyboardButton("🔐 لینک رمزدار", callback_data=f"lock_{ref}"),
                ])
            kb.append([InlineKeyboardButton("❌ حذف فوری فایل", callback_data=f"del_{ref}")])

            await status_msg.delete()
            await app.send_message(chat_id, text, reply_markup=InlineKeyboardMarkup(kb), disable_web_page_preview=True)
        except Exception as e:
            await status_msg.edit_text(f"❌ خطای سیستم: `{str(e)}`")
        finally:
            gc.collect()


def ask_storage_choice(pid: str, final_name: str, file_size: int):
    text = (
        f"☁️ **می خواهی تو کدوم فضا ابری ذخیره کنید ؟**\n\n"
        f"📦 نام فایل: `{final_name}`\n"
        f"📐 حجم: `{human_size(file_size)}`"
    )
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("ذخیره در فضای ابری با فضای بیشتر", callback_data=f"c_big_{pid}")],
        [InlineKeyboardButton("ذخیره در فضا ابری با محدودیت حجم و فضا کمتر", callback_data=f"c_min_{pid}")],
        [InlineKeyboardButton("❌ لغو", callback_data=f"cancel_{pid}")],
    ])
    return text, kb


# =========================
# هندلرهای تلگرام
# =========================
@app.on_message(filters.command("start"))
async def start_command(client, message):
    if not is_admin(message.from_user):
        return await message.reply_text("⛔ این ربات اختصاصی است و شما اجازه دسترسی ندارید.")
    user_state.pop(message.from_user.id, None)

    def fetch_spaces():
        k_lines, d_lines = [], []
        tot_free, tot_alloc = 0, 0
        for acc in sorted(KOOFR_ACCOUNTS.keys()):
            info = koofr_space(acc)
            if info:
                u, a = info
                f = max(a - u, 0)
                tot_free += f
                tot_alloc += a
                k_lines.append(f"• سرور {acc_display_tag(acc)}: آزاد `{human_size(f)}` از `{human_size(a)}`")
            else:
                k_lines.append(f"• سرور {acc_display_tag(acc)}: خطا در خواندن وضعیت")
        for acc in sorted(DBX_ACCOUNTS.keys()):
            info = dbx_space(acc)
            if info:
                u, a = info
                f = max(a - u, 0)
                tot_free += f
                tot_alloc += a
                d_lines.append(f"• سرور {acc_display_tag(acc)}: آزاد `{human_size(f)}` از `{human_size(a)}`")
            else:
                d_lines.append(f"• سرور {acc_display_tag(acc)}: خطا در خواندن وضعیت")
        return k_lines, d_lines, tot_free, tot_alloc

    k_lines, d_lines, tot_free, tot_alloc = await asyncio.to_thread(fetch_spaces)
    parts = ["👋 **خوش آمدید!**\n\nفایل یا فیلم خود را بفرستید تا بعد از انتخاب نام، نوع فضای ابری را انتخاب کنید.\n"]
    if k_lines:
        parts.append("🌐 **فضای ابری با فضای بیشتر:**\n" + "\n".join(k_lines) + "\n")
    if d_lines:
        parts.append("📦 **فضای ابری با محدودیت حجم و فضا کمتر:**\n" + "\n".join(d_lines) + "\n")
    parts.append(f"📊 **مجموع فضای آزاد:** `{human_size(tot_free)}` از `{human_size(tot_alloc)}`")

    keyboard = ReplyKeyboardMarkup([["📂 لیست فایل‌ها"], ["ℹ️ راهنما", "👤 مشخصات سازنده"]], resize_keyboard=True)
    await message.reply_text("\n".join(parts), reply_markup=keyboard)


@app.on_message(filters.regex("^ℹ️ راهنما$"))
async def help_handler(client, message):
    if not is_admin(message.from_user):
        return
    await message.reply_text(
        "🚀 **راهنما:**\n"
        "۱. فایل را بفرستید و نام دلخواه را انتخاب کنید.\n"
        "۲. نوع فضای ابری مورد نظر را انتخاب کنید.\n"
        "۳. لینک دانلود پر سرعت تر، پخش آنلاین، لینک زمان‌دار و رمزدار بلافاصله آماده می‌شود."
    )


@app.on_message(filters.regex("^👤 مشخصات سازنده$"))
async def creator_handler(client, message):
    if not is_admin(message.from_user):
        return
    await message.reply_text("👤 **مشخصات سازنده:**\n👑 **سازنده:** پارسا صمدی\n📬 **ارتباط:** samadyparsa9@gmail.com")


def build_all_files_list():
    all_files = []
    for acc in sorted(KOOFR_ACCOUNTS.keys()):
        try:
            all_files.extend(koofr_list(acc))
        except Exception:
            pass
    for acc in sorted(DBX_ACCOUNTS.keys()):
        try:
            all_files.extend(dbx_list(acc))
        except Exception:
            pass
    all_files.sort(key=lambda x: x.get("size", 0), reverse=True)
    buttons = []
    for f in all_files[:50]:
        ref = register_file(f["acc"], f["id"], f["name"], f["size"])
        short_name = f["name"][:22] + ("..." if len(f["name"]) > 22 else "")
        buttons.append([InlineKeyboardButton(f"📄 [{acc_display_tag(f['acc'])}] {short_name} ({human_size(f['size'])})", callback_data=f"manage_{ref}")])
    return buttons


@app.on_message(filters.regex("^📂 لیست فایل‌ها$"))
async def list_files_handler(client, message):
    if not is_admin(message.from_user):
        return
    status = await message.reply_text("🔍 **در حال خواندن لیست فایل‌ها...**")
    try:
        buttons = await asyncio.to_thread(build_all_files_list)
        if not buttons:
            return await status.edit_text("📭 **هیچ فایلی یافت نشد.**")
        await status.delete()
        await message.reply_text("📂 **فایل‌های شما (از حجیم‌ترین به سبک‌ترین):**", reply_markup=InlineKeyboardMarkup(buttons))
    except Exception as e:
        await status.edit_text(f"❌ خطای سیستم: `{str(e)}`")


@app.on_message(filters.document | filters.video | filters.audio)
async def ask_filename_handler(client, message):
    if not is_admin(message.from_user):
        return await message.reply_text("⛔ این ربات اختصاصی است و شما اجازه دسترسی ندارید.")

    media = message.document or message.video or message.audio
    file_size = getattr(media, "file_size", 0) or 0
    if file_size <= 0:
        return await message.reply_text("❌ حجم فایل نامعتبر یا خالی است.")

    mime_type = getattr(media, "mime_type", None) or ("video/mp4" if message.video else ("audio/mpeg" if message.audio else "application/octet-stream"))
    raw_name = getattr(media, "file_name", None) or (f"video_{message.id}.mp4" if message.video else (f"audio_{message.id}.mp3" if message.audio else f"file_{message.id}"))
    orig_name = os.path.basename(raw_name)
    _, orig_ext = os.path.splitext(orig_name)

    uid = message.from_user.id
    pid = f"{uid}_{message.id}"
    if len(pending_files) > 30:
        pending_files.clear()

    pending_files[pid] = {
        "file_id": media.file_id,
        "file_size": file_size,
        "mime_type": mime_type,
        "orig_name": orig_name,
        "final_name": orig_name,
        "orig_ext": orig_ext,
        "chat_id": message.chat.id,
    }
    user_state[uid] = {"mode": "rename", "pid": pid}

    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("✅ ادامه با همین نام", callback_data=f"go_{pid}")],
        [InlineKeyboardButton("❌ لغو", callback_data=f"cancel_{pid}")],
    ])
    await message.reply_text(
        f"📝 **انتخاب نام فایل**\n\n📦 نام فعلی: `{orig_name}`\n📐 حجم: `{human_size(file_size)}`\n\n"
        f"نام جدید را همینجا بفرستید *(نیازی به پسوند نیست)*، یا روی ادامه بزنید:",
        reply_markup=kb,
    )


@app.on_message(filters.text & ~filters.command("start"))
async def text_state_handler(client, message):
    if not is_admin(message.from_user):
        return
    txt = message.text.strip()
    if txt in MENU_TEXTS:
        return

    uid = message.from_user.id
    state = user_state.get(uid)
    if not state:
        return await message.reply_text("فایل یا فیلمی بفرستید تا عملیات را شروع کنم.")

    if state["mode"] == "rename":
        pid = state["pid"]
        item = pending_files.get(pid)
        user_state.pop(uid, None)
        if not item:
            return await message.reply_text("❌ این فایل منقضی شده، دوباره بفرستید.")
        final_name = sanitize_filename(txt, item["orig_ext"])
        item["final_name"] = final_name
        text, kb = ask_storage_choice(pid, final_name, item["file_size"])
        await message.reply_text(text, reply_markup=kb)

    elif state["mode"] == "lock_pw":
        if not CUSTOM_DOMAIN:
            user_state.pop(uid, None)
            return await message.reply_text("⚠️ دامنه سرویس تنظیم نشده است.")
        acc, fid = state["acc"], state["fid"]
        user_state.pop(uid, None)
        phash = make_pw_hash(acc, fid, txt)
        sig = make_hmac(f"{acc}:{fid}:pw:{phash}")
        base_dl, base_watch = build_public_links(acc, fid)
        dl_locked = f"{base_dl}?pw={phash}&sig={sig}"
        watch_locked = f"{base_watch}?pw={phash}&sig={sig}"
        await message.reply_text(
            f"🔐 **لینک رمزدار ساخته شد!**\n\n🔑 رمز عبور: `{txt}`\n\n"
            f"⚡ **دانلود پر سرعت تر:**\n`{dl_locked}`\n\n"
            f"🎬 **پخش آنلاین:**\n`{watch_locked}`",
            disable_web_page_preview=True,
        )

    elif state["mode"] == "exp_time":
        if not CUSTOM_DOMAIN:
            user_state.pop(uid, None)
            return await message.reply_text("⚠️ دامنه سرویس تنظیم نشده است.")
        num_str = to_english_digits(txt).replace(",", ".")
        try:
            val = float(num_str)
            if val <= 0:
                raise ValueError()
        except ValueError:
            return await message.reply_text("❌ لطفاً فقط یک عدد مثبت و معتبر بفرستید (مثلاً `2` یا `30`).")
        acc, fid, unit = state["acc"], state["fid"], state["unit"]
        user_state.pop(uid, None)
        seconds = max(int(val * 60) if unit == "minutes" else int(val * 3600), 10)
        unit_fa = "دقیقه" if unit == "minutes" else "ساعت"
        display_val = int(val) if val.is_integer() else val
        exp = int(time.time()) + seconds
        sig = make_hmac(f"{acc}:{fid}:{exp}")
        base_dl, base_watch = build_public_links(acc, fid)
        dl_exp = f"{base_dl}?exp={exp}&sig={sig}"
        watch_exp = f"{base_watch}?exp={exp}&sig={sig}"
        await message.reply_text(
            f"⏳ **لینک زمان‌دار ساخته شد!**\n🕒 مدت اعتبار: **{display_val} {unit_fa}**\n\n"
            f"⚡ **دانلود پر سرعت تر:**\n`{dl_exp}`\n\n"
            f"🎬 **پخش آنلاین:**\n`{watch_exp}`",
            disable_web_page_preview=True,
        )


@app.on_callback_query(filters.regex(r"^(go_|cancel_|set_unit_|c_big_|c_min_)"))
async def handle_state_buttons(client, callback_query):
    if not is_admin(callback_query.from_user):
        return await callback_query.answer("⛔ دسترسی ندارید", show_alert=True)

    uid = callback_query.from_user.id
    data = callback_query.data

    if data == "cancel_state":
        user_state.pop(uid, None)
        await callback_query.answer("لغو شد")
        return await callback_query.message.edit_text("❌ عملیات لغو شد.")

    if data in ("set_unit_minutes", "set_unit_hours"):
        state = user_state.get(uid)
        if not state or state.get("mode") != "exp_time":
            return await callback_query.answer("این فرم منقضی شده است.", show_alert=True)
        new_unit = "minutes" if data == "set_unit_minutes" else "hours"
        state["unit"] = new_unit
        text, kb = build_exp_prompt(new_unit)
        await callback_query.answer("مقیاس تغییر کرد")
        return await callback_query.message.edit_text(text, reply_markup=kb)

    if data.startswith("cancel_"):
        pid = data.replace("cancel_", "", 1)
        pending_files.pop(pid, None)
        if user_state.get(uid, {}).get("pid") == pid:
            user_state.pop(uid, None)
        await callback_query.answer("لغو شد")
        return await callback_query.message.edit_text("❌ عملیات آپلود لغو شد.")

    if data.startswith("go_"):
        pid = data.replace("go_", "", 1)
        item = pending_files.get(pid)
        if user_state.get(uid, {}).get("pid") == pid:
            user_state.pop(uid, None)
        if not item:
            return await callback_query.answer("این درخواست منقضی شده است.", show_alert=True)
        await callback_query.answer()
        text, kb = ask_storage_choice(pid, item["final_name"], item["file_size"])
        return await callback_query.message.edit_text(text, reply_markup=kb)

    if data.startswith("c_big_") or data.startswith("c_min_"):
        cloud_type = "big" if data.startswith("c_big_") else "min"
        pid = data.split("_", 2)[2]
        item = pending_files.pop(pid, None)
        if user_state.get(uid, {}).get("pid") == pid:
            user_state.pop(uid, None)
        if not item:
            return await callback_query.answer("این درخواست منقضی شده است.", show_alert=True)
        await callback_query.answer("شروع انتقال...")
        asyncio.create_task(run_upload_job(item, item["final_name"], cloud_type, callback_query.message))


@app.on_callback_query(filters.regex(r"^(exp_|lock_)"))
async def handle_special_links(client, callback_query):
    if not is_admin(callback_query.from_user):
        return await callback_query.answer("⛔ دسترسی ندارید", show_alert=True)
    if not CUSTOM_DOMAIN:
        return await callback_query.answer("دامنه سرویس تنظیم نشده است.", show_alert=True)

    uid = callback_query.from_user.id
    action, ref = callback_query.data.split("_", 1)
    info = file_registry.get(ref)
    if not info:
        return await callback_query.answer("دکمه منقضی شده؛ از لیست فایل‌ها دوباره باز کنید.", show_alert=True)

    if action == "exp":
        user_state[uid] = {"mode": "exp_time", "acc": info["acc"], "fid": info["id"], "unit": "hours"}
        text, kb = build_exp_prompt("hours")
        await callback_query.answer()
        await callback_query.message.reply_text(text, reply_markup=kb)
    else:
        user_state[uid] = {"mode": "lock_pw", "acc": info["acc"], "fid": info["id"]}
        await callback_query.answer()
        await callback_query.message.reply_text("🔑 **لطفاً رمز عبور دلخواه برای این فایل را ارسال کنید:**")


@app.on_callback_query(filters.regex(r"^(manage_|back_list)"))
async def handle_file_management(client, callback_query):
    if not is_admin(callback_query.from_user):
        return await callback_query.answer("⛔ دسترسی ندارید", show_alert=True)

    data = callback_query.data
    if data == "back_list":
        await callback_query.answer()
        try:
            buttons = await asyncio.to_thread(build_all_files_list)
            if not buttons:
                return await callback_query.message.edit_text("📭 **هیچ فایلی یافت نشد.**")
            await callback_query.message.edit_text("📂 **فایل‌های شما (از حجیم‌ترین به سبک‌ترین):**", reply_markup=InlineKeyboardMarkup(buttons))
        except Exception as e:
            await callback_query.message.edit_text(f"❌ خطا: `{str(e)}`")
        return

    ref = data.replace("manage_", "", 1)
    info = file_registry.get(ref)
    if not info:
        return await callback_query.answer("لیست قدیمی است؛ از منو دوباره باز کنید.", show_alert=True)
    await callback_query.answer()

    acc, fid, fname = info["acc"], info["id"], info["name"]
    buttons = []
    if CUSTOM_DOMAIN:
        dl_link, watch_link = build_public_links(acc, fid)
        buttons.append([InlineKeyboardButton("🎬 پخش آنلاین", url=watch_link)])
        buttons.append([InlineKeyboardButton("⚡ دانلود پر سرعت تر", url=dl_link)])

    if acc.startswith("d"):
        try:
            s_url = await asyncio.to_thread(dbx_shared_link, acc, fid)
            buttons.append([InlineKeyboardButton("📥 لینک مستقیم پشتیبان", url=set_url_param(s_url, "dl", "1"))])
        except Exception:
            pass

    if CUSTOM_DOMAIN:
        buttons.append([
            InlineKeyboardButton("⏳ لینک زمان‌دار", callback_data=f"exp_{ref}"),
            InlineKeyboardButton("🔐 لینک رمزدار", callback_data=f"lock_{ref}"),
        ])
    buttons.append([InlineKeyboardButton("❌ حذف کامل این فایل", callback_data=f"del_{ref}")])
    buttons.append([InlineKeyboardButton("🔙 بازگشت به لیست فایل‌ها", callback_data="back_list")])

    await callback_query.message.edit_text(
        f"🛠️ **مدیریت فایل**\n\n☁️ سرور: **#{acc_display_tag(acc)}**\n📦 نام: `{fname}`\n📐 حجم: `{human_size(info['size'])}`",
        reply_markup=InlineKeyboardMarkup(buttons),
    )


@app.on_callback_query(filters.regex(r"^del_"))
async def handle_delete_file(client, callback_query):
    if not is_admin(callback_query.from_user):
        return await callback_query.answer("⛔ دسترسی ندارید", show_alert=True)

    ref = callback_query.data.replace("del_", "", 1)
    info = file_registry.get(ref)
    if not info:
        return await callback_query.answer("دکمه منقضی شده؛ از لیست فایل‌ها دوباره باز کنید.", show_alert=True)

    await callback_query.answer("⏳ در حال حذف فایل...")
    try:
        acc, fid = info["acc"], info["id"]
        if acc.startswith("k"):
            await asyncio.to_thread(koofr_delete, acc, fid)
        else:
            await asyncio.to_thread(dbx_delete, acc, fid)
        file_registry.pop(ref, None)
        buttons = [[InlineKeyboardButton("🔙 بازگشت به لیست فایل‌ها", callback_data="back_list")]]
        await callback_query.message.edit_text("🗑️ **فایل با موفقیت حذف شد.**", reply_markup=InlineKeyboardMarkup(buttons))
    except Exception as e:
        await callback_query.message.reply_text(f"❌ خطا در حذف: `{str(e)}`")


if __name__ == "__main__":
    print("Starting health server & Telegram bot...")
    threading.Thread(target=run_web_server, daemon=True).start()
    app.run()
