import os
import re
import time
import subprocess
import asyncio
import glob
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
selection_tasks = {}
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
    if file_path.lower().endswith(('.jpg', '.jpeg', '.png', '.webp', '.bmp', '.gif')):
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
            
            if output_path.endswith('.bin'):
                with open(output_path, 'rb') as f:
                    head = f.read(100).lower()
                if b'<!doctype html' in head or b'<html' in head:
                    os.remove(output_path)
                    raise Exception("WEBPAGE_DETECTED")
                    
            return output_path

async def run_ytdl(url, dl_dir, task_id, status_msg, client, ytdl_format=None):
    def ytdl_hook(d):
        if d['status'] == 'downloading':
            if active_tasks.get(task_id, {}).get("cancelled"): raise Exception("Task Cancelled")
            total = d.get('total_bytes') or d.get('total_bytes_estimate') or 0
            downloaded = d.get('downloaded_bytes', 0)
            name = os.path.basename(d.get('filename', 'Payload'))
            asyncio.run_coroutine_threadsafe(
                update_progress_ui(task_id, status_msg, "📥 **Downloading via yt-dlp...**", name, downloaded, total), client.loop
            )
            
    final_format = ytdl_format if ytdl_format else 'bestvideo[ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/best'
    
    ydl_opts = {
        'format': final_format,
        'merge_output_format': 'mp4',
        'outtmpl': f'{dl_dir}/%(title)s.%(ext)s',
        'progress_hooks': [ytdl_hook],
        'restrictfilenames': True,
        'writethumbnail': False,
        'cookiefile': None,
        # FIX: Force native downloader for m3u8 to prevent aria2c from corrupting timestamps
        'external_downloader': {'default': 'aria2c', 'm3u8': 'native'},
        'external_downloader_args': {'default': ['--min-split-size=1M', '--max-connection-per-server=16', '--split=16']}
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
            res = gdown.download_folder(url=url, quiet=False, use_cookies=False)
            return dl_dir if res else None
        else:
            match = re.search(r'/d/([a-zA-Z0-9_-]+)', url)
            file_id = match.group(1) if match else None
            if not file_id:
                match = re.search(r'id=([a-zA-Z0-9_-]+)', url)
                file_id = match.group(1) if match else None
                
            if file_id:
                res = gdown.download(id=file_id, quiet=False)
            else:
                res = gdown.download(url=url, quiet=False)
            if res:
                return os.path.join(cwd, dl_dir, res)
            return None
    finally:
        os.chdir(cwd)

async def process_and_upload_files(client, message, dl_dir, task_id, status_msg):
    actual_files = []
    for root, dirs, files in os.walk(dl_dir):
        for f in files:
            if not f.endswith(('.part', '.aria2', '.ytdl', '.sqlite3', '.json')):
                actual_files.append(os.path.join(root, f))
    
    actual_files.sort()
    total_files = len(actual_files)
    
    if total_files == 0:
        raise FileNotFoundError("Engine failed to extract media or the link/folder is empty.")

    for idx, file_path in enumerate(actual_files, 1):
        check_cancellation(task_id)
        base_name, ext = os.path.splitext(file_path)
        
        is_img = file_path.lower().endswith((".jpg", ".jpeg", ".png", ".webp", ".bmp", ".gif"))
        is_vid = False if is_img else is_video_stream(file_path)
        
        # --- FFmpeg FASTSTART & TIMELINE FIX ---
        # Apply faststart and fix timestamp gaps before uploading so Telegram can seek
        if is_vid or ext.lower() in [".mp4", ".mkv", ".webm"]:
            check_cancellation(task_id)
            await status_msg.edit_text(f"⚙️ **Optimizing video stream for Telegram (Fixing seekbar)...**")
            fixed_path = os.path.join(os.path.dirname(file_path), f"opt_{os.path.basename(file_path)}")
            
            remux_cmd = [
                "ffmpeg", "-hide_banner", "-loglevel", "error",
                "-i", file_path,
                "-c", "copy",                 # Copy video/audio without re-encoding
                "-movflags", "+faststart",    # Move MOOV atom to the front
                "-fflags", "+genpts",         # Generate missing PTS timestamps
                fixed_path, "-y"
            ]
            
            try:
                proc = await asyncio.create_subprocess_exec(*remux_cmd)
                await proc.communicate()
                # If remux succeeds, swap out the file paths
                if proc.returncode == 0 and os.path.exists(fixed_path):
                    os.remove(file_path)
                    file_path = fixed_path
                    base_name, ext = os.path.splitext(file_path)
            except Exception:
                pass # If it fails (incompatible codecs), safely fallback to original file
        # ---------------------------------------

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
        
        def make_upload_callback(current_idx, total_count, name):
            async def upload_callback(current, total):
                check_cancellation(task_id)
                title = f"📤 **Uploading File {current_idx} of {total_count}...**"
                await update_progress_ui(task_id, status_msg, title, name, current, total)
            return upload_callback

        cb = make_upload_callback(idx, total_files, display_name)

        if is_img:
            await client.send_photo(chat_id=message.chat.id, photo=file_path, progress=cb)
        elif is_vid or file_path.lower().endswith((".mp4", ".mkv")):
            await client.send_video(
                chat_id=message.chat.id, video=file_path, caption=f"🎬 **File {idx}/{total_files}:** `{display_name}`",
                thumb=final_thumb, duration=vid_duration, supports_streaming=True, progress=cb
            )
        else:
            await client.send_document(
                chat_id=message.chat.id, document=file_path, caption=f"📁 **File {idx}/{total_files}:** `{display_name}`", progress=cb
            )
        os.remove(file_path)

    await status_msg.delete()

@app.on_callback_query(filters.regex(r"^cancel_(\d+)$"))
async def cancel_handler(client: Client, callback_query: CallbackQuery):
    task_id = int(callback_query.matches[0].group(1))
    if task_id in active_tasks:
        active_tasks[task_id]["cancelled"] = True
        await callback_query.answer("⚠️ Cancellation requested! Stopping operations...", show_alert=True)
    else:
        await callback_query.answer("❌ Task already finished or expired.", show_alert=True)


# --- FORMAT SELECTION LOGIC ---
def extract_video_formats(url):
    ydl_opts = {'quiet': True, 'no_warnings': True}
    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(url, download=False)
        
    formats = info.get('formats', [])
    title = info.get('title', 'Extracted Video')
    
    format_list = []
    seen_keys = set()
    
    # Sort for best quality picking
    formats.sort(key=lambda f: (
        f.get('height') or 0,
        f.get('fps') or 0,
        f.get('acodec') != 'none',
        f.get('filesize') or f.get('filesize_approx') or 0
    ), reverse=True)
    
    for f in formats:
        h = f.get('height')
        if not h: continue
        if f.get('vcodec') == 'none': continue 
        
        fps = f.get('fps', 0)
        res_key = f"{h}p_{fps}"
        
        if res_key not in seen_keys:
            seen_keys.add(res_key)
            
            size_bytes = f.get('filesize') or f.get('filesize_approx') or 0
            size_str = f"{size_bytes / (1024*1024):.1f} MB" if size_bytes > 0 else "N/A"
            
            v_id = f.get('format_id')
            has_audio = f.get('acodec') != 'none'
            download_format = v_id if has_audio else f"{v_id}+bestaudio/best"
            
            format_list.append({
                'res': f"{h}p",
                'fps': fps,
                'size_str': size_str,
                'format_str': download_format
            })
            
    # Include an explicit audio-only extraction if available
    audio_formats = [f for f in formats if f.get('vcodec') == 'none' and f.get('acodec') != 'none']
    if audio_formats:
        best_audio = sorted(audio_formats, key=lambda x: x.get('filesize') or x.get('filesize_approx') or 0, reverse=True)[0]
        size_bytes = best_audio.get('filesize') or best_audio.get('filesize_approx') or 0
        size_str = f"{size_bytes / (1024*1024):.1f} MB" if size_bytes else "N/A"
        format_list.append({
            'res': "🎵 Audio Only",
            'fps': 0,
            'size_str': size_str,
            'format_str': 'bestaudio/best'
        })
        
    return format_list, title

@app.on_callback_query(filters.regex(r"^dlfmt_(\d+)_(\d+)$"))
async def format_selection_handler(client: Client, callback_query: CallbackQuery):
    task_id = int(callback_query.matches[0].group(1))
    idx = int(callback_query.matches[0].group(2))
    
    if task_id not in selection_tasks:
        await callback_query.answer("❌ Task expired or invalid.", show_alert=True)
        return
        
    task_info = selection_tasks.pop(task_id)
    url = task_info['url']
    formats = task_info['formats']
    message = task_info['message']
    
    if idx >= len(formats):
        await callback_query.answer("❌ Invalid format selected.", show_alert=True)
        return
        
    selected_format = formats[idx]['format_str']
    await callback_query.answer("✅ Format selected! Starting download...")
    
    status_msg = callback_query.message
    await start_download(client, message, url, task_id, status_msg, custom_format=selected_format)


@app.on_message(filters.command("unzip"))
async def unzip_handler(client: Client, message: Message):
    if not message.reply_to_message or not message.reply_to_message.document:
        await message.reply_text("❌ **Usage:** Please reply to a compressed `.zip` file with `/unzip`")
        return
    
    doc = message.reply_to_message.document
    if not doc.file_name.lower().endswith('.zip'):
        await message.reply_text("❌ The replied file must be a `.zip` archive.")
        return

    task_id = message.id
    active_tasks[task_id] = {"cancelled": False}
    
    status_msg = await message.reply_text("⏳ **Queueing unzip task...**", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("❌ Cancel", callback_data=f"cancel_{task_id}")]]))

    async with SEMAPHORE:
        dl_dir = f"dl_{task_id}"
        os.makedirs(dl_dir, exist_ok=True)
        try:
            await status_msg.edit_text("📥 **Downloading zip file to server...**")
            
            async def tg_dl_callback(current, total):
                check_cancellation(task_id)
                await update_progress_ui(task_id, status_msg, "📥 **Downloading Zip...**", doc.file_name, current, total)
            
            zip_path = await client.download_media(message.reply_to_message, file_name=f"{dl_dir}/{doc.file_name}", progress=tg_dl_callback)
            await status_msg.edit_text("🗜 **Unzipping contents...**")
            
            extract_dir = os.path.join(dl_dir, "extracted")
            os.makedirs(extract_dir, exist_ok=True)
            
            def extract_zip():
                with zipfile.ZipFile(zip_path, 'r') as zip_ref:
                    zip_ref.extractall(extract_dir)
            
            await client.loop.run_in_executor(None, extract_zip)
            os.remove(zip_path)

            await process_and_upload_files(client, message, extract_dir, task_id, status_msg)
            
        except Exception as e:
            try:
                await status_msg.edit_text(f"❌ **Task Halted:**\n`{str(e)}`")
            except Exception:
                pass
        finally:
            active_tasks.pop(task_id, None)
            subprocess.run(["rm", "-rf", dl_dir])


@app.on_message((filters.command("ytdl") | filters.regex(r"https?://[^\s]+")) & ~filters.command("unzip"))
async def initial_leech_processor(client: Client, message: Message):
    url_match = re.search(r"https?://[^\s]+", message.text)
    is_ytdl_cmd = message.text.startswith('/ytdl')
    
    if not url_match:
        if is_ytdl_cmd:
            await message.reply_text("❌ Provide a valid URL with the command.")
        return
        
    url = url_match.group(0)
    task_id = message.id
    active_tasks[task_id] = {"cancelled": False}
    
    # Auto-trigger platforms
    PLATFORMS_REGEX = r"(twitter\.com|x\.com|youtube\.com|youtu\.be|instagram\.com/reel|tiktok\.com)"
    requires_selection = is_ytdl_cmd or bool(re.search(PLATFORMS_REGEX, url, re.IGNORECASE))
    
    if requires_selection:
        status_msg = await message.reply_text("⏳ **Fetching available qualities...**", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("❌ Cancel", callback_data=f"cancel_{task_id}")]]))
        try:
            formats, title = await client.loop.run_in_executor(None, extract_video_formats, url)
            if not formats:
                requires_selection = False # Fallback if extractor finds no clear formats (like IG Galleries)
            else:
                selection_tasks[task_id] = {'url': url, 'formats': formats, 'message': message}
                
                buttons = []
                for idx, fmt in enumerate(formats[:12]): # Telegram has button limits; cap formats displayed
                    btn_text = f"{fmt['res']} | {fmt['fps']}fps | {fmt['size_str']}" if fmt['fps'] else f"{fmt['res']} | {fmt['size_str']}"
                    buttons.append([InlineKeyboardButton(btn_text, callback_data=f"dlfmt_{task_id}_{idx}")])
                
                buttons.append([InlineKeyboardButton("❌ Cancel Task", callback_data=f"cancel_{task_id}")])
                await status_msg.edit_text(f"🎬 **{title[:60]}**\n\nChoose preferred quality:", reply_markup=InlineKeyboardMarkup(buttons))
                return
        except Exception:
            requires_selection = False # Silently fall back to automatic mode if extraction bugs out
            
    # Direct flow fallback for all other sites
    if not requires_selection:
        status_msg = await message.reply_text("⏳ **Queueing task (Max 5 allowed)...**", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("❌ Cancel", callback_data=f"cancel_{task_id}")]]))
        await start_download(client, message, url, task_id, status_msg, custom_format=None)


# Extracted Download Core 
async def start_download(client: Client, message: Message, url: str, task_id: int, status_msg: Message, custom_format: str = None):
    async with SEMAPHORE:
        dl_dir = f"dl_{task_id}"
        os.makedirs(dl_dir, exist_ok=True)
        
        try:
            check_cancellation(task_id)
            await status_msg.edit_text("⚙️ **Processing download path...**", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("❌ Cancel", callback_data=f"cancel_{task_id}")]]))
            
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
                
                else:
                    try:
                        await run_ytdl(url, dl_dir, task_id, status_msg, client, ytdl_format=custom_format)
                    except Exception as yt_err:
                        if "Task Cancelled" in str(yt_err): raise Exception("Task was cancelled by user.")
                        
                        err_msg = str(yt_err).lower()
                        if "no video" in err_msg or "requested format" in err_msg or "format is not available" in err_msg or "unsupported url" in err_msg:
                            await status_msg.edit_text("🖼 **Image/Carousel detected! Extracting via gallery-dl...**")
                            cmd = ["gallery-dl", "-d", dl_dir, url]
                            process = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
                            await process.communicate()
                            
                            if not any(os.path.isfile(os.path.join(r, f)) for r, d, files in os.walk(dl_dir) for f in files):
                                try:
                                    await download_direct_file(url, target_output, task_id, status_msg, client)
                                except Exception as dl_err:
                                    if "WEBPAGE_DETECTED" in str(dl_err):
                                        raise Exception("The site blocked the bot. (Account or Cookie required).")
                                    raise dl_err
                        else:
                            raise Exception(f"Video extraction failed: {str(yt_err)}")

            await process_and_upload_files(client, message, dl_dir, task_id, status_msg)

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
    print("Ultimate Hybrid Bot Live (Quality Selection System Online + FastStart Seek Fix).")
    app.run()
