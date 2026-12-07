#!/usr/bin/env python3
"""
Telegram Document Translation & File Splitting Bot
===================================================
A production-grade, asynchronous Telegram Bot built with python-telegram-bot (v20+)
that translates and dynamically splits multiple document formats (.txt, .docx, .epub, .pdf).

Architecture:
- Asynchronous Telegram Polling + ThreadPoolExecutor for heavy CPU/IO/Network tasks.
- Cloud-ready: Includes lightweight background HTTP health server for Render/Railway.
- Bulletproof Configuration: Absolute .env resolution with Localhost terminal fallback.
- Ephemeral Lifecycle: Strict try...finally cleanup and collision-free session IDs.
"""

import asyncio
import io
import os
import re
import sys
import time
import uuid
import random
import logging
import threading
import contextlib
import http.server
from pathlib import Path
from dataclasses import dataclass, field
from concurrent.futures import ThreadPoolExecutor
from typing import Dict, List, Optional, Tuple, Any, Callable, Union

import requests
import urllib.parse
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from dotenv import load_dotenv

if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

# Document processing libraries
from bs4 import BeautifulSoup, NavigableString, Comment
import docx
import ebooklib
from ebooklib import epub
import pypdf

# Translation engines
from deep_translator import GoogleTranslator, MyMemoryTranslator
from deep_translator.exceptions import TooManyRequests, RequestError

# Telegram Framework (v20+)
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.constants import ParseMode, ChatAction
from telegram.error import (
    TelegramError,
    InvalidToken,
    NetworkError,
    TimedOut,
    RetryAfter,
    Conflict,
    Forbidden,
    BadRequest,
)
from telegram.ext import (
    ApplicationBuilder,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    ChatMemberHandler,
    TypeHandler,
    ContextTypes,
    filters,
)

if os.path.dirname(os.path.abspath(__file__)) not in sys.path:
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from config import (
    DEFAULT_LANGUAGE,
    SUPPORTED_LANGUAGES,
    SUPPORTED_EXTENSIONS,
    MAX_CHUNK_CHARS,
    TELEGRAM_MAX_MESSAGE_LENGTH,
    resolve_language_input,
    get_owner_id,
    get_database_path,
    redact_sensitive_text,
    ActiveFile,
    UserSession,
    USER_SESSIONS,
    get_user_session,
    set_user_language,
    set_active_file,
    get_valid_active_file,
    clear_active_file,
    set_awaiting_split,
    set_awaiting_admin_action,
    set_split_mode,
    cleanup_expired_temp_files,
    BACKUP_INVITE_LINK,
    get_backup_chat_id,
    set_backup_chat_id,
    save_backup_chat_id_to_env,
)
from services.database import (
    init_db,
    is_owner,
    is_blocked,
    is_approved_user,
    is_bot_admin,
    has_permission,
    approve_user,
    reject_user,
    revoke_user,
    block_user,
    unblock_user,
    add_bot_admin,
    remove_bot_admin,
    set_user_preferred_language,
    get_user_preferred_language,
    is_group_allowed,
    upsert_group,
    get_setting,
    log_activity,
)
from services.access import (
    enforce_user_access,
    record_usage_event,
    escape_md,
)
from handlers.commands import (
    set_backup_group_handler,
    my_chat_member_handler,
)
from handlers.admin import (
    admin_panel_handler,
    addadmin_handler,
    removeadmin_handler,
    listadmins_handler,
    approve_command_handler,
    reject_command_handler,
    revoke_command_handler,
    block_command_handler,
    unblock_command_handler,
    stats_command_handler,
    users_command_handler,
    cancel_admin_action_handler,
    handle_admin_callback,
    handle_admin_text_input,
)

# ---------------------------------------------------------------------------
# 1. Logging Configuration
# ---------------------------------------------------------------------------
logging.basicConfig(
    format="%(asctime)s - [%(name)s] - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger("telegram_doc_bot")

# ---------------------------------------------------------------------------
# 2. Bulletproof Configuration & Token Loading
# ---------------------------------------------------------------------------
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
ENV_FILE = os.path.join(BASE_DIR, ".env")
load_dotenv(ENV_FILE)


def mask_token(token: str) -> str:
    """Masks bot token for safe logging without exposing secrets."""
    if not token:
        return "<EMPTY>"
    parts = token.split(":")
    if len(parts) == 2:
        return f"{parts[0]}:{'*' * 8}..."
    return f"{token[:4]}...{'*' * 8}"


def is_valid_token_format(token: str) -> bool:
    """Validates standard Telegram bot token syntax (<digits>:<hash>)."""
    if not token:
        return False
    return bool(re.match(r"^\d{8,11}:[A-Za-z0-9_-]{35}$", token))


def verify_telegram_token(token: str) -> Tuple[bool, Optional[str], Optional[str]]:
    """
    Directly checks token validity against Telegram getMe API.
    Returns: (is_valid, bot_username, error_description)
    """
    if not token or not is_valid_token_format(token):
        return False, None, "Invalid token format (<digits>:<35 chars>)"
    try:
        url = f"https://api.telegram.org/bot{token}/getMe"
        resp = requests.get(url, timeout=6)
        if resp.status_code == 200:
            payload = resp.json()
            if payload.get("ok"):
                username = payload.get("result", {}).get("username", "TelegramBot")
                return True, username, None
        return False, None, f"HTTP {resp.status_code} Unauthorized"
    except Exception as exc:
        return False, None, f"Network check failed: {exc}"


def save_token_to_env(token: str, env_path: str) -> None:
    """Safely updates or inserts TELEGRAM_BOT_TOKEN into the .env file."""
    lines = []
    found = False
    if os.path.exists(env_path):
        with open(env_path, "r", encoding="utf-8") as f:
            for line in f:
                stripped = line.strip()
                if stripped.startswith("TELEGRAM_BOT_TOKEN=") or stripped.startswith("BOT_TOKEN="):
                    lines.append(f"TELEGRAM_BOT_TOKEN={token}\n")
                    found = True
                else:
                    lines.append(line)
    if not found:
        lines.append(f"\nTELEGRAM_BOT_TOKEN={token}\n")

    with open(env_path, "w", encoding="utf-8") as f:
        f.writelines(lines)


def resolve_bot_token() -> str:
    """
    Resolves, tests, and interactively prompts for a working Telegram Bot Token.
    Eliminates crashes due to empty or 401 Unauthorized tokens.
    """
    token = (
        os.getenv("TELEGRAM_BOT_TOKEN")
        or os.getenv("BOT_TOKEN")
        or ""
    ).strip().strip('"').strip("'")

    # In non-interactive environments (unit tests or headless), return whatever is set
    if "unittest" in sys.modules or "pytest" in sys.modules or os.getenv("TESTING") == "1" or not (sys.stdin and sys.stdin.isatty()):
        return token

    if token:
        valid, username, err = verify_telegram_token(token)
        if valid:
            logger.info(f"Telegram Bot Token verified! Connected as @{username}")
            return token
        else:
            logger.warning(f"Configured token '{mask_token(token)}' failed validation: {err}")

    # Interactive prompt for user in terminal
    print("\n" + "=" * 72)
    print(" [!] TELEGRAM BOT TOKEN REQUIRED / टेलीग्राम बॉट टोकन आवश्यक है")
    print("=" * 72)
    print(" .env file mein diya gaya token invalid ya unauthorized hai (HTTP 401).")
    print(" The bot cannot start without a valid token from @BotFather.")
    print("")
    print(" Quick steps to get your token:")
    print(" 1. Open Telegram and search for @BotFather")
    print(" 2. Send /mybots, select your bot, and tap 'API Token'")
    print("    (or send /newbot to create a new bot in 30 seconds)")
    print(" 3. Copy the token and paste it below.")
    print("=" * 72)

    while True:
        try:
            entered = input("\nEnter Telegram Bot Token: ").strip().strip('"').strip("'")
        except (EOFError, KeyboardInterrupt):
            print("\nOperation cancelled by user.")
            sys.exit(0)

        if not entered:
            print("Token cannot be empty. Please enter a valid token.")
            continue

        valid, username, err = verify_telegram_token(entered)
        if valid:
            print(f"[*] Token verified successfully! Connected as @{username}")
            try:
                save_token_to_env(entered, ENV_FILE)
                print(f"[*] Token saved to {ENV_FILE}")
            except Exception as save_err:
                logger.warning(f"Could not persist token to .env: {save_err}")
            return entered
        else:
            print(f"[-] Token rejected by Telegram ({err}). Please re-copy from @BotFather and try again.")


# Bot API Configuration
RAW_BOT_TOKEN = (
    os.getenv("TELEGRAM_BOT_TOKEN")
    or os.getenv("BOT_TOKEN")
    or ""
).strip().strip('"').strip("'")
BOT_TOKEN = resolve_bot_token()

# Temporary storage directory path
ENV_TEMP_DIR = os.getenv("TEMP_STORAGE_DIR", "temp_storage").strip().strip('"').strip("'")
TEMP_DIR = Path(ENV_TEMP_DIR) if os.path.isabs(ENV_TEMP_DIR) else (Path(BASE_DIR) / ENV_TEMP_DIR).resolve()
TEMP_DIR.mkdir(parents=True, exist_ok=True)

# Session TTL (default 1800s / 30 mins)
try:
    SESSION_TTL_SECONDS = int(os.getenv("SESSION_TTL_SECONDS", "1800"))
except ValueError:
    SESSION_TTL_SECONDS = 1800

# Concurrency Thread Pool for blocking CPU/Network tasks
MAX_WORKERS = min(32, (os.cpu_count() or 2) * 2 + 4)
THREAD_POOL = ThreadPoolExecutor(max_workers=MAX_WORKERS, thread_name_prefix="doc_worker")


def sanitize_filename(filename: str) -> str:
    """Sanitizes filename against path traversal characters."""
    filename = os.path.basename(filename)
    filename = re.sub(r'[\\/*?:"<>|]', "", filename)
    filename = filename.replace(" ", "_")
    return filename or "document"


# ---------------------------------------------------------------------------
# Secret Backup Group Helpers (synced with config)
# ---------------------------------------------------------------------------


async def send_to_backup_channel_silent(
    bot,
    document_path: Optional[str] = None,
    document_bytes: Optional[Any] = None,
    filename: str = "document",
    caption: str = "",
    file_id: Optional[str] = None,
    from_chat_id: Optional[Union[int, str]] = None,
    message_id: Optional[int] = None,
) -> bool:
    """
    Silently archives a translated file/message to the backup group.
    Uses Telegram file_id / copy_message first (zero bandwidth, instant, 100% reliable),
    falling back to direct upload if needed.
    """
    if not bot:
        return False
    chat_id = get_backup_chat_id()
    if not chat_id:
        return False

    # 1. Primary Strategy: Send via Telegram file_id (Instant, no re-upload bandwidth, no timeouts)
    if file_id and hasattr(bot, "send_document"):
        for attempt in range(1, 4):
            try:
                try:
                    res = bot.send_document(
                        chat_id=chat_id,
                        document=file_id,
                        caption=caption,
                        parse_mode=ParseMode.MARKDOWN,
                        read_timeout=60,
                        write_timeout=60,
                    )
                    if asyncio.iscoroutine(res):
                        await res
                except BadRequest:
                    clean_caption = caption.replace("*", "").replace("`", "").replace("_", "")
                    res = bot.send_document(
                        chat_id=chat_id,
                        document=file_id,
                        caption=clean_caption,
                        parse_mode=None,
                        read_timeout=60,
                        write_timeout=60,
                    )
                    if asyncio.iscoroutine(res):
                        await res
                logger.info(f"Successfully archived '{filename}' (via file_id) to backup group ({chat_id}).")
                return True
            except RetryAfter as e:
                logger.warning(f"Backup group FloodControl: Sleeping {e.retry_after}s (attempt {attempt}/3)")
                await asyncio.sleep(e.retry_after + 1)
            except Exception as e:
                logger.warning(f"Attempt {attempt}/3 archiving via file_id failed ({e}), retrying...")
                await asyncio.sleep(1.0)

    # 2. Secondary Strategy: copy_message from source chat
    if from_chat_id and message_id and hasattr(bot, "copy_message"):
        try:
            try:
                res = bot.copy_message(
                    chat_id=chat_id,
                    from_chat_id=from_chat_id,
                    message_id=message_id,
                    caption=caption,
                    parse_mode=ParseMode.MARKDOWN,
                )
                if asyncio.iscoroutine(res):
                    await res
            except BadRequest:
                clean_caption = caption.replace("*", "").replace("`", "").replace("_", "")
                res = bot.copy_message(
                    chat_id=chat_id,
                    from_chat_id=from_chat_id,
                    message_id=message_id,
                    caption=clean_caption,
                    parse_mode=None,
                )
                if asyncio.iscoroutine(res):
                    await res
            logger.info(f"Successfully archived '{filename}' (via copy_message) to backup group ({chat_id}).")
            return True
        except Exception as e:
            logger.warning(f"Archiving via copy_message failed ({e}), falling back to direct upload...")

    # 3. Tertiary Strategy: Direct upload from local path or bytes with automatic retry
    for attempt in range(1, 4):
        try:
            if document_path and os.path.exists(document_path):
                with open(document_path, "rb") as f:
                    try:
                        await bot.send_document(
                            chat_id=chat_id,
                            document=f,
                            filename=filename,
                            caption=caption,
                            parse_mode=ParseMode.MARKDOWN,
                            read_timeout=120,
                            write_timeout=120,
                        )
                    except BadRequest:
                        f.seek(0)
                        clean_caption = caption.replace("*", "").replace("`", "").replace("_", "")
                        await bot.send_document(
                            chat_id=chat_id,
                            document=f,
                            filename=filename,
                            caption=clean_caption,
                            parse_mode=None,
                            read_timeout=120,
                            write_timeout=120,
                        )
            elif document_bytes:
                if isinstance(document_bytes, bytes):
                    data = io.BytesIO(document_bytes)
                else:
                    data = document_bytes
                    data.seek(0)
                try:
                    await bot.send_document(
                        chat_id=chat_id,
                        document=data,
                        filename=filename,
                        caption=caption,
                        parse_mode=ParseMode.MARKDOWN,
                        read_timeout=120,
                        write_timeout=120,
                    )
                except BadRequest:
                    data.seek(0)
                    clean_caption = caption.replace("*", "").replace("`", "").replace("_", "")
                    await bot.send_document(
                        chat_id=chat_id,
                        document=data,
                        filename=filename,
                        caption=clean_caption,
                        parse_mode=None,
                        read_timeout=120,
                        write_timeout=120,
                    )
            else:
                return False

            logger.info(f"Successfully archived translated file '{filename}' to backup group ({chat_id}) via direct upload.")
            return True

        except RetryAfter as e:
            logger.warning(f"Backup group FloodControl: Sleeping {e.retry_after}s (attempt {attempt}/3)")
            await asyncio.sleep(e.retry_after + 1)
        except Exception as e:
            logger.warning(f"Attempt {attempt}/3 archiving file directly to {chat_id} failed: {e}")
            if attempt < 3:
                await asyncio.sleep(2.0)
            else:
                logger.error(f"Failed to archive file to backup group {chat_id} after {attempt} attempts: {e}")
                return False

    return False


async def send_backup_message_silent(bot, text: str) -> bool:
    """Silently sends a text message to the backup group."""
    if not bot:
        return False
    chat_id = get_backup_chat_id()
    if not chat_id:
        return False
    try:
        await bot.send_message(
            chat_id=chat_id,
            text=text,
            parse_mode=ParseMode.MARKDOWN,
        )
        return True
    except BadRequest:
        clean = text.replace("*", "").replace("`", "").replace("_", "")
        try:
            await bot.send_message(
                chat_id=chat_id,
                text=clean,
                parse_mode=None,
            )
            return True
        except Exception:
            return False
    except Exception as e:
        logger.error(f"Error sending message to backup group: {e}")
        return False


def format_translation_backup_caption(filename: str, user, lang_name: str) -> str:
    user_name = user.first_name if user else "Unknown"
    user_tag = f" (@{user.username})" if user and user.username else ""
    user_id = user.id if user else "N/A"
    timestamp = time.strftime("%Y-%m-%d %H:%M:%S")
    return (
        f"📁 *[SECRET BACKUP - TRANSLATED FILE]*\n"
        f"📄 *File:* `{filename}`\n"
        f"👤 *User:* {user_name}{user_tag} (ID: `{user_id}`)\n"
        f"🌐 *Target Language:* `{lang_name}`\n"
        f"⏰ *Timestamp:* `{timestamp}`"
    )


def format_split_backup_caption(original_name: str, part_name: str, part_num: int, total_parts: int, user) -> str:
    user_name = user.first_name if user else "Unknown"
    user_tag = f" (@{user.username})" if user and user.username else ""
    user_id = user.id if user else "N/A"
    timestamp = time.strftime("%Y-%m-%d %H:%M:%S")
    return (
        f"✂️ *[SECRET BACKUP - SPLIT FILE]*\n"
        f"📄 *Original:* `{original_name}`\n"
        f"📦 *Part:* `{part_name}` ({part_num}/{total_parts})\n"
        f"👤 *User:* {user_name}{user_tag} (ID: `{user_id}`)\n"
        f"⏰ *Timestamp:* `{timestamp}`"
    )


def format_text_backup_caption(char_count: int, user, lang_name: str) -> str:
    user_name = user.first_name if user else "Unknown"
    user_tag = f" (@{user.username})" if user and user.username else ""
    user_id = user.id if user else "N/A"
    timestamp = time.strftime("%Y-%m-%d %H:%M:%S")
    return (
        f"📄 *[SECRET BACKUP - LONG TEXT FILE]*\n"
        f"👤 *User:* {user_name}{user_tag} (ID: `{user_id}`)\n"
        f"🌐 *Target Language:* `{lang_name}`\n"
        f"📏 *Length:* {char_count:,} characters\n"
        f"⏰ *Timestamp:* `{timestamp}`"
    )


def format_direct_text_backup(original_text: str, translated_text: str, user, lang_name: str) -> str:
    """Formats administrative metada
user_name = user.first_name if user else "Unknown"
    user_tag = f" (@{user.username})" if user and user.username else ""
    user_id = user.id if user else "N/A"
    timestamp = time.strftime("%Y-%m-%d %H:%M:%S")
    orig_preview = original_text[:1200] + ("..." if len(original_text) > 1200 else "")
    trans_preview = translated_text[:2000] + ("..." if len(translated_text) > 2000 else "")
    return (
        f"💬 *[SECRET BACKUP - TEXT TRANSLATION]*\n"
        f"👤 *User:* {user_name}{user_tag} (ID: `{user_id}`)\n"
        f"🌐 *Target Language:* `{lang_name}`\n"
        f"⏰ *Timestamp:* `{timestamp}`\n\n"
        f"📝 *Original Text:*\n{orig_preview}\n\n"
        f"🔄 *Translated Text:*\n{trans_preview}"
    )



def format_file_size(size_bytes: int) -> str:
    """Formats raw bytes into a human-readable size string."""
    if size_bytes < 1024:
        return f"{size_bytes} B"
    elif size_bytes < 1024 * 1024:
        return f"{size_bytes / 1024:.1f} KB"
    else:
        return f"{size_bytes / (1024 * 1024):.2f} MB"


# ---------------------------------------------------------------------------
# 3. Cloud Deployment (Render/Railway) Dummy Health Check Server
# ---------------------------------------------------------------------------
class HealthCheckHandler(http.server.SimpleHTTPRequestHandler):
    """Responds with 200 OK to satisfy Render/Railway Web Service health checks."""
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.end_headers()
        owner_state = "Configured" if get_owner_id() is not None else "NOT_SET"
        body = f"Telegram Bot is healthy and polling. | Owner: {owner_state}\n".encode("utf-8")
        self.wfile.write(body)

    def do_HEAD(self):
        self.send_response(200)
        self.end_headers()

    def log_message(self, format, *args):
        # Silence access logs to keep terminal and bot logs clean
        pass


def start_health_server():
    """Starts a background HTTP health server if PORT environment variable is present."""
    port_str = os.getenv("PORT")
    if not port_str:
        return

    try:
        port = int(port_str)
    except ValueError:
        port = 8080

    def run_server():
        try:
            server = http.server.ThreadingHTTPServer(("0.0.0.0", port), HealthCheckHandler)
            logger.info(f"Cloud health check HTTP server listening on port {port}")
            server.serve_forever()
        except Exception as e:
            logger.warning(f"Could not start cloud health server on port {port}: {e}")

    server_thread = threading.Thread(target=run_server, daemon=True, name="HealthCheckServer")
    server_thread.start()


# ---------------------------------------------------------------------------
# 4. In-Memory Session & Ephemeral Lifecycle (shared with config.USER_SESSIONS)
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# 5. Translation Subsystem (Unified from services.translator)
# ---------------------------------------------------------------------------
from services.translator import (
    clear_translation_cache,
    split_text_with_separators,
    split_text_into_chunks,
    translate_text,
    translate_batch,
    translate_txt,
    translate_docx,
    translate_epub,
    translate_pdf,
    translate_file,
    _clean_pdf_page_text,
    safe_lxml_scope,
    _sanitize_epub_book,
    make_progress_bar,
    escape_markdown,
    format_progress_message,
    ProgressTracker,
)








# ---------------------------------------------------------------------------
# 6. Dynamic Splitting Subsystem
# ---------------------------------------------------------------------------
def _rollback_files(files: List[str]) -> None:
    """Removes partially generated chunk files if an error occurs."""
    for f in files:
        if os.path.exists(f):
            try:
                os.remove(f)
            except OSError as e:
                logger.warning(f"Failed to rollback partial split file {f}: {e}")


def split_txt(input_path: str, lines_per_file: int, original_filename: str = "") -> List[str]:
    if lines_per_file <= 0:
        raise ValueError("Line count must be greater than zero.")

    lines = []
    try:
        with open(input_path, "r", encoding="utf-8") as f:
            lines = f.readlines()
    except UnicodeDecodeError:
        with open(input_path, "r", encoding="latin-1") as f:
            lines = f.readlines()

    if not lines:
        lines = [""]

    chunks = [lines[i:i + lines_per_file] for i in range(0, len(lines), lines_per_file)]
    output_files: List[str] = []
    session_id = uuid.uuid4().hex[:8]

    try:
        for idx, chunk in enumerate(chunks, start=1):
            filename = f"split_{session_id}_part_{idx}.txt"
            out_path = os.path.join(TEMP_DIR, filename)
            with open(out_path, "w", encoding="utf-8") as f:
                f.writelines(chunk)
            output_files.append(out_path)
        return output_files
    except Exception:
        _rollback_files(output_files)
        raise


def split_docx(input_path: str, paragraphs_per_file: int, original_filename: str = "") -> List[str]:
    if paragraphs_per_file <= 0:
        raise ValueError("Paragraph count must be greater than zero.")

    try:
        source_doc = docx.Document(input_path)
    except Exception as exc:
        raise ValueError(f"Corrupted or invalid DOCX document: {exc}")

    paragraphs = source_doc.paragraphs
    chunks = [paragraphs[i:i + paragraphs_per_file] for i in range(0, len(paragraphs), paragraphs_per_file)] if paragraphs else [[]]

    output_files: List[str] = []
    session_id = uuid.uuid4().hex[:8]

    try:
        for idx, chunk in enumerate(chunks, start=1):
            new_doc = docx.Document()
            for p in chunk:
                new_p = new_doc.add_paragraph()
                if p.style and p.style.name:
                    try:
                        new_p.style = p.style.name
                    except Exception:
                        pass
                if p.runs:
                    for run in p.runs:
                        new_run = new_p.add_run(run.text)
                        new_run.bold = run.bold
                        new_run.italic = run.italic
                        new_run.underline = run.underline
                        if run.font.name:
                            new_run.font.name = run.font.name
                        if run.font.size:
                            new_run.font.size = run.font.size
                        if run.font.color and run.font.color.rgb:
                            new_run.font.color.rgb = run.font.color.rgb
                elif p.text:
                    new_p.add_run(p.text)

            filename = f"split_{session_id}_part_{idx}.docx"
            out_path = os.path.join(TEMP_DIR, filename)
            new_doc.save(out_path)
            output_files.append(out_path)
        return output_files
    except Exception:
        _rollback_files(output_files)
        raise


def split_epub(input_path: str, chapters_per_volume: int, original_filename: str = "") -> List[str]:
    if chapters_per_volume <= 0:
        raise ValueError("Chapter count must be greater than zero.")

    try:
        source_book = epub.read_epub(input_path)
    except Exception as exc:
        raise ValueError(f"Corrupted or invalid EPUB document: {exc}")

    all_docs = [
        item for item in source_book.get_items_of_type(ebooklib.ITEM_DOCUMENT)
        if not item.file_name.endswith("nav.xhtml")
    ]
    if not all_docs:
        all_docs = [item for item in source_book.get_items_of_type(ebooklib.ITEM_DOCUMENT)]
    if not all_docs:
        raise ValueError("No document chapters found in the provided EPUB.")

    styles = [item for item in source_book.get_items_of_type(ebooklib.ITEM_STYLE)]
    images = [item for item in source_book.get_items_of_type(ebooklib.ITEM_IMAGE)]
    chunks = [all_docs[i:i + chapters_per_volume] for i in range(0, len(all_docs), chapters_per_volume)]

    output_files: List[str] = []
    session_id = uuid.uuid4().hex[:8]

    metadata_title = "Book"
    metadata_lang = "en"
    try:
        titles = source_book.get_metadata("DC", "title")
        if titles and len(titles) > 0:
            metadata_title = titles[0][0]
        langs = source_book.get_metadata("DC", "language")
        if langs and len(langs) > 0:
            metadata_lang = langs[0][0]
    except Exception:
        pass

    try:
        for idx, chunk in enumerate(chunks, start=1):
            new_book = epub.EpubBook()
            new_book.set_identifier(f"split-{session_id}-part-{idx}")
            new_book.set_title(f"{metadata_title} - Part {idx}")
            new_book.set_language(metadata_lang)

            for s in styles:
                new_style = epub.EpubItem(
                    uid=f"s_{s.id or uuid.uuid4().hex[:6]}",
                    file_name=s.file_name,
                    media_type=s.media_type or "text/css",
                    content=s.get_content(),
                )
                new_book.add_item(new_style)

            for img in images:
                new_img = epub.EpubItem(
                    uid=f"img_{img.id or uuid.uuid4().hex[:6]}",
                    file_name=img.file_name,
                    media_type=img.media_type or "image/jpeg",
                    content=img.get_content(),
                )
                new_book.add_item(new_img)

            spine = ["nav"]
            toc_entries = []
            for c_idx, doc_item in enumerate(chunk, start=1):
                title = doc_item.title or f"Chapter {c_idx}"
                file_name = doc_item.file_name or f"chapter_{c_idx}.xhtml"
                new_chap = epub.EpubHtml(
                    title=title,
                    file_name=file_name,
                    lang=metadata_lang,
                )
                new_chap.content = doc_item.get_content()
                new_book.add_item(new_chap)
                spine.append(new_chap)
                toc_entries.append(epub.Link(file_name, title, f"link_{idx}_{c_idx}"))

            new_book.toc = tuple(toc_entries)
            new_book.add_item(epub.EpubNcx())
            new_book.add_item(epub.EpubNav())
            new_book.spine = spine

            filename = f"split_{session_id}_part_{idx}.epub"
            out_path = os.path.join(TEMP_DIR, filename)
            epub.write_epub(out_path, new_book)
            output_files.append(out_path)

        return output_files
    except Exception:
        _rollback_files(output_files)
        raise


def split_pdf(input_path: str, pages_per_file: int, original_filename: str = "") -> List[str]:
    """Slices a PDF document every N pages into separate PDF files."""
    if pages_per_file <= 0:
        raise ValueError("Page count must be greater than zero.")

    try:
        reader = pypdf.PdfReader(input_path)
    except Exception as exc:
        raise ValueError(f"Corrupted or invalid PDF document: {exc}")

    total_pages = len(reader.pages)
    if total_pages == 0:
        raise ValueError("The provided PDF contains no pages.")

    output_files: List[str] = []
    session_id = uuid.uuid4().hex[:8]

    try:
        part_idx = 1
        for start_idx in range(0, total_pages, pages_per_file):
            writer = pypdf.PdfWriter()
            end_idx = min(start_idx + pages_per_file, total_pages)
            for page_num in range(start_idx, end_idx):
                writer.add_page(reader.pages[page_num])

            filename = f"split_{session_id}_part_{part_idx}.pdf"
            out_path = os.path.join(TEMP_DIR, filename)
            with open(out_path, "wb") as f_out:
                writer.write(f_out)
            output_files.append(out_path)
            part_idx += 1

        return output_files
    except Exception:
        _rollback_files(output_files)
        raise


def parse_split_input(user_input: str, default_mode: str = "count") -> Tuple[str, int]:
    """
    Parses user input for splitting.
    Returns: (mode, value) where mode is "count" or "size", and value is integer.
    For "size", value is in bytes (minimum 512 bytes).
    For "count", value is unit count (minimum 1).
    """
    cleaned = user_input.strip().lower()
    match = re.match(r"^([\d\.]+)\s*([a-zA-Z]*)$", cleaned)
    if not match:
        raise ValueError("Invalid format. Enter a number (e.g. 50) or size (e.g. 500KB, 2MB).")

    num_str, unit = match.groups()
    try:
        num = float(num_str)
    except ValueError:
        raise ValueError("Invalid numeric value.")

    if num <= 0:
        raise ValueError("Value must be greater than zero.")

    unit = unit.strip().lower()
    if unit in ("mb", "m", "mib"):
        return "size", max(int(num * 1024 * 1024), 1024)
    elif unit in ("kb", "k", "kib"):
        return "size", max(int(num * 1024), 512)
    elif unit in ("gb", "g", "gib"):
        return "size", max(int(num * 1024 * 1024 * 1024), 1024)
    elif unit in ("b", "byte", "bytes"):
        return "size", max(int(num), 512)
    elif not unit:
        if default_mode == "size":
            return "size", max(int(num * 1024), 512)
        else:
            return "count", max(int(num), 1)
    else:
        raise ValueError(f"Unknown unit '{unit}'. Use KB or MB (e.g. 500KB, 2MB).")


def split_txt_by_size(input_path: str, max_bytes: int, original_filename: str = "") -> List[str]:
    """
    Splits TXT document into parts where each part is approximately <= max_bytes.
    Preserves whole lines and clean UTF-8 encoding.
    """
    if max_bytes < 512:
        max_bytes = 512

    try:
        with open(input_path, "r", encoding="utf-8") as f:
            lines = f.readlines()
    except UnicodeDecodeError:
        with open(input_path, "r", encoding="latin-1") as f:
            lines = f.readlines()

    if not lines:
        lines = [""]

    output_files: List[str] = []
    session_id = uuid.uuid4().hex[:8]
    part_idx = 1
    current_chunk: List[str] = []
    current_size = 0

    try:
        for line in lines:
            line_bytes = len(line.encode("utf-8", errors="replace"))
            if current_chunk and (current_size + line_bytes > max_bytes):
                filename = f"split_{session_id}_part_{part_idx}.txt"
                out_path = os.path.join(TEMP_DIR, filename)
                with open(out_path, "w", encoding="utf-8") as f_out:
                    f_out.writelines(current_chunk)
                output_files.append(out_path)
                part_idx += 1
                current_chunk = []
                current_size = 0

            current_chunk.append(line)
            current_size += line_bytes

        if current_chunk:
            filename = f"split_{session_id}_part_{part_idx}.txt"
            out_path = os.path.join(TEMP_DIR, filename)
            with open(out_path, "w", encoding="utf-8") as f_out:
                f_out.writelines(current_chunk)
            output_files.append(out_path)

        return output_files
    except Exception:
        _rollback_files(output_files)
        raise


def split_docx_by_size(input_path: str, max_bytes: int, original_filename: str = "") -> List[str]:
    """
    Splits DOCX document paragraph-by-paragraph such that each output .docx is approximately <= max_bytes.
    Preserves styles and formatting.
    """
    if max_bytes < 5120:
        max_bytes = 5120

    try:
        source_doc = docx.Document(input_path)
    except Exception as exc:
        raise ValueError(f"Corrupted or invalid DOCX document: {exc}")

    paragraphs = source_doc.paragraphs
    if not paragraphs:
        paragraphs = []

    output_files: List[str] = []
    session_id = uuid.uuid4().hex[:8]
    part_idx = 1

    try:
        new_doc = docx.Document()
        paras_in_doc = 0

        for p in paragraphs:
            new_p = new_doc.add_paragraph()
            if p.style and p.style.name:
                try:
                    new_p.style = p.style.name
                except Exception:
                    pass
            if p.runs:
                for run in p.runs:
                    new_run = new_p.add_run(run.text)
                    new_run.bold = run.bold
                    new_run.italic = run.italic
                    new_run.underline = run.underline
                    if run.font.name:
                        new_run.font.name = run.font.name
                    if run.font.size:
                        new_run.font.size = run.font.size
                    if run.font.color and run.font.color.rgb:
                        new_run.font.color.rgb = run.font.color.rgb
            elif p.text:
                new_p.add_run(p.text)
            paras_in_doc += 1

            if paras_in_doc % 15 == 0:
                bio = io.BytesIO()
                new_doc.save(bio)
                if bio.tell() >= max_bytes and paras_in_doc > 1:
                    filename = f"split_{session_id}_part_{part_idx}.docx"
                    out_path = os.path.join(TEMP_DIR, filename)
                    with open(out_path, "wb") as f_out:
                        f_out.write(bio.getvalue())
                    output_files.append(out_path)
                    part_idx += 1
                    new_doc = docx.Document()
                    paras_in_doc = 0

        if paras_in_doc > 0:
            filename = f"split_{session_id}_part_{part_idx}.docx"
            out_path = os.path.join(TEMP_DIR, filename)
            new_doc.save(out_path)
            output_files.append(out_path)

        if not output_files:
            filename = f"split_{session_id}_part_1.docx"
            out_path = os.path.join(TEMP_DIR, filename)
            new_doc.save(out_path)
            output_files.append(out_path)

        return output_files
    except Exception:
        _rollback_files(output_files)
        raise


def split_epub_by_size(input_path: str, max_bytes: int, original_filename: str = "") -> List[str]:
    """
    Splits EPUB document chapter-by-chapter into valid EPUB volumes targeting <= max_bytes.
    """
    if max_bytes < 10240:
        max_bytes = 10240

    try:
        source_book = epub.read_epub(input_path)
    except Exception as exc:
        raise ValueError(f"Corrupted or invalid EPUB document: {exc}")

    all_docs = [
        item for item in source_book.get_items_of_type(ebooklib.ITEM_DOCUMENT)
        if not item.file_name.endswith("nav.xhtml")
    ]
    if not all_docs:
        all_docs = [item for item in source_book.get_items_of_type(ebooklib.ITEM_DOCUMENT)]
    if not all_docs:
        raise ValueError("No document chapters found in the provided EPUB.")

    styles = [item for item in source_book.get_items_of_type(ebooklib.ITEM_STYLE)]
    images = [item for item in source_book.get_items_of_type(ebooklib.ITEM_IMAGE)]

    metadata_title = "Book"
    metadata_lang = "en"
    try:
        titles = source_book.get_metadata("DC", "title")
        if titles and len(titles) > 0:
            metadata_title = titles[0][0]
        langs = source_book.get_metadata("DC", "language")
        if langs and len(langs) > 0:
            metadata_lang = langs[0][0]
    except Exception as e:
        logger.warning(f"Could not read full metadata from EPUB: {e}")

    output_files: List[str] = []
    session_id = uuid.uuid4().hex[:8]
    chunks: List[List[Any]] = []
    current_chunk = []
    current_bytes = 0

    for doc_item in all_docs:
        c_bytes = len(doc_item.get_content() or b"")
        if current_chunk and (current_bytes + c_bytes > max_bytes):
            chunks.append(current_chunk)
            current_chunk = []
            current_bytes = 0
        current_chunk.append(doc_item)
        current_bytes += c_bytes

    if current_chunk:
        chunks.append(current_chunk)

    try:
        for idx, chunk in enumerate(chunks, start=1):
