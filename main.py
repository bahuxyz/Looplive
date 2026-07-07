import os
import sys
import json
import logging
import sqlite3
import asyncio
from datetime import datetime
import psutil

from aiogram import Bot, Dispatcher, Router, F, types
from aiogram.filters import CommandStart, Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import ReplyKeyboardMarkup, KeyboardButton, InlineKeyboardMarkup, InlineKeyboardButton
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.dispatcher.middlewares.base import BaseMiddleware

# ==========================================
# CONFIGURATION & ENVIRONMENT
# ==========================================
BOT_TOKEN = os.getenv("8584882529:AAGFmysFasQVrhxJ6ojS1PNBDYe5W6D-CCU")
ADMIN_ID = os.getenv("ADMIN_ID")

if not BOT_TOKEN:
    sys.exit("Error: BOT_TOKEN environment variable is missing.")

try:
    ADMIN_ID = int(ADMIN_ID) if ADMIN_ID else 0
except ValueError:
    ADMIN_ID = 0

USER_DATA_DIR = "userdata"
DB_FILE = "bot_database.db"

os.makedirs(USER_DATA_DIR, exist_ok=True)

# Logging configuration
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s"
)
logger = logging.getLogger(__name__)

# Global state for active streams
# Format: {user_id: {"process": asyncio.subprocess.Process, "start_time": datetime, "rtmp_url": str, "history_id": int}}
active_streams = {}

# ==========================================
# DATABASE SETUP
# ==========================================
def init_db():
    conn = sqlite3.connect(DB_FILE)
    cursor = conn.cursor()
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS users (
            user_id INTEGER PRIMARY KEY,
            is_banned INTEGER DEFAULT 0,
            joined_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER,
            rtmp_url TEXT,
            start_time TIMESTAMP,
            end_time TIMESTAMP
        )
    """)
    conn.commit()
    conn.close()

def get_db_connection():
    conn = sqlite3.connect(DB_FILE)
    conn.row_factory = sqlite3.Row
    return conn

# ==========================================
# MIDDLEWARES
# ==========================================
class UserRegistrationAndBanMiddleware(BaseMiddleware):
    async def __call__(self, handler, event, data):
        user = event.from_user
        if not user:
            return await handler(event, data)

        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute("SELECT is_banned FROM users WHERE user_id = ?", (user.id,))
        row = cursor.fetchone()

        if not row:
            cursor.execute("INSERT INTO users (user_id) VALUES (?)", (user.id,))
            conn.commit()
        elif row["is_banned"] == 1:
            conn.close()
            if isinstance(event, types.Message):
                await event.answer("You have been banned from using this bot.")
            return

        conn.close()
        return await handler(event, data)

# ==========================================
# KEYBOARDS
# ==========================================
def main_menu_keyboard():
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="🎥 Upload Video"), KeyboardButton(text="🔴 Start Live")],
            [KeyboardButton(text="⛔ Stop Live"), KeyboardButton(text="📊 Status")],
            [KeyboardButton(text="⚙️ Settings"), KeyboardButton(text="📜 History")]
        ],
        resize_keyboard=True
    )

def admin_keyboard():
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="📊 System Stats", callback_data="admin_stats")],
            [InlineKeyboardButton(text="📢 Broadcast", callback_data="admin_broadcast")],
            [InlineKeyboardButton(text="🔨 Ban User", callback_data="admin_ban"),
             InlineKeyboardButton(text="🕊️ Unban User", callback_data="admin_unban")]
        ]
    )

# ==========================================
# FSM STATES
# ==========================================
class UploadFSM(StatesGroup):
    waiting_for_video = State()

class LiveFSM(StatesGroup):
    waiting_for_stream_key = State()
    waiting_for_rtmp_url = State()

class AdminFSM(StatesGroup):
    waiting_for_broadcast = State()
    waiting_for_ban_id = State()
    waiting_for_unban_id = State()

# ==========================================
# HELPER FUNCTIONS
# ==========================================
async def get_video_info(file_path):
    try:
        cmd = [
            "ffprobe", "-v", "quiet", "-print_format", "json",
            "-show_format", "-show_streams", file_path
        ]
        process = await asyncio.create_subprocess_exec(
            *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
        )
        stdout, _ = await process.communicate()
        data = json.loads(stdout)
        
        video_stream = next((s for s in data.get("streams", []) if s.get("codec_type") == "video"), None)
        if not video_stream:
            return None
        
        width = video_stream.get("width", "Unknown")
        height = video_stream.get("height", "Unknown")
        fps = eval(video_stream.get("r_frame_rate", "0/1"))
        bitrate = int(data.get("format", {}).get("bit_rate", 0)) // 1000

        return {
            "resolution": f"{width}x{height}",
            "fps": round(fps, 2),
            "bitrate": f"{bitrate} kbps"
        }
    except Exception as e:
        logger.error(f"Error reading video info: {e}")
        return {"resolution": "Unknown", "fps": "Unknown", "bitrate": "Unknown"}

# ==========================================
# ROUTERS & HANDLERS
# ==========================================
router = Router()
router.message.middleware(UserRegistrationAndBanMiddleware())

@router.message(CommandStart())
async def start_handler(message: types.Message, state: FSMContext):
    await state.clear()
    await message.answer(
        "Welcome to the RTMP Streaming Bot!\nSelect an option from the menu below:",
        reply_markup=main_menu_keyboard()
    )

# --- UPLOAD VIDEO FLOW ---
@router.message(F.text == "🎥 Upload Video")
async def upload_video_start(message: types.Message, state: FSMContext):
    await state.set_state(UploadFSM.waiting_for_video)
    await message.answer("Please send your MP4 video file.", reply_markup=types.ReplyKeyboardRemove())

@router.message(UploadFSM.waiting_for_video, F.video | F.document)
async def process_video_upload(message: types.Message, state: FSMContext, bot: Bot):
    video_obj = message.video or message.document
    
    if video_obj.mime_type != "video/mp4":
        return await message.answer("Please upload a valid MP4 file.")
    
    user_folder = os.path.join(USER_DATA_DIR, str(message.from_user.id))
    os.makedirs(user_folder, exist_ok=True)
    file_path = os.path.join(user_folder, "video.mp4")

    processing_msg = await message.answer("Downloading video... Please wait.")
    try:
        await bot.download(video_obj, destination=file_path)
        await processing_msg.edit_text(
            "✅ Video uploaded and saved successfully!", 
            reply_markup=main_menu_keyboard()
        )
    except Exception as e:
        logger.error(f"Download failed: {e}")
        await processing_msg.edit_text(
            "❌ Failed to download video. It might be too large for the Telegram Bot API limit.",
            reply_markup=main_menu_keyboard()
        )
    finally:
        await state.clear()

# --- START LIVE FLOW ---
@router.message(F.text == "🔴 Start Live")
async def start_live_start(message: types.Message, state: FSMContext):
    user_id = message.from_user.id
    if user_id in active_streams:
        return await message.answer("You already have an active live stream! Stop it before starting a new one.")

    video_path = os.path.join(USER_DATA_DIR, str(user_id), "video.mp4")
    if not os.path.exists(video_path):
        return await message.answer("You haven't uploaded a video yet. Please use '🎥 Upload Video' first.")

    await state.set_state(LiveFSM.waiting_for_stream_key)
    await message.answer("Please provide your Stream Key:", reply_markup=types.ReplyKeyboardRemove())

@router.message(LiveFSM.waiting_for_stream_key, F.text)
async def process_stream_key(message: types.Message, state: FSMContext):
    await state.update_data(stream_key=message.text)
    await state.set_state(LiveFSM.waiting_for_rtmp_url)
    await message.answer("Please provide your RTMP URL (or type 'skip' to use default YouTube RTMP: rtmp://a.rtmp.youtube.com/live2):")

@router.message(LiveFSM.waiting_for_rtmp_url, F.text)
async def process_rtmp_url(message: types.Message, state: FSMContext):
    data = await state.get_data()
    stream_key = data['stream_key']
    user_text = message.text.strip().lower()
    
    rtmp_url = "rtmp://a.rtmp.youtube.com/live2" if user_text == 'skip' else message.text.strip()
    full_url = f"{rtmp_url}/{stream_key}"
    
    user_id = message.from_user.id
    video_path = os.path.join(USER_DATA_DIR, str(user_id), "video.mp4")
    
    await state.clear()
    msg = await message.answer("Starting your live stream...", reply_markup=main_menu_keyboard())

    try:
        cmd = [
            "ffmpeg", "-re", "-stream_loop", "-1", "-i", video_path,
            "-c:v", "copy", "-c:a", "aac", "-f", "flv", full_url
        ]
        
        process = await asyncio.create_subprocess_exec(
            *cmd, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL
        )

        conn = get_db_connection()
        cursor = conn.cursor()
        start_time = datetime.now()
        cursor.execute(
            "INSERT INTO history (user_id, rtmp_url, start_time) VALUES (?, ?, ?)",
            (user_id, rtmp_url, start_time.strftime("%Y-%m-%d %H:%M:%S"))
        )
        history_id = cursor.lastrowid
        conn.commit()
        conn.close()

        active_streams[user_id] = {
            "process": process,
            "start_time": start_time,
            "rtmp_url": rtmp_url,
            "history_id": history_id
        }

        await msg.edit_text("✅ Live stream has started successfully! Video will loop continuously.")
    except Exception as e:
        logger.error(f"FFmpeg failed to start: {e}")
        await msg.edit_text("❌ Failed to start the live stream. Check server logs.")

# --- STOP LIVE FLOW ---
@router.message(F.text == "⛔ Stop Live")
async def stop_live(message: types.Message):
    user_id = message.from_user.id
    
    if user_id not in active_streams:
        return await message.answer("You don't have any active live streams.")

    stream_data = active_streams[user_id]
    process = stream_data["process"]
    
    try:
        process.terminate()
        await process.wait()
    except Exception as e:
        logger.error(f"Error terminating stream for {user_id}: {e}")
    
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute(
        "UPDATE history SET end_time = ? WHERE id = ?",
        (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), stream_data["history_id"])
    )
    conn.commit()
    conn.close()
    
    del active_streams[user_id]
    await message.answer("✅ Live stream stopped successfully.")

# --- STATUS FLOW ---
@router.message(F.text == "📊 Status")
async def check_status(message: types.Message):
    user_id = message.from_user.id
    video_path = os.path.join(USER_DATA_DIR, str(user_id), "video.mp4")
    
    has_video = os.path.exists(video_path)
    video_info = await get_video_info(video_path) if has_video else None

    status_text = "<b>📊 Stream Status</b>\n\n"
    
    if user_id in active_streams:
        uptime = datetime.now() - active_streams[user_id]["start_time"]
        uptime_str = str(uptime).split('.')[0]
        status_text += f"🟢 <b>Live:</b> ON\n"
        status_text += f"⏱ <b>Uptime:</b> {uptime_str}\n"
    else:
        status_text += "🔴 <b>Live:</b> OFF\n"

    status_text += "\n<b>🎥 Video Details:</b>\n"
    if has_video and video_info:
        status_text += f"• <b>Current Video:</b> Uploaded\n"
        status_text += f"• <b>Resolution:</b> {video_info['resolution']}\n"
        status_text += f"• <b>FPS:</b> {video_info['fps']}\n"
        status_text += f"• <b>Bitrate:</b> {video_info['bitrate']}\n"
    else:
        status_text += "• No video uploaded yet.\n"

    await message.answer(status_text)

# --- HISTORY FLOW ---
@router.message(F.text == "📜 History")
async def stream_history(message: types.Message):
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute(
        "SELECT * FROM history WHERE user_id = ? ORDER BY id DESC LIMIT 5", 
        (message.from_user.id,)
    )
    rows = cursor.fetchall()
    conn.close()

    if not rows:
        return await message.answer("You have no stream history.")

    history_text = "<b>📜 Your Last 5 Streams:</b>\n\n"
    for row in rows:
        end = row['end_time'] if row['end_time'] else "Ongoing / Aborted"
        history_text += f"🔹 <b>Start:</b> {row['start_time']}\n"
        history_text += f"🔹 <b>End:</b> {end}\n"
        history_text += f"🔹 <b>Destination:</b> {row['rtmp_url']}\n\n"

    await message.answer(history_text)

# --- SETTINGS FLOW ---
@router.message(F.text == "⚙️ Settings")
async def user_settings(message: types.Message):
    await message.answer("Settings panel coming soon! Currently, default behaviors apply.")

# ==========================================
# ADMIN FEATURES
# ==========================================
@router.message(Command("admin"))
async def admin_panel(message: types.Message):
    if message.from_user.id != ADMIN_ID:
        return await message.answer("Unauthorized.")
    await message.answer("👨‍💻 <b>Admin Panel</b>", reply_markup=admin_keyboard())

@router.callback_query(F.data == "admin_stats")
async def admin_stats(callback: types.CallbackQuery):
    if callback.from_user.id != ADMIN_ID:
        return await callback.answer("Unauthorized", show_alert=True)
    
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT COUNT(user_id) as total_users FROM users")
    total_users = cursor.fetchone()["total_users"]
    
    cursor.execute("SELECT COUNT(id) as total_streams FROM history")
    total_streams = cursor.fetchone()["total_streams"]
    conn.close()

    active_count = len(active_streams)
    cpu_usage = psutil.cpu_percent(interval=0.1)
    ram_usage = psutil.virtual_memory().percent

    stats_text = (
        "<b>📊 System Statistics</b>\n\n"
        f"👥 Total Users: {total_users}\n"
        f"🎥 Total Streams (All time): {total_streams}\n"
        f"🟢 Currently Active Streams: {active_count}\n\n"
        f"🖥 Server CPU: {cpu_usage}%\n"
        f"💾 Server RAM: {ram_usage}%"
    )
    await callback.message.edit_text(stats_text, reply_markup=admin_keyboard())
    await callback.answer()

@router.callback_query(F.data == "admin_broadcast")
async def admin_broadcast_req(callback: types.CallbackQuery, state: FSMContext):
    if callback.from_user.id != ADMIN_ID:
        return await callback.answer("Unauthorized", show_alert=True)
    await state.set_state(AdminFSM.waiting_for_broadcast)
    await callback.message.answer("Enter the message you want to broadcast to all users:")
    await callback.answer()

@router.message(AdminFSM.waiting_for_broadcast)
async def send_broadcast(message: types.Message, state: FSMContext, bot: Bot):
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT user_id FROM users")
    users = cursor.fetchall()
    conn.close()

    sent, failed = 0, 0
    for u in users:
        try:
            await bot.send_message(u["user_id"], f"📢 <b>Broadcast:</b>\n\n{message.text}")
            sent += 1
        except Exception:
            failed += 1

    await message.answer(f"✅ Broadcast complete!\nSent: {sent}\nFailed: {failed}")
    await state.clear()

@router.callback_query(F.data.in_(["admin_ban", "admin_unban"]))
async def admin_ban_req(callback: types.CallbackQuery, state: FSMContext):
    if callback.from_user.id != ADMIN_ID:
        return await callback.answer("Unauthorized", show_alert=True)
    
    if callback.data == "admin_ban":
        await state.set_state(AdminFSM.waiting_for_ban_id)
        await callback.message.answer("Enter the User ID to BAN:")
    else:
        await state.set_state(AdminFSM.waiting_for_unban_id)
        await callback.message.answer("Enter the User ID to UNBAN:")
    await callback.answer()

@router.message(AdminFSM.waiting_for_ban_id)
async def execute_ban(message: types.Message, state: FSMContext):
    await handle_ban_unban(message, state, ban_status=1)

@router.message(AdminFSM.waiting_for_unban_id)
async def execute_unban(message: types.Message, state: FSMContext):
    await handle_ban_unban(message, state, ban_status=0)

async def handle_ban_unban(message: types.Message, state: FSMContext, ban_status: int):
    try:
        target_id = int(message.text)
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute("UPDATE users SET is_banned = ? WHERE user_id = ?", (ban_status, target_id))
        if cursor.rowcount == 0:
            cursor.execute("INSERT INTO users (user_id, is_banned) VALUES (?, ?)", (target_id, ban_status))
        conn.commit()
        conn.close()

        action = "Banned" if ban_status == 1 else "Unbanned"
        
        # If banned, immediately stop their live stream if active
        if ban_status == 1 and target_id in active_streams:
            active_streams[target_id]["process"].terminate()
            del active_streams[target_id]

        await message.answer(f"✅ User {target_id} has been {action.lower()} successfully.")
    except ValueError:
        await message.answer("❌ Invalid User ID. Please enter numbers only.")
    finally:
        await state.clear()

# ==========================================
# BOT ENTRY POINT
# ==========================================
async def main():
    init_db()
    
    bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher()
    dp.include_router(router)
    
    logger.info("Bot is starting...")
    try:
        await dp.start_polling(bot)
    except (KeyboardInterrupt, SystemExit):
        logger.info("Bot stopped.")
    finally:
        # Clean up any remaining processes on shutdown
        for user_id, stream_data in active_streams.items():
            stream_data["process"].terminate()
        await bot.session.close()

if __name__ == "__main__":
    asyncio.run(main())
