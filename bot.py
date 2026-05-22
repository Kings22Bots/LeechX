import os
import re
import time
import subprocess
import asyncio
import glob
import random
import aiohttp
import mimetypes
from pyrogram import Client, filters
from pyrogram.types import Message, InlineKeyboardMarkup, InlineKeyboardButton, CallbackQuery
import yt_dlp

# Environment Variables from Railway
API_ID = int(os.getenv("API_ID", 27579748))
API_HASH = os.getenv("API_HASH", "d9fe634f57b0b7105d4f531fecd40157")
BOT_TOKEN = os.getenv("BOT_TOKEN", "8934301124:AAHEujpdCPQxcff6HjkDJ3QceTj63kZPQc0")

app = Client("leech_bot", api_id=API_ID, api_hash=API_HASH, bot_token=BOT_TOKEN)

SEMAPHORE = asyncio.Semaphore(5)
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
    try:
        cmd = ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=codec_name", "-of", "csv=p=0", file_path]
        res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        return len(res.stdout.strip()) > 0
    except Exception:
        return False

def get_video_duration(file_path):
    """Safely extracts the video duration in seconds for Telegram."""
    try:
        cmd = ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=noprint_wrappers=1:nokey=1", file_path]
        res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        duration = res.stdout.strip()
        return int(float(duration)) if duration else 0
    except Exception:
        return 0

def convert_to_playable_mp4(input_path, output_path):
    command = [
        "ffmpeg", "-i", input_path,
        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-crf", "26", "-preset", "ultrafast",
        "-max_muxing_queue_size", "1024",
        "-c:a", "aac", "-b:a", "128k",
        output_path, "-y"
    ]
    try:
        subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, check=True)
    except subprocess.CalledProcessError as e:
        error_msg = e.stderr[-1000:] if e.stderr else "Unknown FFmpeg crash. Possibly Out Of Memory."
        raise Exception(f"FFmpeg Transcode Error: \n{error_msg}")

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

async def download_direct_file(url, output_path, task_id, status_msg, client):
    async with aiohttp.ClientSession() as session:
        async with session.get(url) as response:
            response.raise_for_status()
            
            content_type = response.headers.get('Content-Type', '').split(';')[0]
            
            if 'text/html' in content_type:
                raise Exception("This link points to a webpage (HTML), not a direct media file. Please provide a direct image/video URL, or a site supported by yt-dlp.")
                
            if output_path.endswith('.bin'):
                ext = mimetypes.guess_extension(content_type)
                if ext:
                    output_path = output_path.replace('.bin', ext)
            
            total_size = int(response.headers.get('Content-Length', 0))
            downloaded = 0
            filename = os.path.basename(output_path)
            
            with open(output_path, 'wb') as f:
                async for chunk in response.content.iter_chunked(1024 * 128):
                    check_cancellation(task_id)
                    f.write(chunk)
                    downloaded += len(chunk)
                    await update_progress_ui(task_id, status_msg, "📥 **Downloading direct file...**", filename, downloaded, total_size)
                    
            return output_path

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
        video_filename = None
        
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
                if not target_msg.media:
                    raise Exception("Provided Telegram link contains no media payload.")
                
                async def tg_dl_callback(current, total):
                    check_cancellation(task_id)
                    await update_progress_ui(task_id, status_msg, "📥 **Downloading Telegram file...**", "Telegram_Media", current, total)
                
                video_filename = await client.download_media(target_msg, file_name=f"{dl_dir}/", progress=tg_dl_callback)
            
            # --- PATH B: WEB URLS / DIRECT LINKS ---
            else:
                clean_name = url.split("?")[0].split("/")[-1]
                if not clean_name or "." not in clean_name:
                    clean_name = f"downloaded_file_{task_id}.bin"
                target_output = os.path.join(dl_dir, clean_name)
                
                if clean_name.lower().endswith(('.jpg', '.jpeg', '.png', '.gif', '.webp', '.pdf', '.zip', '.rar', '.txt', '.iso')):
                    video_filename = await download_direct_file(url, target_output, task_id, status_msg, client)
                else:
                    def ytdl_hook(d):
                        if d['status'] == 'downloading':
                            if active_tasks.get(task_id, {}).get("cancelled"):
                                raise Exception("Task Cancelled")
                            total = d.get('total_bytes') or d.get('total_bytes_estimate') or 0
                            downloaded = d.get('downloaded_bytes', 0)
                            name = os.path.basename(d.get('filename', 'Payload'))
                            asyncio.run_coroutine_threadsafe(
                                update_progress_ui(task_id, status_msg, "📥 **Downloading via Engine...**", name, downloaded, total),
                                client.loop
                            )
                    
                    ydl_opts = {
                        'format': 'bestvideo[ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/best',
                        'outtmpl': f'{dl_dir}/%(title)s.%(ext)s',
                        'progress_hooks': [ytdl_hook],
                        'restrictfilenames': True,
                        'writethumbnail': False,
                        'cookiefile': None,
                        'external_downloader': 'aria2c',
                        'external_downloader_args': ['--min-split-size=1M', '--max-connection-per-server=16', '--split=16']
                    }
                    
                    def extract_ytdl():
                        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                            info = ydl.extract_info(url, download=True)
                            return ydl.prepare_filename(info)
                    
                    try:
                        video_filename = await client.loop.run_in_executor(None, extract_ytdl)
                    except Exception as e:
                        if "Task Cancelled" in str(e): raise Exception("Task was cancelled by user.")
                        video_filename = await download_direct_file(url, target_output, task_id, status_msg, client)

            if not video_filename or not os.path.exists(video_filename):
                actual_files = [f for f in glob.glob(f"{dl_dir}/*") if os.path.isfile(f) and not f.endswith(('.part', '.aria2', '.ytdl'))]
                if actual_files: 
                    video_filename = max(actual_files, key=os.path.getsize)
                else: 
                    raise FileNotFoundError("Target file was lost or download failed to complete.")

            # --- TRANSCODING ENGINE ---
            base_name, ext = os.path.splitext(video_filename)
            is_vid = is_video_stream(video_filename)
            
            if is_vid and ext.lower() != ".mp4":
                check_cancellation(task_id)
                await status_msg.edit_text("🔄 **Document contains video stream. Remuxing to playable MP4...**\n*(This may take a while for large files)*")
                mp4_filename = base_name + ".mp4"
                convert_to_playable_mp4(video_filename, mp4_filename)
                if os.path.exists(video_filename): os.remove(video_filename)
                video_filename = mp4_filename

            # --- METADATA & THUMBNAILING ---
            final_thumb = None
            vid_duration = 0
            telegram_thumb = f"{base_name}_hq_thumb.jpg"
            
            if is_vid or video_filename.lower().endswith(".mp4"):
                check_cancellation(task_id)
                vid_duration = get_video_duration(video_filename) # Extract the explicit duration
                
                await status_msg.edit_text("🖼 **Extracting highly-optimized frame preview...**")
                # Passed duration directly to the thumb function to save a redundant ffprobe call
                if extract_random_hq_thumbnail(video_filename, telegram_thumb, vid_duration):
                    final_thumb = telegram_thumb

            # --- UPLOAD PHASE ---
            check_cancellation(task_id)
            display_name = os.path.basename(video_filename)
            
            async def upload_callback(current, total):
                check_cancellation(task_id)
                await update_progress_ui(task_id, status_msg, "📤 **Uploading Payload to User...**", display_name, current, total)

            if is_vid or video_filename.lower().endswith(".mp4"):
                await client.send_video(
                    chat_id=message.chat.id,
                    video=video_filename,
                    caption=f"🎬 **File Name:** `{display_name}`",
                    thumb=final_thumb,
                    duration=vid_duration, # Force Telegram to use the real duration!
                    supports_streaming=True,
                    progress=upload_callback
                )
            else:
                await client.send_document(
                    chat_id=message.chat.id,
                    document=video_filename,
                    caption=f"📁 **File Name:** `{display_name}`",
                    progress=upload_callback
                )
            
            await status_msg.delete()

        except Exception as e:
            try:
                await status_msg.edit_text(f"❌ **Task Halted:**\n`{str(e)}`")
            except Exception:
                pass
        finally:
            active_tasks.pop(task_id, None)
            subprocess.run(["rm", "-rf", dl_dir])
            if video_filename and os.path.exists(video_filename):
                try: os.remove(video_filename)
                except Exception: pass

if __name__ == "__main__":
    print("Concurrent Multi-Engine Leech Bot Live.")
    app.run()
