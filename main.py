import os
import re
import gc
import json
import time
import hmac
import hashlib
import asyncio
import threading
from urllib.parse import urlparse, parse_qs, urlencode, urlunparse

import requests
import uvicorn
from fastapi import FastAPI
from pyrogram import Client, filters
from pyrogram.types import InlineKeyboardMarkup, InlineKeyboardButton, ReplyKeyboardMarkup
import urllib3

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

# =========================
# تنظیمات اصلی (Environment Variables در Hostless)
# =========================
ADMIN_ID = int(os.environ.get("ADMIN_ID", 7042880676))
LINK_SECRET = os.environ.get("LINK_SECRET", "ParsaLinkSecret2026")

API_ID = int(os.environ["API_ID"])
API_HASH = os.environ["API_HASH"]
BOT_TOKEN = os.environ["BOT_TOKEN"]

# آدرس Cloudflare Worker شما (مثلاً https://tg-dbx.yourname.workers.dev)
CUSTOM_DOMAIN = os.environ.get("CUSTOM_DOMAIN", "").strip().rstrip("/")

# پوشه ذخیره فایل‌ها در دراپ‌باکس (خالی = روت دراپ‌باکس)
_raw_folder = os.environ.get("DROPBOX_FOLDER", "").strip().strip("/")
DROPBOX_FOLDER = f"/{_raw_folder}" if _raw_folder else ""

# =========================
# تنظیمات مولتی‌اکانت Dropbox (تا ۳ اکانت)
# =========================
DEFAULT_APP_KEY = os.environ.get("DROPBOX_APP_KEY", "").strip()
DEFAULT_APP_SECRET = os.environ.get("DROPBOX_APP_SECRET", "").strip()

ACCOUNTS: dict[str, dict] = {}
for idx in ("1", "2", "3"):
    app_key = os.environ.get(f"DROPBOX_APP_KEY_{idx}", DEFAULT_APP_KEY).strip()
    app_secret = os.environ.get(f"DROPBOX_APP_SECRET_{idx}", DEFAULT_APP_SECRET).strip()
    refresh_token = os.environ.get(f"DROPBOX_REFRESH_TOKEN_{idx}", "").strip()
    if idx == "1" and not refresh_token:
        refresh_token = os.environ.get("DROPBOX_REFRESH_TOKEN", "").strip()

    if app_key and app_secret and refresh_token:
        ACCOUNTS[idx] = {
            "app_key": app_key,
            "app_secret": app_secret,
            "refresh_token": refresh_token,
            "lock": threading.Lock(),
            "access_token": None,
            "expires_at": 0.0,
        }

if not ACCOUNTS:
    raise RuntimeError("هیچ اکانت دراپ‌باکسی تنظیم نشده است! حداقل DROPBOX_REFRESH_TOKEN_1 را ست کنید.")


def get_dropbox_token(acc: str, force_refresh: bool = False) -> str:
    cfg = ACCOUNTS[acc]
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
            raise Exception(f"خطای دریافت توکن اکانت {acc} ({res.status_code}): {res.text}")

        data = res.json()
        cfg["access_token"] = data["access_token"]
        cfg["expires_at"] = now + max(int(data.get("expires_in", 14400)) - 120, 60)
        return cfg["access_token"]


def dbx_rpc(acc: str, endpoint: str, payload: dict | None = None):
    url = f"https://api.dropboxapi.com/2/{endpoint}"
    res = None
    for attempt in range(2):
        token = get_dropbox_token(acc, force_refresh=(attempt == 1))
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


def dbx_create_or_get_shared_link(acc: str, file_path_or_id: str) -> str:
    res = dbx_rpc(
        acc,
        "sharing/create_shared_link_with_settings",
        {"path": file_path_or_id, "settings": {"requested_visibility": "public"}},
    )
    if res.status_code == 200:
        return res.json()["url"]

    if res.status_code == 409:
        try:
            existing = (
                res.json()
                .get("error", {})
                .get("shared_link_already_exists", {})
                .get("metadata", {})
                .get("url")
            )
            if existing:
                return existing
        except Exception:
            pass

        list_res = dbx_rpc(
            acc,
            "sharing/list_shared_links",
            {"path": file_path_or_id, "direct_only": True},
        )
        if list_res.status_code == 200:
            links = list_res.json().get("links", [])
            if links:
                return links[0]["url"]

    raise Exception(f"خطای ساخت لینک اشتراکی اکانت {acc}: {res.text}")


def dbx_list_files_account(acc: str) -> list[dict]:
    files = []
    res = dbx_rpc(
        acc,
        "files/list_folder",
        {"path": DROPBOX_FOLDER, "recursive": False, "include_deleted": False},
    )
    if res.status_code == 409:
        try:
            if "path/not_found" in res.json().get("error_summary", ""):
                return []
        except Exception:
            pass
    if res.status_code != 200:
        raise Exception(f"خطای خواندن لیست فایل‌های اکانت {acc}: {res.text}")

    data = res.json()
    for e in data.get("entries", []):
        if e.get(".tag") == "file":
            e["_acc"] = acc
            files.append(e)

    while data.get("has_more"):
        res = dbx_rpc(acc, "files/list_folder/continue", {"cursor": data["cursor"]})
        if res.status_code != 200:
            break
        data = res.json()
        for e in data.get("entries", []):
            if e.get(".tag") == "file":
                e["_acc"] = acc
                files.append(e)
    return files


def dbx_list_all_files() -> list[dict]:
    all_files = []
    for acc in sorted(ACCOUNTS.keys()):
        try:
            all_files.extend(dbx_list_files_account(acc))
        except Exception:
            pass
    all_files.sort(key=lambda x: x.get("size", 0), reverse=True)
    return all_files


def dbx_delete_file(acc: str, file_id_or_path: str) -> None:
    res = dbx_rpc(acc, "files/delete_v2", {"path": file_id_or_path})
    if res.status_code != 200:
        raise Exception(f"خطا در حذف فایل از اکانت {acc}: {res.text}")


def dbx_get_space_info(acc: str) -> tuple[int, int] | None:
    try:
        res = dbx_rpc(acc, "users/get_space_usage", None)
        if res.status_code == 200:
            data = res.json()
            used = int(data.get("used", 0))
            allocated = int(data.get("allocation", {}).get("allocated", 0))
            return used, allocated
    except Exception:
        pass
    return None


def pick_best_account(file_size: int) -> str:
    best_acc = None
    best_free = -1
    summary_lines = []

    for acc in sorted(ACCOUNTS.keys()):
        info = dbx_get_space_info(acc)
        if info:
            used, allocated = info
            free = max(allocated - used, 0)
            summary_lines.append(f"اکانت {acc}: {human_size(free)} آزاد")
            if free > best_free:
                best_free = free
                best_acc = acc
        elif best_acc is None:
            best_acc = acc

    if best_free >= 0 and best_free < file_size:
        raise Exception(
            f"فضای کافی در هیچ‌یک از اکانت‌ها وجود ندارد!\n"
            f"حجم فایل: {human_size(file_size)}\n" + " | ".join(summary_lines)
        )
    return best_acc or sorted(ACCOUNTS.keys())[0]


# =========================
# وب‌سرور سبک فقط برای Health Check روی Hostless
# =========================
api = FastAPI()


@api.get("/")
@api.get("/health")
def read_root():
    return {"status": "Running", "accounts": sorted(ACCOUNTS.keys())}


def run_web_server():
    port = int(os.environ.get("PORT", 8000))
    uvicorn.run(api, host="0.0.0.0", port=port, log_level="warning")


# =========================
# تنظیم ربات Pyrogram
# =========================
loop = asyncio.new_event_loop()
asyncio.set_event_loop(loop)

app = Client(
    "my_bot",
    api_id=API_ID,
    api_hash=API_HASH,
    bot_token=BOT_TOKEN,
    workers=4,
    in_memory=True,
)

transfer_semaphore = asyncio.Semaphore(1)
CHUNK_SIZE = 4 * 1024 * 1024  # بهینه برای رم 256MB

pending_files = {}
user_state = {}

KNOWN_EXTS = {
    ".mp4", ".mkv", ".webm", ".mov", ".m4v", ".avi",
    ".mp3", ".ogg", ".wav", ".flac", ".m4a",
    ".zip", ".rar", ".7z", ".pdf", ".apk", ".exe", ".txt", ".srt", ".jpg", ".png",
}
MENU_TEXTS = {"📂 لیست فایل‌ها", "ℹ️ راهنما", "👤 مشخصات سازنده"}


def is_admin(user):
    return user is not None and user.id == ADMIN_ID


def to_english_digits(text: str) -> str:
    persian = "۰۱۲۳۴۵۶۷۸۹"
    arabic = "٠١٢٣٤٥٦٧٨٩"
    for i in range(10):
        text = text.replace(persian[i], str(i)).replace(arabic[i], str(i))
    return text


def make_hmac(msg: str) -> str:
    return hmac.new(LINK_SECRET.encode("utf-8"), msg.encode("utf-8"), hashlib.sha256).hexdigest()[:16]


def make_pw_hash(acc: str, dbx_id: str, password: str) -> str:
    return hashlib.sha256(f"{acc}:{dbx_id}:{password}:{LINK_SECRET}".encode("utf-8")).hexdigest()[:16]


def progress_bar(current, total):
    percentage = (current * 100 / total) if total else 0
    completed_blocks = int(percentage // 10)
    return "🟩" * completed_blocks + "⬜" * (10 - completed_blocks) + f" {round(percentage, 1)}%"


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


# =========================
# آپلود استریم تکه‌تکه به اکانت انتخاب‌شده Dropbox
# =========================
def dbx_upload_session_start(acc: str, sess: requests.Session) -> str:
    last_res = None
    for attempt in range(4):
        try:
            token = get_dropbox_token(acc, force_refresh=(attempt > 0))
            last_res = sess.post(
                "https://content.dropboxapi.com/2/files/upload_session/start",
                headers={
                    "Authorization": f"Bearer {token}",
                    "Dropbox-API-Arg": json.dumps({"close": False}, ensure_ascii=True),
                    "Content-Type": "application/octet-stream",
                },
                data=b"",
                timeout=60,
            )
            if last_res.status_code == 200:
                return last_res.json()["session_id"]
            if last_res.status_code == 401 and attempt == 0:
                continue
        except requests.RequestException:
            pass
        time.sleep(2 * (attempt + 1))

    code = last_res.status_code if last_res is not None else "NetworkError"
    body = last_res.text if last_res is not None else ""
    raise Exception(f"خطای شروع آپلود (اکانت {acc} - {code}): {body}")


def dbx_upload_session_append(acc: str, sess: requests.Session, session_id: str, offset: int, part: bytes):
    api_arg = json.dumps(
        {"cursor": {"session_id": session_id, "offset": offset}, "close": False},
        ensure_ascii=True,
    )
    last_res = None
    for attempt in range(5):
        try:
            need_refresh = (attempt == 1 and last_res is not None and last_res.status_code == 401)
            token = get_dropbox_token(acc, force_refresh=need_refresh)
            last_res = sess.post(
                "https://content.dropboxapi.com/2/files/upload_session/append_v2",
                headers={
                    "Authorization": f"Bearer {token}",
                    "Dropbox-API-Arg": api_arg,
                    "Content-Type": "application/octet-stream",
                },
                data=part,
                timeout=120,
            )
            if last_res.status_code == 200:
                return
            if last_res.status_code == 409:
                try:
                    err = last_res.json().get("error", {})
                    if "incorrect_offset" in err:
                        correct = err["incorrect_offset"].get("correct_offset", -1)
                        if correct == offset + len(part):
                            return
                except Exception:
                    pass
            if last_res.status_code == 429:
                time.sleep(int(last_res.headers.get("Retry-After", 5)))
                continue
        except requests.RequestException:
            pass
        time.sleep(2 * (attempt + 1))

    code = last_res.status_code if last_res is not None else "NetworkError"
    body = last_res.text if last_res is not None else ""
    raise Exception(f"خطای ارسال تکه (اکانت {acc} - {code}): {body}")


def dbx_upload_session_finish(acc: str, sess: requests.Session, session_id: str, total_size: int, dropbox_path: str) -> dict:
    api_arg = json.dumps(
        {
            "cursor": {"session_id": session_id, "offset": total_size},
            "commit": {
                "path": dropbox_path,
                "mode": "add",
                "autorename": True,
                "mute": False,
            },
        },
        ensure_ascii=True,
    )
    last_res = None
    for attempt in range(4):
        try:
            need_refresh = (attempt == 1 and last_res is not None and last_res.status_code == 401)
            token = get_dropbox_token(acc, force_refresh=need_refresh)
            last_res = sess.post(
                "https://content.dropboxapi.com/2/files/upload_session/finish",
                headers={
                    "Authorization": f"Bearer {token}",
                    "Dropbox-API-Arg": api_arg,
                    "Content-Type": "application/octet-stream",
                },
                data=b"",
                timeout=120,
            )
            if last_res.status_code == 200:
                return last_res.json()
            if last_res.status_code == 429:
                time.sleep(int(last_res.headers.get("Retry-After", 5)))
                continue
        except requests.RequestException:
            pass
        time.sleep(2 * (attempt + 1))

    code = last_res.status_code if last_res is not None else "NetworkError"
    body = last_res.text if last_res is not None else ""
    if "insufficient_space" in body:
        raise Exception(f"فضای اکانت {acc} پر شده است!")
    raise Exception(f"خطای نهایی‌سازی فایل (اکانت {acc} - {code}): {body}")


async def stream_telegram_to_dropbox(acc: str, file_id: str, file_size: int, dropbox_path: str, status_msg) -> dict:
    queue = asyncio.Queue(maxsize=2)
    uploaded_bytes = 0
    last_ui_time = 0.0
    final_meta = None

    async def tg_downloader():
        buf = bytearray()
        sent_offset = 0
        try:
            async for tg_chunk in app.stream_media(file_id):
                buf.extend(tg_chunk)
                while len(buf) >= CHUNK_SIZE:
                    part = bytes(buf[:CHUNK_SIZE])
                    del buf[:CHUNK_SIZE]
                    offset = sent_offset
                    sent_offset += len(part)
                    await queue.put((part, offset))

            if len(buf) > 0:
                part = bytes(buf)
                buf.clear()
                offset = sent_offset
                sent_offset += len(part)
                await queue.put((part, offset))

            if sent_offset != file_size:
                raise Exception(f"انتقال ناقص از تلگرام ({human_size(sent_offset)} از {human_size(file_size)})")
        finally:
            await queue.put(None)

    async def dropbox_uploader():
        nonlocal uploaded_bytes, last_ui_time, final_meta
        with requests.Session() as sess:
            session_id = await asyncio.to_thread(dbx_upload_session_start, acc, sess)
            while True:
                item = await queue.get()
                if item is None:
                    break
                part, offset = item
                await asyncio.to_thread(dbx_upload_session_append, acc, sess, session_id, offset, part)
                uploaded_bytes += len(part)
                del part

                now = time.time()
                if now - last_ui_time >= 7 or uploaded_bytes == file_size:
                    last_ui_time = now
                    try:
                        await status_msg.edit_text(
                            f"🚀 **در حال انتقال مستقیم به دراپ‌باکس (اکانت #{acc})...**\n\n"
                            f"{progress_bar(uploaded_bytes, file_size)}\n"
                            f"📊 {human_size(uploaded_bytes)} از {human_size(file_size)}"
                        )
                    except Exception:
                        pass

            final_meta = await asyncio.to_thread(
                dbx_upload_session_finish, acc, sess, session_id, file_size, dropbox_path
            )

    dl_task = asyncio.create_task(tg_downloader())
    ul_task = asyncio.create_task(dropbox_uploader())

    done, pending = await asyncio.wait([dl_task, ul_task], return_when=asyncio.FIRST_EXCEPTION)

    for task in pending:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    for task in done:
        exc = task.exception()
        if exc:
            raise exc

    return final_meta


def build_exp_prompt(unit: str):
    if unit == "minutes":
        text = (
            "⏳ **ساخت لینک زمان‌دار**\n\n"
            "⏱️ مقیاس فعلی: **دقیقه**\n\n"
            "لطفاً مدت زمان اعتبار لینک را به **عدد** تایپ و ارسال کنید (مثلاً `15` یا `90`):"
        )
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("🔄 تغییر مقیاس به: ساعت", callback_data="set_unit_hours")],
            [InlineKeyboardButton("❌ لغو", callback_data="cancel_state")],
        ])
    else:
        text = (
            "⏳ **ساخت لینک زمان‌دار**\n\n"
            "🕒 مقیاس فعلی: **ساعت**\n\n"
            "لطفاً مدت زمان اعتبار لینک را به **عدد** تایپ و ارسال کنید (مثلاً `2` یا `24`):"
        )
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("🔄 تغییر مقیاس به: دقیقه", callback_data="set_unit_minutes")],
            [InlineKeyboardButton("❌ لغو", callback_data="cancel_state")],
        ])
    return text, kb


async def run_upload_job(item, final_filename, status_msg):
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
            acc = await asyncio.to_thread(pick_best_account, file_size)
            dropbox_path = f"{DROPBOX_FOLDER}/{final_filename}"
            await status_msg.edit_text(f"🚀 **شروع انتقال به اکانت دراپ‌باکس #{acc} ({human_size(file_size)})...**")

            meta = await stream_telegram_to_dropbox(acc, file_id, file_size, dropbox_path, status_msg)
            dbx_id = meta.get("id")
            actual_name = meta.get("name", final_filename)
            if not dbx_id:
                return await status_msg.edit_text("❌ خطا: دراپ‌باکس شناسه معتبری برنگرداند.")

            shared_url = await asyncio.to_thread(dbx_create_or_get_shared_link, acc, dbx_id)
            dbx_direct_dl = set_url_param(shared_url, "dl", "1")

            kb = []
            text = (
                f"✅ **فایل با موفقیت آپلود شد!**\n\n"
                f"☁️ اکانت: **Dropbox #{acc}**\n"
                f"📦 نام: `{actual_name}`\n"
                f"📐 حجم: `{human_size(file_size)}`\n\n"
                f"📥 **لینک مستقیم دراپ‌باکس:**\n`{dbx_direct_dl}`"
            )

            if CUSTOM_DOMAIN:
                cf_dl_link = f"{CUSTOM_DOMAIN}/dl/{acc}/{dbx_id}"
                watch_link = f"{CUSTOM_DOMAIN}/watch/{acc}/{dbx_id}"

                if is_video_file(mime_type, actual_name):
                    kb.append([InlineKeyboardButton("🎬 تماشای آنلاین فیلم (کلودفلر)", url=watch_link)])
                    text += f"\n\n🎬 **تماشای آنلاین (کلودفلر):**\n`{watch_link}`"
                kb.append([InlineKeyboardButton("⚡ دانلود پرسرعت (کلودفلر)", url=cf_dl_link)])
                text += f"\n\n⚡ **دانلود پرسرعت (کلودفلر):**\n`{cf_dl_link}`"

                kb.append([InlineKeyboardButton("📥 لینک مستقیم دراپ‌باکس", url=dbx_direct_dl)])
                kb.append([
                    InlineKeyboardButton("⏳ لینک زمان‌دار", callback_data=f"exp_{acc}_{dbx_id}"),
                    InlineKeyboardButton("🔐 لینک رمزدار", callback_data=f"lock_{acc}_{dbx_id}"),
                ])
            else:
                kb.append([InlineKeyboardButton("📥 لینک مستقیم دراپ‌باکس", url=dbx_direct_dl)])

            kb.append([InlineKeyboardButton("❌ حذف فوری فایل", callback_data=f"del_{acc}_{dbx_id}")])

            await status_msg.delete()
            await app.send_message(
                chat_id,
                text,
                reply_markup=InlineKeyboardMarkup(kb),
                disable_web_page_preview=True,
            )
        except Exception as e:
            await status_msg.edit_text(f"❌ خطای سیستم: `{str(e)}`")
        finally:
            gc.collect()


# =========================
# هندلرهای تلگرام
# =========================
@app.on_message(filters.command("start"))
async def start_command(client, message):
    if not is_admin(message.from_user):
        return await message.reply_text("⛔ این ربات اختصاصی است و شما اجازه دسترسی ندارید.")
    user_state.pop(ADMIN_ID, None)

    def fetch_all_spaces():
        lines = []
        total_used = 0
        total_alloc = 0
        for acc in sorted(ACCOUNTS.keys()):
            info = dbx_get_space_info(acc)
            if info:
                u, a = info
                total_used += u
                total_alloc += a
                lines.append(f"• اکانت #{acc}: آزاد `{human_size(max(a - u, 0))}` از `{human_size(a)}`")
            else:
                lines.append(f"• اکانت #{acc}: ⚠️ خطا در خواندن وضعیت")
        return lines, total_used, total_alloc

    lines, total_used, total_alloc = await asyncio.to_thread(fetch_all_spaces)
    total_free = max(total_alloc - total_used, 0)
    space_block = "\n".join(lines)

    welcome = (
        "👋 **به ربات انتقال مستقیم به دراپ‌باکس (نسخه کلودفلر + مولتی‌اکانت) خوش آمدید!**\n\n"
        f"☁️ **وضعیت فضای اکانت‌ها ({len(ACCOUNTS)} اکانت فعال):**\n"
        f"{space_block}\n"
        f"📊 **مجموع فضای آزاد:** `{human_size(total_free)}` از `{human_size(total_alloc)}`"
    )
    keyboard = ReplyKeyboardMarkup(
        [["📂 لیست فایل‌ها"], ["ℹ️ راهنما", "👤 مشخصات سازنده"]],
        resize_keyboard=True,
    )
    await message.reply_text(welcome, reply_markup=keyboard)


@app.on_message(filters.regex("^ℹ️ راهنما$"))
async def help_handler(client, message):
    if not is_admin(message.from_user):
        return
    await message.reply_text(
        "🚀 **راهنما:**\n"
        "۱. فایل را بفرستید و نام دلخواه را وارد کنید.\n"
        "۲. ربات خودکار اکانتی که بیشترین فضای خالی دارد را انتخاب کرده و استریم آپلود می‌کند.\n"
        "۳. تمام لینک‌های دانلود، تماشای آنلاین، زمان‌دار و رمزدار از طریق **Cloudflare Worker** سرو می‌شوند."
    )


@app.on_message(filters.regex("^👤 مشخصات سازنده$"))
async def creator_handler(client, message):
    if not is_admin(message.from_user):
        return
    await message.reply_text("👤 **مشخصات سازنده:**\n👑 **سازنده:** پارسا صمدی\n📬 **ارتباط:** samadyparsa9@gmail.com")


@app.on_message(filters.regex("^📂 لیست فایل‌ها$"))
async def list_files_handler(client, message):
    if not is_admin(message.from_user):
        return
    status = await message.reply_text("🔍 **در حال خواندن لیست فایل‌ها از تمام اکانت‌ها...**")
    try:
        files = await asyncio.to_thread(dbx_list_all_files)
        if not files:
            return await status.edit_text("📭 **هیچ فایلی در دراپ‌باکس یافت نشد.**")

        buttons = []
        for f in files[:50]:
            acc = f["_acc"]
            size_txt = human_size(f.get("size", 0))
            short_name = f["name"][:24] + ("..." if len(f["name"]) > 24 else "")
            buttons.append([
                InlineKeyboardButton(f"📄 [{acc}] {short_name} ({size_txt})", callback_data=f"manage_{acc}_{f['id']}")
            ])

        await status.delete()
        await message.reply_text(
            "📂 **فایل‌های شما (از حجیم‌ترین به سبک‌ترین):**",
            reply_markup=InlineKeyboardMarkup(buttons),
        )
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

    mime_type = getattr(media, "mime_type", None) or (
        "video/mp4" if message.video else ("audio/mpeg" if message.audio else "application/octet-stream")
    )
    raw_name = getattr(media, "file_name", None) or (
        f"video_{message.id}.mp4" if message.video else (f"audio_{message.id}.mp3" if message.audio else f"file_{message.id}")
    )
    orig_name = os.path.basename(raw_name)
    _, orig_ext = os.path.splitext(orig_name)

    pid = str(message.id)
    if len(pending_files) > 20:
        pending_files.clear()

    pending_files[pid] = {
        "file_id": media.file_id,
        "file_size": file_size,
        "mime_type": mime_type,
        "orig_name": orig_name,
        "orig_ext": orig_ext,
        "chat_id": message.chat.id,
    }
    user_state[ADMIN_ID] = {"mode": "rename", "pid": pid}

    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("✅ ادامه با همین نام", callback_data=f"go_{pid}")],
        [InlineKeyboardButton("❌ لغو", callback_data=f"cancel_{pid}")],
    ])
    await message.reply_text(
        f"📝 **انتخاب نام فایل**\n\n"
        f"📦 نام فعلی: `{orig_name}`\n"
        f"📐 حجم: `{human_size(file_size)}`\n\n"
        f"نام جدید را همینجا تایپ و ارسال کنید *(نیازی به نوشتن پسوند نیست)*، یا روی دکمه ادامه بزنید:",
        reply_markup=kb,
    )


@app.on_message(filters.text & ~filters.command("start"))
async def text_state_handler(client, message):
    if not is_admin(message.from_user):
        return
    txt = message.text.strip()
    if txt in MENU_TEXTS:
        return

    state = user_state.get(ADMIN_ID)
    if not state:
        return await message.reply_text("فایل یا فیلمی بفرستید تا عملیات را شروع کنم.")

    if state["mode"] == "rename":
        pid = state["pid"]
        item = pending_files.pop(pid, None)
        user_state.pop(ADMIN_ID, None)
        if not item:
            return await message.reply_text("❌ این فایل منقضی شده، دوباره بفرستید.")
        final_name = sanitize_filename(txt, item["orig_ext"])
        status_msg = await message.reply_text(f"🛰️ **نام `{final_name}` ثبت شد! در حال شروع...**")
        asyncio.create_task(run_upload_job(item, final_name, status_msg))

    elif state["mode"] == "lock_pw":
        if not CUSTOM_DOMAIN:
            user_state.pop(ADMIN_ID, None)
            return await message.reply_text("⚠️ متغیر `CUSTOM_DOMAIN` (آدرس کلودفلر) تنظیم نشده است.")

        acc = state["acc"]
        dbx_id = state["dbx_id"]
        user_state.pop(ADMIN_ID, None)

        phash = make_pw_hash(acc, dbx_id, txt)
        sig = make_hmac(f"{acc}:{dbx_id}:pw:{phash}")

        dl_locked = f"{CUSTOM_DOMAIN}/dl/{acc}/{dbx_id}?pw={phash}&sig={sig}"
        watch_locked = f"{CUSTOM_DOMAIN}/watch/{acc}/{dbx_id}?pw={phash}&sig={sig}"

        await message.reply_text(
            f"🔐 **لینک رمزدار کلودفلر ساخته شد!**\n\n"
            f"🔑 رمز عبور: `{txt}`\n\n"
            f"⚡ **لینک دانلود رمزدار:**\n`{dl_locked}`\n\n"
            f"🎬 **لینک تماشای آنلاین رمزدار:**\n`{watch_locked}`",
            disable_web_page_preview=True,
        )

    elif state["mode"] == "exp_time":
        if not CUSTOM_DOMAIN:
            user_state.pop(ADMIN_ID, None)
            return await message.reply_text("⚠️ متغیر `CUSTOM_DOMAIN` (آدرس کلودفلر) تنظیم نشده است.")

        num_str = to_english_digits(txt).replace(",", ".")
        try:
            val = float(num_str)
            if val <= 0:
                raise ValueError()
        except ValueError:
            return await message.reply_text("❌ لطفاً فقط یک عدد مثبت و معتبر بفرستید (مثلاً `2` یا `30`).")

        acc = state["acc"]
        dbx_id = state["dbx_id"]
        unit = state["unit"]
        user_state.pop(ADMIN_ID, None)

        seconds = int(val * 60) if unit == "minutes" else int(val * 3600)
        if seconds < 10:
            seconds = 10
        unit_fa = "دقیقه" if unit == "minutes" else "ساعت"
        display_val = int(val) if val.is_integer() else val

        exp = int(time.time()) + seconds
        sig = make_hmac(f"{acc}:{dbx_id}:{exp}")
        dl_exp = f"{CUSTOM_DOMAIN}/dl/{acc}/{dbx_id}?exp={exp}&sig={sig}"
        watch_exp = f"{CUSTOM_DOMAIN}/watch/{acc}/{dbx_id}?exp={exp}&sig={sig}"

        await message.reply_text(
            f"⏳ **لینک زمان‌دار کلودفلر ساخته شد!**\n"
            f"🕒 مدت اعتبار: **{display_val} {unit_fa}**\n\n"
            f"⚡ **لینک دانلود پرسرعت:**\n`{dl_exp}`\n\n"
            f"🎬 **لینک تماشای آنلاین:**\n`{watch_exp}`",
            disable_web_page_preview=True,
        )


@app.on_callback_query(filters.regex(r"^(go_|cancel_|set_unit_)"))
async def handle_state_buttons(client, callback_query):
    if not is_admin(callback_query.from_user):
        return await callback_query.answer("⛔ دسترسی ندارید", show_alert=True)

    data = callback_query.data

    if data == "cancel_state":
        user_state.pop(ADMIN_ID, None)
        await callback_query.answer("لغو شد")
        return await callback_query.message.edit_text("❌ عملیات لغو شد.")

    if data in ("set_unit_minutes", "set_unit_hours"):
        state = user_state.get(ADMIN_ID)
        if not state or state.get("mode") != "exp_time":
            return await callback_query.answer("این فرم منقضی شده است.", show_alert=True)
        new_unit = "minutes" if data == "set_unit_minutes" else "hours"
        state["unit"] = new_unit
        text, kb = build_exp_prompt(new_unit)
        await callback_query.answer("مقیاس تغییر کرد!")
        return await callback_query.message.edit_text(text, reply_markup=kb)

    if data.startswith("cancel_"):
        pid = data.replace("cancel_", "", 1)
        pending_files.pop(pid, None)
        if user_state.get(ADMIN_ID, {}).get("pid") == pid:
            user_state.pop(ADMIN_ID, None)
        await callback_query.answer("لغو شد")
        return await callback_query.message.edit_text("❌ عملیات آپلود این فایل لغو شد.")

    pid = data.replace("go_", "", 1)
    item = pending_files.pop(pid, None)
    if user_state.get(ADMIN_ID, {}).get("pid") == pid:
        user_state.pop(ADMIN_ID, None)
    if not item:
        return await callback_query.answer("این درخواست منقضی شده است.", show_alert=True)

    await callback_query.answer("شروع انتقال...")
    asyncio.create_task(run_upload_job(item, item["orig_name"], callback_query.message))


@app.on_callback_query(filters.regex(r"^(exp_|lock_)"))
async def handle_special_links(client, callback_query):
    if not is_admin(callback_query.from_user):
        return await callback_query.answer("⛔ دسترسی ندارید", show_alert=True)

    if not CUSTOM_DOMAIN:
        return await callback_query.answer("ابتدا متغیر CUSTOM_DOMAIN (آدرس ورکر کلودفلر) را ست کنید.", show_alert=True)

    data = callback_query.data
    parts = data.split("_", 2)
    if len(parts) != 3:
        return await callback_query.answer("فرمت نامعتبر است.", show_alert=True)
    action, acc, dbx_id = parts

    if action == "exp":
        user_state[ADMIN_ID] = {"mode": "exp_time", "acc": acc, "dbx_id": dbx_id, "unit": "hours"}
        text, kb = build_exp_prompt("hours")
        await callback_query.answer()
        await callback_query.message.reply_text(text, reply_markup=kb)

    elif action == "lock":
        user_state[ADMIN_ID] = {"mode": "lock_pw", "acc": acc, "dbx_id": dbx_id}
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
            files = await asyncio.to_thread(dbx_list_all_files)
            if not files:
                return await callback_query.message.edit_text("📭 **هیچ فایلی یافت نشد.**")
            buttons = []
            for f in files[:50]:
                acc = f["_acc"]
                size_txt = human_size(f.get("size", 0))
                short_name = f["name"][:24] + ("..." if len(f["name"]) > 24 else "")
                buttons.append([
                    InlineKeyboardButton(f"📄 [{acc}] {short_name} ({size_txt})", callback_data=f"manage_{acc}_{f['id']}")
                ])
            await callback_query.message.edit_text(
                "📂 **فایل‌های شما (از حجیم‌ترین به سبک‌ترین):**",
                reply_markup=InlineKeyboardMarkup(buttons),
            )
        except Exception as e:
            await callback_query.message.edit_text(f"❌ خطا: `{str(e)}`")
        return

    parts = data.split("_", 2)
    if len(parts) != 3:
        return await callback_query.answer("شناسه نامعتبر", show_alert=True)
    _, acc, dbx_id = parts
    await callback_query.answer()

    buttons = []
    try:
        shared_url = await asyncio.to_thread(dbx_create_or_get_shared_link, acc, dbx_id)
        dbx_direct_dl = set_url_param(shared_url, "dl", "1")
    except Exception:
        dbx_direct_dl = None

    if CUSTOM_DOMAIN:
        buttons.append([InlineKeyboardButton("🎬 تماشای آنلاین (کلودفلر)", url=f"{CUSTOM_DOMAIN}/watch/{acc}/{dbx_id}")])
        buttons.append([InlineKeyboardButton("⚡ دانلود پرسرعت (کلودفلر)", url=f"{CUSTOM_DOMAIN}/dl/{acc}/{dbx_id}")])
    if dbx_direct_dl:
        buttons.append([InlineKeyboardButton("📥 لینک مستقیم دراپ‌باکس", url=dbx_direct_dl)])
    if CUSTOM_DOMAIN:
        buttons.append([
            InlineKeyboardButton("⏳ لینک زمان‌دار", callback_data=f"exp_{acc}_{dbx_id}"),
            InlineKeyboardButton("🔐 لینک رمزدار", callback_data=f"lock_{acc}_{dbx_id}"),
        ])
    buttons.append([InlineKeyboardButton("❌ حذف کامل این فایل", callback_data=f"del_{acc}_{dbx_id}")])
    buttons.append([InlineKeyboardButton("🔙 بازگشت به لیست فایل‌ها", callback_data="back_list")])

    await callback_query.message.edit_text(
        f"🛠️ **مدیریت فایل**\n\n☁️ اکانت: **Dropbox #{acc}**\n🆔 شناسه: `{dbx_id}`",
        reply_markup=InlineKeyboardMarkup(buttons),
    )


@app.on_callback_query(filters.regex(r"^del_"))
async def handle_delete_file(client, callback_query):
    if not is_admin(callback_query.from_user):
        return await callback_query.answer("⛔ دسترسی ندارید", show_alert=True)

    parts = callback_query.data.split("_", 2)
    if len(parts) != 3:
        return await callback_query.answer("شناسه نامعتبر", show_alert=True)
    _, acc, dbx_id = parts

    await callback_query.answer("⏳ در حال حذف فایل...")
    try:
        await asyncio.to_thread(dbx_delete_file, acc, dbx_id)
        buttons = [[InlineKeyboardButton("🔙 بازگشت به لیست فایل‌ها", callback_data="back_list")]]
        await callback_query.message.edit_text(
            f"🗑️ **فایل با موفقیت از اکانت #{acc} حذف شد.**",
            reply_markup=InlineKeyboardMarkup(buttons),
        )
    except Exception as e:
        await callback_query.message.reply_text(f"❌ خطا در حذف: `{str(e)}`")


if __name__ == "__main__":
    print("🚀 Starting health server & Telegram bot (Multi-Dropbox + Cloudflare)...")
    threading.Thread(target=run_web_server, daemon=True).start()
    app.run()
