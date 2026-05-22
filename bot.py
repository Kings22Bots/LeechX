import os
import re
import time
import subprocess
import asyncio
import glob
import random
import aiohttp
import mimetypes
import html as pyhtml
from pyrogram import Client, filters
from pyrogram.types import Message, InlineKeyboardMarkup, InlineKeyboardButton, CallbackQuery
import yt_dlp
import gdown

# Environment Variables from Railway
API_ID = int(os.getenv("API_ID", 27579748))
API_HASH = os.getenv("API_HASH", "d9fe634f57b0b7105d4f531fecd40157")
BOT_TOKEN = os.getenv("BOT_TOKEN", "8934301124:AAHEujpdCPQxcff6HjkDJ3QceTj63kZPQc0")

app = Client("leech_bot", api_id=API_ID, api_hash=API_HASH, bot_token=BOT_TOKEN)

SEMAPHORE = asyncio.Semaphore(5)
GDRIVE_LOCK = asyncio.Lock()
active_tasks = {}
last_update_time = {}

def get_progress_bar(percentage):
    completed = int(percentage // 10)
    return "🟩" * completed + "⬜" * (10 - completed)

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
        
        try:
            text = (
                f"{title}\n"
                f"📁 `{filename}`\n\n"
                f"{bar} **{percentage:.1f}%**\n"
                f"⚡ {current / 1024 / 1024:.1f} MB / {total / 1024 / 1024:.1f} MB" if total > 0 else f"⚡ Loaded: {current / 1024 / 1024:.1f} MB"
            )
            await status_msg.edit_text(text, reply_markup=cancel_markup)
        except Exception:
            pass

def check_cancellation(task_id):
    if active_tasks.get(task_id, {}).get("cancelled"):
        raise Exception("Task was cancelled by user.")

def is_video_stream(file_path):
    """Safely checks for video streams while strictly ignoring images disguised as video codecs."""
    if file_path.lower().endswith(('.jpg', '.jpeg', '.png', '.webp', '.bmp', '.gif')):
        return False
    try:
        cmd = ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=codec_name", "-of", "csv=p=0", file_path]
        res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        codec = res.stdout.strip().lower()
        # Prevent FFmpeg from treating JPEGs/PNGs as video streams
        if codec in ['mjpeg', 'png', 'webp', 'gif', 'bmp']:
            return False
        return len(codec) > 0
    except Exception:
        return False

def get_video_duration(file_path):
    try:
        cmd = ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=noprint_wrappers=1:nokey=1", file_path]
        res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        duration = res.stdout.strip()
        return int(float(duration)) if duration else 0
    except Exception:
        return 0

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

async def download_direct_file(url, output_path, task_id, status_msg, client, attempt_og=True):
    async with aiohttp.ClientSession() as session:
        async with session.get(url, headers={'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)'}) as response:
            response.raise_for_status()
            content_type = response.headers.get('Content-Type', '').split(';')[0]
            
            if 'text/html' in content_type:
                if attempt_og:
                    html_text = await response.text()
                    v_match = re.search(r'property="og:video(?:[:a-zA-Z0-9]+)?"\s+content="([^"]+)"|content="([^"]+)"\s+property="og:video(?:[:a-zA-Z0-9]+)?"', html_text, re.IGNORECASE)
                    i_match = re.search(r'property="og:image(?:[:a-zA-Z0-9]+)?"\s+content="([^"]+)"|content="([^"]+)"\s+property="og:image(?:[:a-zA-Z0-9]+)?"', html_text, re.IGNORECASE)
                    
                    media_url = None
                    if v_match: media_url = v_match.group(1) or v_match.group(2)
                    elif i_match: media_url = i_match.group(1) or i_match.group(2)
                    
                    if media_url:
                        media_url = pyhtml.unescape(media_url)
                        clean_name = media_url.split("?")[0].split("/")[-1]
                        if not clean_name or "." not in clean_name:
                            clean_name = f"extracted_media_{task_id}.bin"
                        new_output = os.path.join(os.path.dirname(output_path), clean_name)
                        await status_msg.edit_text("🔎 **Webpage detected. Ripping direct media link from HTML...**")
                        return await download_direct_file(media_url, new_output, task_id, status_msg, client, attempt_og=False)
                raise Exception("WEBPAGE_DETECTED")
            
            if output_path.endswith('.bin'):
                ext = mimetypes.guess_extension(content_type)
                if ext: output_path = output_path.replace('.bin', ext)
            
            total_size = int(response.headers.get('Content-Length', 0))
            downloaded = 0
            filename = os.path.basename(output_path)
            
            with open(output_path, 'wb') as f:
                async for chunk in response.content.iter_chunked(1024 * 128):
                    check_cancellation(task_id)
                    f.write(chunk)
                    downloaded += len(chunk)
                    await update_progress_ui(task_id, status_msg, "📥 **Downloading direct file...**", filename, downloaded, total_size)
            
            # --- FAKE BINARY DETECTOR ---
            # Catches blocked anti-bot pages disguising themselves as data files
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
            if active_tasks.get(task_id, {}).get("cancelled"): raise Exception("Task Cancelled")
            total = d.get('total_bytes') or d.get('total_bytes_estimate') or 0
            downloaded = d.get('downloaded_bytes', 0)
            name = os.path.basename(d.get('filename', 'Payload'))
            asyncio.run_coroutine_threadsafe(
                update_progress_ui(task_id, status_msg, "📥 **Downloading via Engine...**", name, downloaded, total), client.loop
            )
            
    ydl_opts = {
        'format': 'bestvideo[ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/best/bestimage',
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
            
    try:
        await client.loop.run_in_executor(None, extract)
    except Exception as e:
        if "Task Cancelled" in str(e): 
            raise Exception("Task was cancelled by user.")
            
        err_msg = str(e).lower()
        if "no video" in err_msg or "requested format" in err_msg or "format is not available" in err_msg:
            asyncio.run_coroutine_threadsafe(status_msg.edit_text("🖼 **Image post detected. Extracting high-quality image...**"), client.loop)
            
            ydl_img_opts = {
                'skip_download': True, 
                'writethumbnail': True, 
                'outtmpl': f'{dl_dir}/%(title)s',
            }
            def extract_img():
                with yt_dlp.YoutubeDL(ydl_img_opts) as ydl:
                    ydl.extract_info(url, download=True)
            await client.loop.run_in_executor(None, extract_img)
        else:
            raise e

def gdrive_dl_sync(url, dl_dir):
    match = re.search(r'/d/([a-zA-Z0-9_-]+)', url)
    file_id = match.group(1) if match else None
    if not file_id:
        match = re.search(r'id=([a-zA-Z0-9_-]+)', url)
        file_id = match.group(1) if match else None
        
    cwd = os.getcwd()
    os.chdir(dl_dir)
    try:
        if file_id:
            res = gdown.download(id=file_id, quiet=False)
        else:
            res = gdown.download(url=url, quiet=False)
        if res:
            return os.path.join(cwd, dl_dir, res)
        return None
    finally:
        os.chdir(cwd)

@app.on_callback_query(filters.regex(r"^cancel_(\d+)$"))
async def cancel_handler(client: Client, callback_query: CallbackQuery):
    task_id = int(callback_query.matches[0].group(1))
    if task_id in active_tasks:
        active_tasks[task_id]["cancelled"] = True
        await callback_query.answer("⚠️ Cancellation requested! Stopping operations...", show_alert=True)
    else:
        await callback_query.answer("❌ Task already finished or expired.", show_alert=True)

@app.on_message(filters.regex(r"https?://[^\s]+"))
async def core_leech_processor(client: Client, message: Message):
    url = message.text.strip()
    task_id = message.id
    active_tasks[task_id] = {"cancelled": False}
    
    status_msg = await message.reply_text(
        "⏳ **Queueing task (Max 5 allowed)...**",
        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("❌ Cancel", callback_data=f"cancel_{task_id}")]])
    )
    
    async with SEMAPHORE:
        dl_dir = f"dl_{task_id}"
        os.makedirs(dl_dir, exist_ok=True)
        
        try:
            check_cancellation(task_id)
            await status_msg.edit_text("⚙️ **Processing download path...**", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("❌ Cancel", callback_data=f"cancel_{task_id}")]]))
            
            # --- PATH A: TELEGRAM LINKS ---
            tg_match = re.search(r"t\.me\/(c\/)?([a-zA-Z0-9_]+)\/(\d+)", url)
            if tg_match:
                is_private = tg_match.group(1) is not None
                chat_target = int(f"-100{tg_match.group(2)}") if is_private else tg_match.group(2)
                target_msg_id = int(tg_match.group(3))
                target_msg = await client.get_messages(chat_target, target_msg_id)
                if not target_msg.media: raise Exception("Provided Telegram link contains no media payload.")
                
                async def tg_dl_callback(current, total):
                    check_cancellation(task_id)
                    await update_progress_ui(task_id, status_msg, "📥 **Downloading Telegram file...**", "Telegram_Media", current, total)
                await client.download_media(target_msg, file_name=f"{dl_dir}/", progress=tg_dl_callback)
            
            # --- PATH B: WEB HYBRID ROUTER ---
            else:
                clean_name = url.split("?")[0].split("/")[-1]
                target_output = os.path.join(dl_dir, clean_name if clean_name and "." in clean_name else f"file_{task_id}.bin")
                
                if "drive.google.com" in url or "docs.google.com" in url:
                    await status_msg.edit_text("📥 **Downloading from Google Drive...**")
                    async with GDRIVE_LOCK:
                        video_filename = await client.loop.run_in_executor(None, gdrive_dl_sync, url, dl_dir)
                    if not video_filename:
                        raise Exception("Google Drive download failed. Ensure the link is public.")
                
                elif re.search(r'\.(jpg|jpeg|png|gif|webp|pdf|zip|rar|txt|iso|mp4|mkv)$', url, re.IGNORECASE):
                    await download_direct_file(url, target_output, task_id, status_msg, client)
                
                elif "instagram.com" in url or "pinterest.com" in url:
                    await status_msg.edit_text("📥 **Scraping via gallery-dl...**")
                    cmd = ["gallery-dl", "-d", dl_dir, url]
                    process = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
                    await process.communicate()
                    
                    if not any(os.path.isfile(os.path.join(r, f)) for r, d, files in os.walk(dl_dir) for f in files):
                        await run_ytdl(url, dl_dir, task_id, status_msg, client)
                
                else:
                    try:
                        await run_ytdl(url, dl_dir, task_id, status_msg, client)
                    except Exception as yt_err:
                        if "Task Cancelled" in str(yt_err): raise Exception("Task was cancelled by user.")
                        try:
                            await download_direct_file(url, target_output, task_id, status_msg, client)
                        except Exception as dl_err:
                            if "WEBPAGE_DETECTED" in str(dl_err):
                                raise Exception(f"Failed to scrape site: {str(yt_err)}")
                            raise dl_err

            # --- MULTI-FILE UPLOAD LOOP ---
            actual_files = []
            for root, dirs, files in os.walk(dl_dir):
                for f in files:
                    if not f.endswith(('.part', '.aria2', '.ytdl', '.sqlite3', '.json')):
                        actual_files.append(os.path.join(root, f))
            
            actual_files.sort()
            total_files = len(actual_files)
            
            if total_files == 0:
                raise FileNotFoundError("Engine failed to extract media or link is invalid.")

            for idx, file_path in enumerate(actual_files, 1):
                check_cancellation(task_id)
                base_name, ext = os.path.splitext(file_path)

                if ext.lower() == ".webm":
                    new_path = base_name + ".mp4"
                    os.rename(file_path, new_path)
                    file_path = new_path
                    base_name, ext = os.path.splitext(file_path)
                
                is_img = file_path.lower().endswith((".jpg", ".jpeg", ".png", ".webp", ".bmp", ".gif"))
                is_vid = False if is_img else is_video_stream(file_path)
                
                final_thumb = None
                vid_duration = 0
                telegram_thumb = f"{base_name}_hq_thumb.jpg"
                
                if is_vid or file_path.lower().endswith(".mp4"):
                    check_cancellation(task_id)
                    vid_duration = get_video_duration(file_path) 
                    await status_msg.edit_text(f"🖼 **Extracting preview for File {idx}/{total_files}...**")
                    if extract_random_hq_thumbnail(file_path, telegram_thumb, vid_duration):
                        final_thumb = telegram_thumb

                display_name = os.path.basename(file_path)
                
                async def upload_callback(current, total):
                    check_cancellation(task_id)
                    title = f"📤 **Uploading File {idx} of {total_files}...**"
                    await update_progress_ui(task_id, status_msg, title, display_name, current, total)

                # --- NEW STRICT UPLOAD ROUTER ---
                if is_img:
                    await client.send_photo(
                        chat_id=message.chat.id,
                        photo=file_path,
                        progress=upload_callback
                        # Note: No caption passed here, as requested!
                    )
                elif is_vid or file_path.lower().endswith((".mp4", ".mkv")):
                    await client.send_video(
                        chat_id=message.chat.id,
                        video=file_path,
                        caption=f"🎬 **File {idx}/{total_files}:** `{display_name}`",
                        thumb=final_thumb,
                        duration=vid_duration,
                        supports_streaming=True,
                        progress=upload_callback
                    )
                else:
                    await client.send_document(
                        chat_id=message.chat.id,
                        document=file_path,
                        caption=f"📁 **File {idx}/{total_files}:** `{display_name}`",
                        progress=upload_callback
                    )
                
                os.remove(file_path)

            await status_msg.delete()

        except Exception as e:
            try:
                error_text = str(e).replace("WEBPAGE_DETECTED", "This link points to a webpage, not a direct file.")
                await status_msg.edit_text(f"❌ **Task Halted:**\n`{error_text}`")
            except Exception:
                pass
        finally:
            active_tasks.pop(task_id, None)
            subprocess.run(["rm", "-rf", dl_dir])

if __name__ == "__main__":
    print("Ultimate Hybrid Bot Live (Fixed Images + No Fake Bins).")
    app.run()
