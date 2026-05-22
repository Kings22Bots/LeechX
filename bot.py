import os
import re
import time
import subprocess
import asyncio
import glob
import random
import urllib.request
from pyrogram import Client, filters
from pyrogram.types import Message, InlineKeyboardMarkup, InlineKeyboardButton, CallbackQuery
import yt_dlp

# Environment Variables from Railway
API_ID = int(os.getenv("API_ID", 27579748))
API_HASH = os.getenv("API_HASH", "d9fe634f57b0b7105d4f531fecd40157")
BOT_TOKEN = os.getenv("BOT_TOKEN", "8934301124:AAHEujpdCPQxcff6HjkDJ3QceTj63kZPQc0")

app = Client("leech_bot", api_id=API_ID, api_hash=API_HASH, bot_token=BOT_TOKEN)

# Concurrency Control & Task Management
SEMAPHORE = asyncio.Semaphore(5)
active_tasks = {}  # Tracks { message_id: {"cancelled": False} }
last_update_time = {}

def get_progress_bar(percentage):
    completed = int(percentage // 10)
    return "🟩" * completed + "⬜" * (10 - completed)

async def update_progress_ui(status_msg, title, filename, current, total, bar_text="Progress"):
    """Throttled progress bar updates to prevent Telegram rate-limiting."""
    now = time.time()
    msg_id = status_msg.id
    if msg_id not in last_update_time or (now - last_update_time[msg_id]) > 4:
        last_update_time[msg_id] = now
        percentage = (current / total) * 100 if total > 0 else 0
        bar = get_progress_bar(percentage) if total > 0 else "⚙️ Processing..."
        
        cancel_markup = InlineKeyboardMarkup([
            [InlineKeyboardButton("❌ Cancel Task", callback_data=f"cancel_{status_msg.reply_to_message_id.id}")]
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
        raise Exception("Task cancelled by user.")

def is_video_stream(file_path):
    """Uses ffprobe to detect if a file contains valid video streams."""
    try:
        cmd = ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=codec_name", "-of", "csv=p=0", file_path]
        res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        return len(res.stdout.strip()) > 0
    except Exception:
        return False

def convert_to_playable_mp4(input_path, output_path):
    """Transcodes files with video streams into native, streamable H.264 MP4."""
    command = [
        "ffmpeg", "-i", input_path,
        "-c:v", "libx264", "-crf", "23", "-preset", "fast",
        "-c:a", "aac", "-b:a", "128k",
        output_path, "-y"
    ]
    subprocess.run(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)

def extract_random_hq_thumbnail(video_path, output_thumb):
    try:
        cmd_ffprobe = ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=noprint_wrappers=1:nokey=1", video_path]
        result = subprocess.run(cmd_ffprobe, stdout=subprocess.PIPE, text=True, check=True)
        duration = float(result.stdout.strip())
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

def download_direct_file(url, output_path, task_id, status_msg, client):
    """Fallback high-performance chunked downloader for direct image/document links."""
    req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0'})
    with urllib.request.urlopen(req) as response:
        total_size = int(response.info().get('Content-Length', 0))
        downloaded = 0
        block_size = 1024 * 128
        filename = os.path.basename(output_path)
        
        with open(output_path, 'wb') as f:
            while True:
                check_cancellation(task_id)
                buffer = response.read(block_size)
                if not buffer:
                    break
                downloaded += len(buffer)
                f.write(buffer)
                
                asyncio.run_coroutine_threadsafe(
                    update_progress_ui(status_msg, "📥 **Downloading direct file...**", filename, downloaded, total_size),
                    client.loop
                )

@app.on_callback_query(filters.regex(r"^cancel_(\d+)$"))
async def cancel_handler(client: Client, callback_query: CallbackQuery):
    task_id = int(callback_query.matches[0].group(1))
    if task_id in active_tasks:
        active_tasks[task_id]["cancelled"] = True
        await callback_query.answer("⚠️ Task cancellation requested...", show_alert=True)
    else:
        await callback_query.answer("❌ Task already finished or expired.", show_alert=True)

@app.on_message(filters.regex(r"https?://[^\s]+"))
async def core_leech_processor(client: Client, message: Message):
    url = message.text.strip()
    task_id = message.id
    active_tasks[task_id] = {"cancelled": False}
    
    status_msg = await message.reply_text(
        "⏳ **Queueing task (Max 5 concurrent downloads allowed)...**",
        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("❌ Cancel", callback_data=f"cancel_{task_id}")]])
    )
    
    async with SEMAPHORE:
        dl_dir = f"dl_{task_id}"
        os.makedirs(dl_dir, exist_ok=True)
        video_filename = None
        
        try:
            check_cancellation(task_id)
            await status_msg.edit_text("⚙️ **Processing download path...**")
            
            # --- PATH A: TELEGRAM LINKS ---
            tg_match = re.search(r"t\.me\/(c\/)?([a-zA-Z0-9_]+)\/(\d+)", url)
            if tg_match:
                await status_msg.edit_text("📥 **Fetching Telegram media...**")
                is_private = tg_match.group(1) is not None
                chat_target = int(f"-100{tg_match.group(2)}") if is_private else tg_match.group(2)
                target_msg_id = int(tg_match.group(3))
                
                target_msg = await client.get_messages(chat_target, target_msg_id)
                if not target_msg.media:
                    raise Exception("The provided Telegram link does not contain any file or media payload.")
                
                async def tg_dl_callback(current, total):
                    check_cancellation(task_id)
                    await update_progress_ui(status_msg, "📥 **Downloading Telegram file...**", "Telegram_Media", current, total)
                
                video_filename = await client.download_media(target_msg, block=True, progress=tg_dl_callback)
            
            # --- PATH B: WEB URLS / DIRECT LINKS ---
            else:
                # Deduce clean filename from direct URL structure
                clean_name = url.split("?")[0].split("/")[-1]
                if not clean_name or "." not in clean_name:
                    clean_name = f"downloaded_file_{task_id}"
                target_output = os.path.join(dl_dir, clean_name)
                
                # Check if it's an image or explicit direct file link to prevent yt-dlp crashing
                if clean_name.lower().endswith(('.jpg', '.jpeg', '.png', '.gif', '.webp', '.pdf', '.zip', '.rar', '.txt')):
                    download_direct_file(url, target_output, task_id, status_msg, client)
                    video_filename = target_output
                else:
                    # Execute heavy scraping via yt-dlp & aria2c
                    def ytdl_hook(d):
                        if d['status'] == 'downloading':
                            check_cancellation(task_id)
                            total = d.get('total_bytes') or d.get('total_bytes_estimate') or 0
                            downloaded = d.get('downloaded_bytes', 0)
                            name = os.path.basename(d.get('filename', 'Payload'))
                            asyncio.run_coroutine_threadsafe(
                                update_progress_ui(status_msg, "📥 **Downloading via Engine...**", name, downloaded, total),
                                client.loop
                            )
                    
                    ydl_opts = {
                        'outtmpl': f'{dl_dir}/%(title)s.%(ext)s',
                        'progress_hooks': [ytdl_hook],
                        'restrictfilenames': True,
                        'writethumbnail': False,
                        'cookiefile': None,
                        'external_downloader': 'aria2c',
                        'external_downloader_args': ['--min-split-size=1M', '--max-connection-per-server=16', '--split=16']
                    }
                    
                    try:
                        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                            info = ydl.extract_info(url, download=True)
                            video_filename = ydl.prepare_filename(info)
                    except Exception:
                        # Fallback to direct chunked download if yt-dlp throws UnsupportedURL error
                        download_direct_file(url, target_output, task_id, status_msg, client)
                        video_filename = target_output

            # Sanitize actual target file mapping variations
            if not video_filename or not os.path.exists(video_filename):
                actual_files = [f for f in glob.glob(f"{dl_dir}/*") if os.path.isfile(f)]
                if actual_files: video_filename = max(actual_files, key=os.path.getsize)
                else: raise FileNotFoundError("Target download file payload was lost.")

            # --- TRANSCODING ENGINE (Document / WebM / non-MP4 Video Conversion) ---
            base_name, ext = os.path.splitext(video_filename)
            is_vid = is_video_stream(video_filename)
            
            if is_vid and ext.lower() != ".mp4":
                await status_msg.edit_text("🔄 **Document contains video stream. Remuxing to playable MP4...**")
                mp4_filename = base_name + ".mp4"
                convert_to_playable_mp4(video_filename, mp4_filename)
                if os.path.exists(video_filename): os.remove(video_filename)
                video_filename = mp4_filename

            # --- THUMBNAILING ---
            final_thumb = None
            telegram_thumb = f"{base_name}_hq_thumb.jpg"
            if is_vid:
                await status_msg.edit_text("🖼 **Extracting highly-optimized frame preview...**")
                if extract_random_hq_thumbnail(video_filename, telegram_thumb):
                    final_thumb = telegram_thumb

            # --- UPLOAD PHASE ---
            check_cancellation(task_id)
            await status_msg.edit_text("📤 **Connecting with Telegram upload stream...**")
            display_name = os.path.basename(video_filename)
            
            async def upload_callback(current, total):
                check_cancellation(task_id)
                await update_progress_ui(status_msg, "📤 **Uploading Payload to User...**", display_name, current, total)

            if is_vid or video_filename.lower().endswith(".mp4"):
                await client.send_video(
                    chat_id=message.chat.id,
                    video=video_filename,
                    caption=f"🎬 **File Name:** `{display_name}`",
                    thumb=final_thumb,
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
            # Complete environment garbage collection
            active_tasks.pop(task_id, None)
            subprocess.run(["rm", "-rf", dl_dir])
            if video_filename and os.path.exists(video_filename):
                try: os.remove(video_filename)
                except Exception: pass

if __name__ == "__main__":
    print("Concurrent Multi-Engine Leech Bot Live.")
    app.run()
