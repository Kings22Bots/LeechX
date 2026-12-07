import os
import re
import time
import shutil
import inspect
import subprocess
import asyncio
import random
import aiohttp
import mimetypes
import zipfile
import html as pyhtml
from pyrogram import Client, filters
from pyrogram.types import Message, InlineKeyboardMarkup, InlineKeyboardButton, CallbackQuery
import yt_dlp
import gdown

# Environment Variables from Railway
API_ID = int(os.getenv("API_ID", 30026101))
API_HASH = os.getenv("API_HASH", "2c198680b45fe003e610bb49f57ae16f")
BOT_TOKEN = os.getenv("BOT_TOKEN", "9124810230:AAGthY1ObCJLsMNI8reoMskch0JVuWd4tl8")

app = Client("leech_bot", api_id=API_ID, api_hash=API_HASH, bot_token=BOT_TOKEN)

SEMAPHORE = asyncio.Semaphore(5)
GDRIVE_LOCK = asyncio.Lock()
active_tasks = {}
last_update_time = {}

# Safely under Telegram Bot API's 2 GB upload cap
MAX_TG_SIZE = 1900 * 1024 * 1024        # 1.90 GiB (~1.99 GB) for binary splits
FFMPEG_SPLIT_SIZE = 1850 * 1024 * 1024  # Leaves headroom for MP4 moov atom

def get_progress_bar(percentage):
    completed = int(percentage // 10)
    return "🟩" * completed + "⬜" * (10 - completed)

async def safe_edit(status_msg, text, reply_markup=None):
    try:
        await status_msg.edit_text(text, reply_markup=reply_markup)
    except Exception:
        pass

async def update_progress_ui(task_id, status_msg, title, filename, current, total):
    now = time.time()
    msg_id = status_msg.id
    if msg_id not in last_update_time or (now - last_update_time[msg_id]) > 4:
        last_update_time[msg_id] = now
        percentage = (current / total) * 100 if total > 0 else 0
        bar = get_progress_bar(percentage) if total > 0 else "⚙️ Processing..."

        cancel_markup = InlineKeyboardMarkup([
            [InlineKeyboardButton("❌ Cancel Task", callback_data=f"cancel_{task_id}")]
        ])

        text = (
            f"{title}\n"
            f"📁 `{filename}`\n\n"
            f"{bar} **{percentage:.1f}%**\n"
            + (
                f"⚡ {current / 1024 / 1024:.1f} MB / {total / 1024 / 1024:.1f} MB"
                if total > 0
                else f"⚡ Loaded: {current / 1024 / 1024:.1f} MB"
            )
        )
        await safe_edit(status_msg, text, reply_markup=cancel_markup)

def check_cancellation(task_id):
    if active_tasks.get(task_id, {}).get("cancelled"):
        raise Exception("Task was cancelled by user.")

def is_binary_part(file_path):
    return bool(re.search(r"\.part\d+$", file_path, re.IGNORECASE))

def is_video_stream(file_path):
    if is_binary_part(file_path) or file_path.lower().endswith(('.jpg', '.jpeg', '.png', '.webp', '.bmp', '.gif')):
        return False
    try:
        cmd = ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=codec_name", "-of", "csv=p=0", file_path]
        res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        codec = res.stdout.strip().lower()
        if codec in ['mjpeg', 'png', 'webp', 'gif', 'bmp']:
            return False
        return len(codec) > 0
    except Exception:
        return False

def get_video_duration_float(file_path):
    try:
        cmd = ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=noprint_wrappers=1:nokey=1", file_path]
        res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        duration = res.stdout.strip()
        return float(duration) if duration else 0.0
    except Exception:
        return 0.0

def get_video_duration(file_path):
    return int(get_video_duration_float(file_path))

def extract_random_hq_thumbnail(video_path, output_thumb, duration):
    try:
        ss_time = random.uniform(duration * 0.1, duration * 0.9) if duration > 5 else 1
        command_ffmpeg = [
            "ffmpeg", "-ss", str(ss_time), "-i", video_path,
            "-vframes", "1", "-q:v", "2",
            "-vf", "scale=w=320:h=320:force_original_aspect_ratio=decrease",
            output_thumb, "-y"
        ]
        subprocess.run(command_ffmpeg, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)
        return os.path.exists(output_thumb)
    except Exception:
        return False

# --- LARGE FILE SPLITTERS (>2GB) ---
def split_file_binary(file_path, task_id, chunk_size=MAX_TG_SIZE):
    parts = []
    part_num = 1
    buffer_size = 8 * 1024 * 1024  # 8 MB read buffer to keep RAM usage low

    with open(file_path, "rb") as src:
        while True:
            check_cancellation(task_id)
            part_path = f"{file_path}.part{part_num:03d}"
            written = 0
            with open(part_path, "wb") as dst:
                while written < chunk_size:
                    check_cancellation(task_id)
                    data = src.read(min(buffer_size, chunk_size - written))
                    if not data:
                        break
                    dst.write(data)
                    written += len(data)
            if written == 0:
                os.remove(part_path)
                break
            parts.append(part_path)
            part_num += 1
            if written < chunk_size:
                break
    return parts

def split_video_ffmpeg(file_path, task_id, max_size=FFMPEG_SPLIT_SIZE):
    total_duration = get_video_duration_float(file_path)
    if total_duration <= 0:
        return None

    base_name, ext = os.path.splitext(file_path)
    if ext.lower() not in (".mp4", ".mkv", ".mov", ".ts"):
        ext = ".mp4"

    parts = []
    current_start = 0.0
    part_num = 1

    while current_start < total_duration - 1.0:
        check_cancellation(task_id)
        part_path = f"{base_name}_part{part_num:02d}{ext}"
        cmd = [
            "ffmpeg", "-y",
            "-ss", str(current_start),
            "-i", file_path,
            "-fs", str(max_size),
            "-c", "copy",
            "-map", "0:v?", "-map", "0:a?",
            "-avoid_negative_ts", "make_zero",
            part_path
        ]
        res = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        if (
            res.returncode != 0
            or not os.path.exists(part_path)
            or os.path.getsize(part_path) == 0
            or os.path.getsize(part_path) > MAX_TG_SIZE
        ):
            for p in parts:
                if os.path.exists(p):
                    os.remove(p)
            if os.path.exists(part_path):
                os.remove(part_path)
            return None

        part_dur = get_video_duration_float(part_path)
        if part_dur <= 1.0:
            os.remove(part_path)
            if not parts:
                return None
            break

        parts.append(part_path)
        current_start += part_dur
        part_num += 1

    return parts if parts else None

async def download_direct_file(url, output_path, task_id, status_msg, client, attempt_og=True):
    # Disable total timeout so >2GB files never drop mid-download
    timeout = aiohttp.ClientTimeout(total=None, sock_connect=60, sock_read=300)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.get(url, headers={'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)'}) as response:
            response.raise_for_status()
            content_type = response.headers.get('Content-Type', '').split(';')[0]

            if 'text/html' in content_type:
                if attempt_og:
                    html_text = await response.text()
                    v_match = re.search(r'property="og:video(?:[:a-zA-Z0-9]+)?"\s+content="([^"]+)"|content="([^"]+)"\s+property="og:video(?:[:a-zA-Z0-9]+)?"', html_text, re.IGNORECASE)
                    i_match = re.search(r'property="og:image(?:[:a-zA-Z0-9]+)?"\s+content="([^"]+)"|content="([^"]+)"\s+property="og:image(?:[:a-zA-Z0-9]+)?"', html_text, re.IGNORECASE)

                    media_url = None
                    if v_match:
                        media_url = v_match.group(1) or v_match.group(2)
                    elif i_match:
                        media_url = i_match.group(1) or i_match.group(2)

                    if media_url:
                        media_url = pyhtml.unescape(media_url)
                        clean_name = media_url.split("?")[0].split("/")[-1]
                        if not clean_name or "." not in clean_name:
                            clean_name = f"extracted_media_{task_id}.bin"
                        new_output = os.path.join(os.path.dirname(output_path), clean_name)
                        await safe_edit(status_msg, "🔎 **Webpage detected. Ripping direct media link from HTML...**")
                        return await download_direct_file(media_url, new_output, task_id, status_msg, client, attempt_og=False)
                raise Exception("WEBPAGE_DETECTED")

            if output_path.endswith('.bin'):
                ext = mimetypes.guess_extension(content_type)
                if ext:
                    output_path = output_path.replace('.bin', ext)

            total_size = int(response.headers.get('Content-Length', 0))
            downloaded = 0
            filename = os.path.basename(output_path)

            with open(output_path, 'wb') as f:
                async for chunk in response.content.iter_chunked(1024 * 512):
                    check_cancellation(task_id)
                    f.write(chunk)
                    downloaded += len(chunk)
                    await update_progress_ui(task_id, status_msg, "📥 **Downloading direct file...**", filename, downloaded, total_size)

            if output_path.endswith('.bin'):
                with open(output_path, 'rb') as f:
                    head = f.read(100).lower()
                if b'<!doctype html' in head or b'<html' in head:
                    os.remove(output_path)
                    raise Exception("WEBPAGE_DETECTED")

            return output_path

async def run_ytdl(url, dl_dir, task_id, status_msg, client):
    def ytdl_hook(d):
        if d['status'] == 'downloading':
            if active_tasks.get(task_id, {}).get("cancelled"):
                raise Exception("Task Cancelled")
            total = d.get('total_bytes') or d.get('total_bytes_estimate') or 0
            downloaded = d.get('downloaded_bytes', 0)
            name = os.path.basename(d.get('filename', 'Payload'))
            asyncio.run_coroutine_threadsafe(
                update_progress_ui(task_id, status_msg, "📥 **Downloading via yt-dlp...**", name, downloaded, total),
                client.loop
            )

    ydl_opts = {
        'format': 'bestvideo[ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/best',
        'merge_output_format': 'mp4',
        'outtmpl': f'{dl_dir}/%(title)s.%(ext)s',
        'progress_hooks': [ytdl_hook],
        'restrictfilenames': True,
        'writethumbnail': False,
        'cookiefile': None,
        'external_downloader': 'aria2c',
        'external_downloader_args': ['--min-split-size=1M', '--max-connection-per-server=16', '--split=16']
    }

    def extract():
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            ydl.extract_info(url, download=True)

    await client.loop.run_in_executor(None, extract)

def gdrive_dl_sync(url, dl_dir):
    cwd = os.getcwd()
    os.chdir(dl_dir)
    try:
        if "/folders/" in url or "folderview" in url:
            if not hasattr(gdown, "download_folder"):
                raise Exception("Installed gdown version is too old for folder downloads. Upgrade gdown>=5.2.0.")
            params = inspect.signature(gdown.download_folder).parameters
            kwargs = {"url": url, "quiet": False}
            if "use_cookies" in params:
                kwargs["use_cookies"] = False
            if "remaining_ok" in params:
                kwargs["remaining_ok"] = True
            res = gdown.download_folder(**kwargs)
            return dl_dir if res else None
        else:
            match = re.search(r'/d/([a-zA-Z0-9_-]+)', url)
            file_id = match.group(1) if match else None
            if not file_id:
                match = re.search(r'id=([a-zA-Z0-9_-]+)', url)
                file_id = match.group(1) if match else None

            params = inspect.signature(gdown.download).parameters
            kwargs = {"quiet": False}

            if file_id:
                if "id" in params:
                    kwargs["id"] = file_id
                else:
                    kwargs["url"] = f"https://drive.google.com/uc?id={file_id}"
            else:
                kwargs["url"] = url
                if "fuzzy" in params:
                    kwargs["fuzzy"] = True

            res = gdown.download(**kwargs)
            if res:
                return os.path.join(dl_dir, res)
            return None
    finally:
        os.chdir(cwd)

async def download_from_url(url, dl_dir, task_id, status_msg, client):
    tg_match = re.search(r"t\.me\/(c\/)?([a-zA-Z0-9_]+)\/(\d+)", url)
    if tg_match:
        is_private = tg_match.group(1) is not None
        chat_target = int(f"-100{tg_match.group(2)}") if is_private else tg_match.group(2)
        target_msg_id = int(tg_match.group(3))
        target_msg = await client.get_messages(chat_target, target_msg_id)
        if not target_msg.media:
            raise Exception("Provided Telegram link contains no media payload.")

        async def tg_dl_callback(current, total):
            check_cancellation(task_id)
            await update_progress_ui(task_id, status_msg, "📥 **Downloading Telegram file...**", "Telegram_Media", current, total)

        await client.download_media(target_msg, file_name=f"{dl_dir}/", progress=tg_dl_callback)
        return

    clean_name = url.split("?")[0].split("/")[-1]
    target_output = os.path.join(dl_dir, clean_name if clean_name and "." in clean_name else f"file_{task_id}.bin")

    if "drive.google.com" in url or "docs.google.com" in url:
        await safe_edit(status_msg, "📥 **Downloading from Google Drive...**")
        async with GDRIVE_LOCK:
            result = await client.loop.run_in_executor(None, gdrive_dl_sync, url, dl_dir)
        if not result:
            raise Exception("Google Drive download failed. Ensure the link is public.")

    elif re.search(r'\.(jpg|jpeg|png|gif|webp|pdf|zip|rar|7z|tar|gz|txt|iso|mp4|mkv|mov|avi)$', url.split("?")[0], re.IGNORECASE):
        await download_direct_file(url, target_output, task_id, status_msg, client)

    else:
        try:
            await run_ytdl(url, dl_dir, task_id, status_msg, client)
        except Exception as yt_err:
            if "Task Cancelled" in str(yt_err):
                raise Exception("Task was cancelled by user.")

            err_msg = str(yt_err).lower()
            if any(k in err_msg for k in ("no video", "requested format", "format is not available", "unsupported url")):
                await safe_edit(status_msg, "🖼 **Image/Carousel detected! Extracting via gallery-dl...**")
                cmd = ["gallery-dl", "-d", dl_dir, url]
                process = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
                await process.communicate()

                if not any(os.path.isfile(os.path.join(r, f)) for r, _, files in os.walk(dl_dir) for f in files):
                    try:
                        await download_direct_file(url, target_output, task_id, status_msg, client)
                    except Exception as dl_err:
                        if "WEBPAGE_DETECTED" in str(dl_err):
                            raise Exception("The site blocked the bot. (Account or Cookie required).")
                        raise dl_err
            else:
                raise Exception(f"Video extraction failed: {str(yt_err)}")

# --- SINGLE FILE UPLOAD HELPER ---
async def upload_single_file(client, message, file_path, label_prefix, task_id, status_msg):
    check_cancellation(task_id)
    base_name, ext = os.path.splitext(file_path)

    if ext.lower() == ".webm":
        new_path = base_name + ".mp4"
        os.rename(file_path, new_path)
        file_path = new_path
        base_name, ext = os.path.splitext(file_path)

    force_doc = is_binary_part(file_path)
    is_img = False if force_doc else file_path.lower().endswith((".jpg", ".jpeg", ".png", ".webp", ".bmp", ".gif"))
    is_vid = False if (force_doc or is_img) else is_video_stream(file_path)

    final_thumb = None
    vid_duration = 0
    telegram_thumb = f"{base_name}_hq_thumb.jpg"

    try:
        if is_vid or (not force_doc and file_path.lower().endswith(".mp4")):
            check_cancellation(task_id)
            vid_duration = get_video_duration(file_path)
            await safe_edit(status_msg, f"🖼 **Extracting preview for {label_prefix}...**")
            if extract_random_hq_thumbnail(file_path, telegram_thumb, vid_duration):
                final_thumb = telegram_thumb

        display_name = os.path.basename(file_path)

        async def upload_callback(current, total):
            check_cancellation(task_id)
            await update_progress_ui(task_id, status_msg, f"📤 **Uploading {label_prefix}...**", display_name, current, total)

        if is_img:
            await client.send_photo(
                chat_id=message.chat.id,
                photo=file_path,
                progress=upload_callback
            )
        elif is_vid or (not force_doc and file_path.lower().endswith((".mp4", ".mkv"))):
            await client.send_video(
                chat_id=message.chat.id,
                video=file_path,
                caption=f"🎬 **{label_prefix}:** `{display_name}`",
                thumb=final_thumb,
                duration=vid_duration,
                supports_streaming=True,
                progress=upload_callback
            )
        else:
            await client.send_document(
                chat_id=message.chat.id,
                document=file_path,
                caption=f"📁 **{label_prefix}:** `{display_name}`",
                progress=upload_callback
            )
    finally:
        if os.path.exists(file_path):
            os.remove(file_path)
        if final_thumb and os.path.exists(final_thumb):
            os.remove(final_thumb)

# --- REUSABLE UPLOAD + AUTO-SPLIT PIPELINE ---
async def process_and_upload_files(client, message, dl_dir, task_id, status_msg):
    actual_files = []
    for root, _, files in os.walk(dl_dir):
        if "__MACOSX" in root:
            continue
        for f in files:
            if f == ".DS_Store" or f.endswith(('.part', '.aria2', '.ytdl', '.sqlite3', '.json')):
                continue
            actual_files.append(os.path.join(root, f))

    actual_files.sort()
    total_files = len(actual_files)

    if total_files == 0:
        raise FileNotFoundError("Engine failed to extract media or the link/folder is empty.")

    for idx, file_path in enumerate(actual_files, 1):
        check_cancellation(task_id)
        file_size = os.path.getsize(file_path)
        display_name = os.path.basename(file_path)

        if file_size > MAX_TG_SIZE:
            size_gb = file_size / (1024 ** 3)
            await safe_edit(
                status_msg,
                f"✂️ **File {idx}/{total_files} is {size_gb:.2f} GB (>2 GB limit).**\n"
                f"📁 `{display_name}`\nSplitting into parts..."
            )

            parts = None
            if is_video_stream(file_path) or file_path.lower().endswith((".mp4", ".mkv", ".mov", ".webm")):
                parts = await client.loop.run_in_executor(None, split_video_ffmpeg, file_path, task_id)

            if not parts:
                parts = await client.loop.run_in_executor(None, split_file_binary, file_path, task_id)

            # Remove original oversized file immediately to reclaim disk space
            if os.path.exists(file_path):
                os.remove(file_path)

            total_parts = len(parts)
            for p_idx, part_path in enumerate(parts, 1):
                label = f"File {idx}/{total_files} (Part {p_idx}/{total_parts})"
                await upload_single_file(client, message, part_path, label, task_id, status_msg)
        else:
            label = f"File {idx}/{total_files}"
            await upload_single_file(client, message, file_path, label, task_id, status_msg)

    try:
        await status_msg.delete()
    except Exception:
        pass

@app.on_callback_query(filters.regex(r"^cancel_(\d+)$"))
async def cancel_handler(client: Client, callback_query: CallbackQuery):
    task_id = int(callback_query.matches[0].group(1))
    if task_id in active_tasks:
        active_tasks[task_id]["cancelled"] = True
        await callback_query.answer("⚠️ Cancellation requested! Stopping operations...", show_alert=True)
    else:
        await callback_query.answer("❌ Task already finished or expired.", show_alert=True)

# --- UNZIP COMMAND (SUPPORTS REPLY TO ZIP OR /unzip <url>) ---
@app.on_message(filters.command("unzip"))
async def unzip_handler(client: Client, message: Message):
    url_match = re.search(r"https?://[^\s]+", message.text or "")
    has_reply_zip = (
        message.reply_to_message
        and message.reply_to_message.document
        and (message.reply_to_message.document.file_name or "").lower().endswith(".zip")
    )

    if not url_match and not has_reply_zip:
        await message.reply_text("❌ **Usage:** Reply to a `.zip` file with `/unzip` or send `/unzip <direct_or_gdrive_link>`")
        return

    task_id = message.id
    active_tasks[task_id] = {"cancelled": False}

    status_msg = await message.reply_text(
        "⏳ **Queueing unzip task...**",
        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("❌ Cancel", callback_data=f"cancel_{task_id}")]])
    )

    async with SEMAPHORE:
        dl_dir = os.path.abspath(f"dl_{task_id}")
        extract_dir = os.path.join(dl_dir, "extracted")
        os.makedirs(extract_dir, exist_ok=True)

        try:
            check_cancellation(task_id)

            if url_match:
                await download_from_url(url_match.group(0), dl_dir, task_id, status_msg, client)
            else:
                doc = message.reply_to_message.document
                await safe_edit(status_msg, "📥 **Downloading zip file to server...**")

                async def tg_dl_callback(current, total):
                    check_cancellation(task_id)
                    await update_progress_ui(task_id, status_msg, "📥 **Downloading Zip...**", doc.file_name, current, total)

                await client.download_media(
                    message.reply_to_message,
                    file_name=os.path.join(dl_dir, doc.file_name),
                    progress=tg_dl_callback
                )

            zip_files = []
            for r, _, files in os.walk(dl_dir):
                if r.startswith(extract_dir):
                    continue
                for f in files:
                    full_path = os.path.join(r, f)
                    if f.lower().endswith(".zip") or zipfile.is_zipfile(full_path):
                        zip_files.append(full_path)

            if not zip_files:
                raise Exception("No .zip archive found to extract.")

            await safe_edit(status_msg, f"🗜 **Unzipping {len(zip_files)} archive(s)...**")

            def extract_all_zips():
                for zp in zip_files:
                    check_cancellation(task_id)
                    with zipfile.ZipFile(zp, 'r') as zip_ref:
                        zip_ref.extractall(extract_dir)
                    os.remove(zp)

            await client.loop.run_in_executor(None, extract_all_zips)
            await process_and_upload_files(client, message, extract_dir, task_id, status_msg)

        except Exception as e:
            await safe_edit(status_msg, f"❌ **Task Halted:**\n`{str(e)}`")
        finally:
            active_tasks.pop(task_id, None)
            shutil.rmtree(dl_dir, ignore_errors=True)

# --- CORE LINK LEECH HANDLER ---
@app.on_message(filters.regex(r"https?://[^\s]+") & ~filters.command("unzip"))
async def core_leech_processor(client: Client, message: Message):
    url = re.search(r"https?://[^\s]+", message.text).group(0)
    task_id = message.id
    active_tasks[task_id] = {"cancelled": False}

    status_msg = await message.reply_text(
        "⏳ **Queueing task (Max 5 allowed)...**",
        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("❌ Cancel", callback_data=f"cancel_{task_id}")]])
    )

    async with SEMAPHORE:
        dl_dir = os.path.abspath(f"dl_{task_id}")
        os.makedirs(dl_dir, exist_ok=True)

        try:
            check_cancellation(task_id)
            await safe_edit(
                status_msg,
                "⚙️ **Processing download path...**",
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("❌ Cancel", callback_data=f"cancel_{task_id}")]])
            )

            await download_from_url(url, dl_dir, task_id, status_msg, client)
            await process_and_upload_files(client, message, dl_dir, task_id, status_msg)

        except Exception as e:
            error_text = str(e).replace("WEBPAGE_DETECTED", "This link points to a webpage, not a direct file.")
            await safe_edit(status_msg, f"❌ **Task Halted:**\n`{error_text}`")
        finally:
            active_tasks.pop(task_id, None)
            shutil.rmtree(dl_dir, ignore_errors=True)

if __name__ == "__main__":
    print("Ultimate Leech Bot Live (Google Drive, /unzip, X, Instagram, YouTube, Direct Links, >2GB Auto-Split).")
    app.run()
