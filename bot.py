import os
import time
import subprocess
import asyncio
import glob
import random # Imporing random for timestamp generation
from pyrogram import Client, filters
from pyrogram.types import Message
import yt_dlp

# Environment Variables from Railway
API_ID = int(os.getenv("API_ID", 27579748))
API_HASH = os.getenv("API_HASH", "d9fe634f57b0b7105d4f531fecd40157")
BOT_TOKEN = os.getenv("BOT_TOKEN", "8934301124:AAHEujpdCPQxcff6HjkDJ3QceTj63kZPQc0")

app = Client("leech_bot", api_id=API_ID, api_hash=API_HASH, bot_token=BOT_TOKEN)
last_update_time = {}

def get_progress_bar(percentage):
    completed = int(percentage // 10)
    return "🟩" * completed + "⬜" * (10 - completed)

async def upload_progress(current, total, status_msg, filename, start_time):
    now = time.time()
    msg_id = status_msg.id
    if msg_id not in last_update_time or (now - last_update_time[msg_id]) > 4:
        last_update_time[msg_id] = now
        percentage = (current / total) * 100
        bar = get_progress_bar(percentage)
        try:
            await status_msg.edit_text(
                f"📤 **Uploading to Telegram...**\n"
                f"📁 `{filename}`\n\n"
                f"{bar} **{percentage:.1f}%**\n"
                f"⚡ {current / 1024 / 1024:.1f} MB / {total / 1024 / 1024:.1f} MB"
            )
        except Exception:
            pass

def convert_webm_to_mp4(input_path, output_path):
    command = [
        "ffmpeg", "-i", input_path,
        "-c:v", "libx264", "-crf", "23",
        "-c:a", "aac", "-b:a", "128k",
        output_path, "-y"
    ]
    subprocess.run(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)

def extract_random_hq_thumbnail(video_path, output_thumb):
    """
    Uses ffprobe to find video duration, picks a random timestamp,
    and extracts a Telegram-compliant high-quality JPEG.
    """
    try:
        # 1. Get video duration using ffprobe
        cmd_ffprobe = [
            "ffprobe", "-v", "error", "-show_entries", "format=duration",
            "-of", "default=noprint_wrappers=1:nokey=1", video_path
        ]
        result = subprocess.run(cmd_ffprobe, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, check=True)
        duration = float(result.stdout.strip())

        if duration < 5:
            # For extremely short videos, take frame at 1 sec or middle
            ss_time = 1 if duration > 1 else duration / 2
        else:
            # Pick a random time between 10% and 90% of the video to avoid black intros/outros
            ss_time = random.uniform(duration * 0.1, duration * 0.9)

        # 2. Extract the frame with FFmpeg
        command_ffmpeg = [
            "ffmpeg", 
            "-ss", str(ss_time), # Seek to random time
            "-i", video_path,
            "-vframes", "1",      # Grab one frame
            "-q:v", "2",          # Highest quality JPEG
            # Scale to max 320px width/height preserving aspect ratio
            "-vf", "scale=w=320:h=320:force_original_aspect_ratio=decrease",
            output_thumb, "-y"
        ]
        subprocess.run(command_ffmpeg, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)
        return os.path.exists(output_thumb)
    except Exception as e:
        print(f"Error extracting random thumbnail: {e}")
        return False

@app.on_message(filters.regex(r"https?://[^\s]+"))
async def leech_handler(client: Client, message: Message):
    url = message.text.strip()
    status_msg = await message.reply_text("🔎 **Analyzing link...**")
    
    dl_dir = f"dl_{message.id}"
    os.makedirs(dl_dir, exist_ok=True)
    
    def ytdl_hook(d):
        if d['status'] == 'downloading':
            now = time.time()
            msg_id = status_msg.id
            if msg_id not in last_update_time or (now - last_update_time[msg_id]) > 4:
                last_update_time[msg_id] = now
                total = d.get('total_bytes') or d.get('total_bytes_estimate') or 0
                downloaded = d.get('downloaded_bytes', 0)
                filename = os.path.basename(d.get('filename', 'File'))
                
                if total > 0:
                    percentage = (downloaded / total) * 100
                    bar = get_progress_bar(percentage)
                    text = f"📥 **Downloading...**\n📁 `{filename}`\n\n{bar} **{percentage:.1f}%**"
                else:
                    text = f"📥 **Downloading...**\n📁 `{filename}`\n⚡ Received: {downloaded / 1024 / 1024:.1f} MB"
                
                asyncio.run_coroutine_threadsafe(status_msg.edit_text(text), client.loop)

    # yt-dlp Configuration
    ydl_opts = {
        'outtmpl': f'{dl_dir}/%(title)s.%(ext)s',
        'progress_hooks': [ytdl_hook],
        'restrictfilenames': True,
        'writethumbnail': False, # CHANGED: Explicitly do not download official thumb
        'cookiefile': None,
        'external_downloader': 'aria2c',
        'external_downloader_args': ['--min-split-size=1M', '--max-connection-per-server=16', '--split=16', '--continue=true']
    }

    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=True)
            video_filename = ydl.prepare_filename(info)

        # Handle post-download merging that changes extension
        base_name = os.path.splitext(video_filename)[0]
        actual_files = [f for f in glob.glob(f"{base_name}.*") if os.path.isfile(f)]
        if actual_files:
            # Pick the largest file if multiple exist (unlikely with restrictfilenames)
            video_filename = max(actual_files, key=os.path.getsize)
        else:
            raise FileNotFoundError("Video file not found.")

        # 1. Convert WEBM to MP4 if necessary
        if video_filename.lower().endswith(".webm"):
            await status_msg.edit_text("🔄 **Converting WEBM to MP4...**")
            mp4_filename = base_name + ".mp4"
            convert_webm_to_mp4(video_filename, mp4_filename)
            os.remove(video_filename)
            video_filename = mp4_filename

        # 2. Extract Random high-quality Thumbnail
        await status_msg.edit_text("🖼 **Extracting random frame for thumbnail...**")
        telegram_thumb = f"{base_name}_random_thumb.jpg"
        final_thumb = None
        
        valid_video_exts = (".mp4", ".mkv", ".mov", ".avi", ".m4v")
        if video_filename.lower().endswith(valid_video_exts):
            if extract_random_hq_thumbnail(video_filename, telegram_thumb):
                final_thumb = telegram_thumb

        # 3. Upload to Telegram
        await status_msg.edit_text("📤 **Preparing upload...**")
        display_name = os.path.basename(video_filename)
        
        if video_filename.lower().endswith(valid_video_exts):
            await client.send_video(
                chat_id=message.chat.id,
                video=video_filename,
                caption=f"🎬 **File Name:** `{display_name}`",
                thumb=final_thumb, # Now uses the random generated frame
                supports_streaming=True,
                progress=upload_progress,
                progress_args=(status_msg, display_name, time.time())
            )
        else:
            # Upload non-video files as documents
            await client.send_document(
                chat_id=message.chat.id,
                document=video_filename,
                caption=f"📁 **File Name:** `{display_name}`",
                progress=upload_progress,
                progress_args=(status_msg, display_name, time.time())
            )

        await status_msg.delete()

    except Exception as e:
        try:
            await status_msg.edit_text(f"❌ **Error:**\n`{str(e)}`")
        except Exception:
            pass
    finally:
        # Cleanup temporary files
        subprocess.run(["rm", "-rf", dl_dir])

if __name__ == "__main__":
    print("Leech Engine (Random Thumb) initialized.")
    app.run()
