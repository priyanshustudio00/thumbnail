import os
import time
import json
import shutil
import asyncio
from pathlib import Path

# Event loop fix for Pyrogram on Python 3.12+ (must run BEFORE importing pyrogram)
import warnings
with warnings.catch_warnings():
    warnings.simplefilter("ignore")          # hides the harmless "no current event loop" notice
    try:
        asyncio.get_event_loop()
    except RuntimeError:
        asyncio.set_event_loop(asyncio.new_event_loop())

from pyrogram import Client, filters
from pyrogram.enums import ParseMode
from pyrogram.errors import FloodWait

try:
    from PIL import Image          # optional: makes thumbnails Telegram-safe
except ImportError:
    Image = None

# =====================================================
# CONFIGURATION (environment variables - never write keys in the file)
# =====================================================
API_ID = int(os.environ.get("API_ID", "0") or 0)
API_HASH = os.environ.get("API_HASH", "")
BOT_TOKEN = os.environ.get("BOT_TOKEN", "")
OWNER_ID = int(os.environ.get("OWNER_ID", "8881437011"))

# Telegram bots can upload up to 2 GB
MAX_FILE_SIZE = 2000 * 1024 * 1024
# How many files are processed at the same time (keep 1 on a 2 GB RAM server)
MAX_CONCURRENT = max(1, int(os.environ.get("MAX_CONCURRENT", "1")))

# Validate before anything else
if API_ID <= 0:
    raise SystemExit("API_ID is missing. Set the API_ID environment variable (number from my.telegram.org).")
if not API_HASH or not BOT_TOKEN:
    raise SystemExit("API_HASH or BOT_TOKEN is missing. Set them as environment variables.")

# =====================================================
# PATHS
# =====================================================
BASE_DIR = os.path.abspath(os.environ.get("DATA_DIR", "ThumbnailBot"))
THUMB_DIR = os.path.join(BASE_DIR, "thumbs")
DOWNLOAD_DIR = os.path.join(BASE_DIR, "downloads")
CONFIG_FILE = os.path.join(BASE_DIR, "config.json")

os.makedirs(THUMB_DIR, exist_ok=True)
# Leftovers from a crash or restart are removed
shutil.rmtree(DOWNLOAD_DIR, ignore_errors=True)
os.makedirs(DOWNLOAD_DIR, exist_ok=True)

# =====================================================
# CONFIG STORAGE
# =====================================================
def load_config():
    data = {
        "active_thumb": None,
        "waiting_for_thumb": False,
        "admin_ids": []
    }

    try:
        if os.path.isfile(CONFIG_FILE):
            with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                saved = json.load(f)
            if isinstance(saved, dict):
                data.update(saved)
    except Exception as e:
        print("Config load error:", repr(e))

    valid_ids = []
    for item in data.get("admin_ids", []):
        try:
            uid = int(item)
            if uid > 0 and uid != OWNER_ID and uid not in valid_ids:
                valid_ids.append(uid)
        except (TypeError, ValueError):
            pass

    data["admin_ids"] = valid_ids
    data["waiting_for_thumb"] = bool(data.get("waiting_for_thumb", False))
    return data


config = load_config()


def save_config():
    try:
        os.makedirs(BASE_DIR, exist_ok=True)
        temp = CONFIG_FILE + ".tmp"

        with open(temp, "w", encoding="utf-8") as f:
            json.dump(config, f, indent=4)

        os.replace(temp, CONFIG_FILE)

    except Exception as e:
        print("Config save error:", repr(e))


# =====================================================
# ACCESS CONTROL
# =====================================================
def owner_only(message):
    return bool(
        message.from_user and
        message.from_user.id == OWNER_ID
    )


def is_admin(message):
    return bool(
        message.from_user and (
            message.from_user.id == OWNER_ID or
            message.from_user.id in config.get("admin_ids", [])
        )
    )


async def deny_access(message):
    await message.reply_text(
        "❌ Access denied. Only the Owner and approved Admins can use this bot."
    )


# =====================================================
# SIZE FORMAT
# =====================================================
def size_format(size):
    size = float(size)

    if size >= 1024 ** 3:
        return f"{size / (1024 ** 3):.2f} GB"
    if size >= 1024 ** 2:
        return f"{size / (1024 ** 2):.2f} MB"
    if size >= 1024:
        return f"{size / 1024:.2f} KB"

    return f"{size:.0f} B"


# =====================================================
# PROGRESS SYSTEM
# =====================================================
def new_progress_stats():
    return {
        "last_time": time.monotonic(),
        "last_bytes": 0,
        "last_edit": 0,
        "speed": 0.0,
        "last_text": ""
    }


async def progress(current, total, status_message, action, stats):
    if total <= 0:
        return

    now = time.monotonic()
    interval = now - stats["last_time"]

    if interval > 0:
        instant = max(
            0,
            (current - stats["last_bytes"]) / interval
        )

        if stats["speed"] <= 0:
            stats["speed"] = instant
        else:
            stats["speed"] = (
                stats["speed"] * 0.65 +
                instant * 0.35
            )

    stats["last_bytes"] = current
    stats["last_time"] = now

    if now - stats["last_edit"] < 1 and current < total:
        return

    stats["last_edit"] = now

    percent = min(100, current * 100 / total)
    speed = max(0, stats["speed"])
    remaining = max(0, total - current)
    eta = remaining / speed if speed > 0 else 0

    filled = int(20 * percent / 100)
    bar = "█" * filled + "░" * (20 - filled)

    eta_text = (
        f"{eta:.0f} sec"
        if eta < 60
        else f"{eta / 60:.1f} min"
    )

    text = (
        f"{action}\n\n"
        f"{bar} {percent:.1f}%\n\n"
        f"📦 {size_format(current)} / {size_format(total)}\n"
        f"⚡ Speed: {size_format(speed)}/s\n"
        f"⏱️ ETA: {eta_text}"
    )

    # Duplicate edit ko rokta hai.
    if text == stats["last_text"]:
        return

    try:
        await status_message.edit_text(text)
        stats["last_text"] = text

    except FloodWait as e:
        await asyncio.sleep(e.value)

    except Exception as e:
        if "MESSAGE_NOT_MODIFIED" not in str(e):
            print("Progress error:", repr(e))


# =====================================================
# PYROGRAM CLIENT
# =====================================================
app = Client(
    "thumbnail_bot",
    api_id=API_ID,
    api_hash=API_HASH,
    bot_token=BOT_TOKEN,
    workdir=BASE_DIR,
    parse_mode=ParseMode.DISABLED
)

transfer_slots = asyncio.Semaphore(MAX_CONCURRENT)


# =====================================================
# THUMBNAIL HELPERS
# =====================================================
def get_thumbnail_files():
    try:
        files = [
            f for f in os.listdir(THUMB_DIR)
            if f.lower().endswith((".jpg", ".jpeg", ".png"))
            and os.path.isfile(os.path.join(THUMB_DIR, f))
        ]

        def sort_key(name):
            try:
                return int(Path(name).stem.split("_")[-1])
            except (ValueError, IndexError):
                return 999999

        files.sort(key=sort_key)
        return files

    except Exception as e:
        print("Thumbnail list error:", repr(e))
        return []


def get_thumbnail_path(number):
    files = get_thumbnail_files()
    index = number - 1

    if index < 0 or index >= len(files):
        return None

    return os.path.join(THUMB_DIR, files[index])


def get_active_thumbnail():
    active = config.get("active_thumb")

    if not active:
        return None

    path = os.path.join(THUMB_DIR, active)

    return path if os.path.isfile(path) else None


def get_next_thumbnail_number():
    numbers = []

    for name in get_thumbnail_files():
        try:
            numbers.append(int(Path(name).stem.split("_")[-1]))
        except (ValueError, IndexError):
            pass

    return max(numbers) + 1 if numbers else 1


def make_telegram_thumb(path):
    """Telegram ignores thumbnails that are not JPEG, bigger than 320px or over 200 KB."""
    if Image is None:
        return
    try:
        with Image.open(path) as im:
            im = im.convert("RGB")
            im.thumbnail((320, 320))
            for quality in (90, 80, 70, 60, 50):
                im.save(path, "JPEG", quality=quality)
                if os.path.getsize(path) <= 190 * 1024:
                    break
    except Exception as e:
        print("Thumbnail convert error:", repr(e))


# =====================================================
# BASIC COMMANDS
# =====================================================
@app.on_message(filters.command("start") & filters.private)
async def start_command(client, message):
    if not is_admin(message):
        await deny_access(message)
        return

    await message.reply_text(
        "🤖 Welcome to Priyanshu Studio Thumbnail Bot!\n\n"
        "📹 Send a Video or Document.\n"
        "🖼️ Active Thumbnail will be added where supported.\n\n"
        "Use /help to see all commands."
    )


@app.on_message(filters.command("myid") & filters.private)
async def my_id(client, message):
    if not message.from_user:
        await message.reply_text("Unable to identify this account.")
        return

    await message.reply_text(
        f"🆔 Your Telegram ID:\n\n{message.from_user.id}"
    )


@app.on_message(filters.command("help") & filters.private)
async def help_command(client, message):
    if not is_admin(message):
        await deny_access(message)
        return

    await message.reply_text(
        "🤖 Priyanshu Studio Thumbnail Bot\n\n"
        "🖼️ THUMBNAIL COMMANDS\n"
        "/setthumb - Save thumbnail\n"
        "/thumbs - List thumbnails\n"
        "/showthumb 1 - Show thumbnail\n"
        "/selectthumb 1 - Select thumbnail\n"
        "/delthumb 1 - Delete thumbnail\n"
        "/delallthumb - Delete all thumbnails\n"
        "/cancel - Cancel thumbnail mode\n\n"
        "👑 ADMIN COMMANDS\n"
        "/admins - Show Admin list\n"
        "/addadmin USER_ID - Add Admin\n"
        "/removeadmin USER_ID - Remove Admin\n\n"
        "📊 OTHER COMMANDS\n"
        "/status - Bot status\n"
        "/myid - Your Telegram ID\n"
        "/help - Help"
    )


# =====================================================
# ADMIN MANAGEMENT
# =====================================================
@app.on_message(filters.command("addadmin") & filters.private)
async def add_admin(client, message):
    if not owner_only(message):
        await message.reply_text("❌ Only Owner can add Admins.")
        return

    if len(message.command) < 2:
        await message.reply_text("Usage: /addadmin USER_ID")
        return

    try:
        user_id = int(message.command[1])
        if user_id <= 0:
            raise ValueError
    except ValueError:
        await message.reply_text("❌ Invalid Telegram user ID.")
        return

    if user_id == OWNER_ID:
        await message.reply_text("❌ Owner is already the Owner.")
        return

    admins = config.setdefault("admin_ids", [])

    if user_id in admins:
        await message.reply_text("⚠️ Already an Admin.")
        return

    admins.append(user_id)
    save_config()

    await message.reply_text(
        f"✅ Admin added successfully!\n\n🆔 {user_id}"
    )


@app.on_message(filters.command("removeadmin") & filters.private)
async def remove_admin(client, message):
    if not owner_only(message):
        await message.reply_text("❌ Only Owner can remove Admins.")
        return

    if len(message.command) < 2:
        await message.reply_text("Usage: /removeadmin USER_ID")
        return

    try:
        user_id = int(message.command[1])
        if user_id <= 0:
            raise ValueError
    except ValueError:
        await message.reply_text("❌ Invalid Telegram user ID.")
        return

    admins = config.setdefault("admin_ids", [])

    if user_id not in admins:
        await message.reply_text("❌ User is not an Admin.")
        return

    admins.remove(user_id)
    save_config()

    await message.reply_text(
        f"✅ Admin removed successfully!\n\n🆔 {user_id}"
    )


@app.on_message(filters.command("admins") & filters.private)
async def list_admins(client, message):
    if not is_admin(message):
        await deny_access(message)
        return

    text = f"👑 BOT ADMIN LIST\n\n👑 Owner: {OWNER_ID}\n\n"
    admins = config.get("admin_ids", [])

    if not admins:
        text += "No additional Admins added."
    else:
        for i, uid in enumerate(admins, start=1):
            text += f"{i}. {uid}\n"

    await message.reply_text(text)


# =====================================================
# THUMBNAIL COMMANDS
# =====================================================
@app.on_message(filters.command("setthumb") & filters.private)
async def set_thumb_command(client, message):
    if not is_admin(message):
        await deny_access(message)
        return

    config["waiting_for_thumb"] = True
    save_config()

    await message.reply_text(
        "🖼️ Thumbnail Save Mode Enabled!\n\n"
        "Now send a JPG or PNG photo.\n"
        "Existing thumbnails will not be deleted.\n\n"
        "Use /cancel to cancel."
    )


@app.on_message(filters.command("cancel") & filters.private)
async def cancel_command(client, message):
    if not is_admin(message):
        await deny_access(message)
        return

    config["waiting_for_thumb"] = False
    save_config()

    await message.reply_text("❌ Thumbnail save mode cancelled.")


@app.on_message(filters.command("thumbs") & filters.private)
async def thumbs_command(client, message):
    if not is_admin(message):
        await deny_access(message)
        return

    files = get_thumbnail_files()

    if not files:
        await message.reply_text("❌ No thumbnails saved.")
        return

    active = config.get("active_thumb")
    text = "🖼️ Saved Thumbnails\n\n"

    for i, filename in enumerate(files, start=1):
        marker = " ⭐ ACTIVE" if filename == active else ""
        text += f"{i}. {filename}{marker}\n"

    await message.reply_text(text)


@app.on_message(filters.command("showthumb") & filters.private)
async def show_thumb(client, message):
    if not is_admin(message):
        await deny_access(message)
        return

    if len(message.command) < 2:
        await message.reply_text("Usage: /showthumb 1")
        return

    try:
        number = int(message.command[1])
    except ValueError:
        await message.reply_text("❌ Invalid number.")
        return

    path = get_thumbnail_path(number)

    if not path:
        await message.reply_text("❌ Thumbnail not found.")
        return

    await client.send_photo(
        chat_id=message.chat.id,
        photo=path,
        caption=f"🖼️ Thumbnail #{number}"
    )


@app.on_message(filters.command("selectthumb") & filters.private)
async def select_thumb(client, message):
    if not is_admin(message):
        await deny_access(message)
        return

    if len(message.command) < 2:
        await message.reply_text("Usage: /selectthumb 1")
        return

    try:
        number = int(message.command[1])
    except ValueError:
        await message.reply_text("❌ Invalid number.")
        return

    path = get_thumbnail_path(number)

    if not path:
        await message.reply_text("❌ Thumbnail not found.")
        return

    filename = os.path.basename(path)
    config["active_thumb"] = filename
    save_config()

    await message.reply_text(
        f"✅ Active Thumbnail Changed!\n\n"
        f"🖼️ Thumbnail: #{number}\n"
        f"📁 {filename}"
    )


@app.on_message(filters.command("delthumb") & filters.private)
async def delete_thumb(client, message):
    if not is_admin(message):
        await deny_access(message)
        return

    if len(message.command) < 2:
        await message.reply_text("Usage: /delthumb 1")
        return

    try:
        number = int(message.command[1])
    except ValueError:
        await message.reply_text("❌ Invalid number.")
        return

    path = get_thumbnail_path(number)

    if not path:
        await message.reply_text("❌ Thumbnail not found.")
        return

    filename = os.path.basename(path)

    try:
        os.remove(path)

        if config.get("active_thumb") == filename:
            config["active_thumb"] = None

        save_config()
        await message.reply_text(f"🗑️ Deleted thumbnail #{number}.")

    except Exception as e:
        await message.reply_text(f"❌ Delete error:\n{str(e)[:1500]}")


@app.on_message(filters.command("delallthumb") & filters.private)
async def delete_all_thumbs(client, message):
    if not is_admin(message):
        await deny_access(message)
        return

    files = get_thumbnail_files()

    if not files:
        await message.reply_text("❌ No thumbnails found.")
        return

    deleted = 0

    for filename in files:
        try:
            os.remove(os.path.join(THUMB_DIR, filename))
            deleted += 1
        except Exception as e:
            print("Delete error:", repr(e))

    config["active_thumb"] = None
    save_config()

    await message.reply_text(f"🗑️ Deleted {deleted} thumbnails.")


@app.on_message(filters.command("status") & filters.private)
async def status_command(client, message):
    if not is_admin(message):
        await deny_access(message)
        return

    files = get_thumbnail_files()
    active = get_active_thumbnail()
    active_name = os.path.basename(active) if active else "None"

    await message.reply_text(
        "🤖 Bot Status\n\n"
        "🟢 Bot: Running\n"
        f"🖼️ Saved Thumbnails: {len(files)}\n"
        f"⭐ Active Thumbnail: {active_name}\n"
        f"👑 Owner ID: {OWNER_ID}\n"
        f"👥 Additional Admins: {len(config.get('admin_ids', []))}"
    )


# =====================================================
# RECEIVE THUMBNAIL
# =====================================================
@app.on_message(filters.photo & filters.private)
async def receive_thumbnail(client, message):
    if not is_admin(message) or not config.get("waiting_for_thumb"):
        return

    try:
        number = get_next_thumbnail_number()
        thumb_path = os.path.join(
            THUMB_DIR, f"thumb_{number}.jpg"
        )

        downloaded = await message.download(file_name=thumb_path)

        if not downloaded or not os.path.isfile(thumb_path):
            raise RuntimeError("Thumbnail download failed.")

        make_telegram_thumb(thumb_path)

        config["waiting_for_thumb"] = False

        if not get_active_thumbnail():
            config["active_thumb"] = os.path.basename(thumb_path)

        save_config()

        await message.reply_text(
            f"✅ Thumbnail Saved Successfully!\n\n"
            f"🖼️ Thumbnail #{number}\n"
            f"📁 {os.path.basename(thumb_path)}"
        )

    except Exception as e:
        config["waiting_for_thumb"] = False
        save_config()

        await message.reply_text(
            f"❌ Thumbnail Save Error:\n\n{str(e)[:1800]}"
        )


# =====================================================
# COMMON TRANSFER HELPER
# =====================================================
async def transfer_file(
    client,
    message,
    output_path,
    send_type,
    caption,
    caption_entities,
    thumb,
    extra=None
):
    status = await message.reply_text(
        "⏳ Waiting in queue..."
        if transfer_slots.locked()
        else "📥 Download starting..."
    )

    try:
        async with transfer_slots:
            await _do_transfer(
                client, message, status, output_path, send_type,
                caption, caption_entities, thumb, extra or {}
            )

        try:
            await status.delete()
        except Exception as e:
            print("Status delete error:", repr(e))

    except FloodWait as e:
        try:
            await status.edit_text(
                f"⏳ Telegram FloodWait: {e.value} seconds. Please send the file again later."
            )
        except Exception:
            pass

    except Exception as e:
        print("Transfer error:", repr(e))

        try:
            await status.edit_text(
                f"❌ Transfer Error:\n\n{str(e)[:2500]}"
            )
        except Exception as edit_error:
            print("Status edit error:", repr(edit_error))

    finally:
        try:
            if os.path.exists(output_path):
                os.remove(output_path)
        except Exception as e:
            print("Temporary cleanup error:", repr(e))


async def _do_transfer(
    client, message, status, output_path, send_type,
    caption, caption_entities, thumb, extra
):
    os.makedirs(os.path.dirname(output_path), exist_ok=True)

    if os.path.exists(output_path):
        os.remove(output_path)

    try:
        await status.edit_text("📥 Download starting...")
    except FloodWait:
        pass
    except Exception as e:
        if "MESSAGE_NOT_MODIFIED" not in str(e):      # same text already shown = fine
            print("Status edit error:", repr(e))

    downloaded = await client.download_media(
        message,
        file_name=output_path,
        progress=progress,
        progress_args=(status, "📥 Downloading...", new_progress_stats())
    )

    actual_path = downloaded if isinstance(downloaded, str) else output_path

    if (
        not downloaded
        or not os.path.isfile(actual_path)
        or os.path.getsize(actual_path) == 0
    ):
        raise RuntimeError(
            "Download failed. Check internet, free storage "
            "and Telegram file-size limits."
        )

    if os.path.abspath(actual_path) != os.path.abspath(output_path):
        shutil.move(actual_path, output_path)

    common_args = {
        "chat_id": message.chat.id,
        "caption": caption or "",
        "caption_entities": caption_entities,
        "progress": progress,
        "progress_args": (status, "📤 Uploading...", new_progress_stats())
    }

    if send_type == "video":
        await client.send_video(
            video=output_path,
            thumb=thumb,
            **extra,
            **common_args
        )
    elif send_type == "document":
        await client.send_document(
            document=output_path,
            thumb=thumb,
            **extra,
            **common_args
        )
    else:
        raise ValueError("Unsupported file type.")


# =====================================================
# VIDEO HANDLER
# =====================================================
@app.on_message(filters.video & filters.private)
async def video_handler(client, message):
    if not is_admin(message):
        await deny_access(message)
        return

    video = message.video

    if video.file_size and video.file_size > MAX_FILE_SIZE:
        await message.reply_text("❌ File is larger than 2 GB. Telegram does not allow bots to upload it.")
        return

    work_dir = os.path.join(DOWNLOAD_DIR, f"{message.chat.id}_{message.id}")
    os.makedirs(work_dir, exist_ok=True)

    file_path = os.path.join(work_dir, f"video_{message.id}.mp4")
    thumb = get_active_thumbnail()

    # Keep duration / size / name, otherwise Telegram shows 0:00 and a wrong shape
    extra = {
        "duration": video.duration or 0,
        "width": video.width or 0,
        "height": video.height or 0,
        "supports_streaming": True,
    }
    if video.file_name:
        extra["file_name"] = os.path.basename(video.file_name)

    try:
        await transfer_file(
            client=client,
            message=message,
            output_path=file_path,
            send_type="video",
            caption=message.caption,
            caption_entities=message.caption_entities,
            thumb=thumb,
            extra=extra
        )
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


# =====================================================
# DOCUMENT / FILE HANDLER
# =====================================================
@app.on_message(filters.document & filters.private)
async def document_handler(client, message):
    if not is_admin(message):
        await deny_access(message)
        return

    document = message.document

    if document.file_size and document.file_size > MAX_FILE_SIZE:
        await message.reply_text("❌ File is larger than 2 GB. Telegram does not allow bots to upload it.")
        return

    original_name = os.path.basename(
        document.file_name or f"file_{message.id}"
    )

    if not original_name or original_name in (".", ".."):
        original_name = f"file_{message.id}"

    work_dir = os.path.join(
        DOWNLOAD_DIR,
        f"{message.chat.id}_{message.id}"
    )

    os.makedirs(work_dir, exist_ok=True)

    file_path = os.path.join(work_dir, original_name)
    thumb = get_active_thumbnail()

    try:
        if not thumb:
            await message.reply_text(
                "❌ No Active Thumbnail!\n\n"
                "Use /setthumb, send a photo, "
                "then select it with /selectthumb."
            )
            return

        await transfer_file(
            client=client,
            message=message,
            output_path=file_path,
            send_type="document",
            caption=message.caption,
            caption_entities=message.caption_entities,
            thumb=thumb
        )

    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


# =====================================================
# RUN BOT
# =====================================================
def start_health_server():
    """Render Web Services must listen on $PORT. This tiny server answers 'OK' (also for UptimeRobot pings)."""
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    class Health(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.end_headers()
            self.wfile.write(b"Thumbnail bot is running")

        do_HEAD = do_GET

        def log_message(self, *args):
            pass

    port = int(os.environ.get("PORT", "10000"))
    server = HTTPServer(("0.0.0.0", port), Health)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    print(f"Health server on port {port}")
    return server


if __name__ == "__main__":
    start_health_server()
    print("====================================")
    print("PRIYANSHU STUDIO MULTIPLE THUMBNAIL BOT")
    print("====================================")
    app.run()
