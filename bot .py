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
    HealthCheckHandler,
    start_health_server,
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
    """Formats administrative metadata and content for direct plain text translations."""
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
# 3. Cloud Health Check (delegated to config.start_health_server) & Safe Markdown Helpers
# ---------------------------------------------------------------------------
def _strip_md_for_fallback(text: str) -> str:
    return text.replace("*", "").replace("`", "").replace("_", "")


async def _safe_reply_md(message, text: str, reply_markup=None):
    """Sends a Markdown reply with automatic plain-text fallback on BadRequest."""
    try:
        return await message.reply_text(text, reply_markup=reply_markup, parse_mode=ParseMode.MARKDOWN)
    except BadRequest:
        return await message.reply_text(_strip_md_for_fallback(text), reply_markup=reply_markup)


async def _safe_send_md(chat, text: str, reply_markup=None):
    """Sends a Markdown chat message with automatic plain-text fallback on BadRequest."""
    try:
        return await chat.send_message(text, reply_markup=reply_markup, parse_mode=ParseMode.MARKDOWN)
    except BadRequest:
        return await chat.send_message(_strip_md_for_fallback(text), reply_markup=reply_markup)


async def _safe_edit_md(msg, text: str, reply_markup=None):
    """Edits a Markdown message with automatic plain-text fallback on BadRequest."""
    try:
        return await msg.edit_text(text, reply_markup=reply_markup, parse_mode=ParseMode.MARKDOWN)
    except BadRequest as exc:
        if "not modified" in str(exc).lower():
            return msg
        return await msg.edit_text(_strip_md_for_fallback(text), reply_markup=reply_markup)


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
            _sanitize_epub_book(new_book, metadata_lang)
            with safe_lxml_scope():
                epub.write_epub(out_path, new_book)
            output_files.append(out_path)

        return output_files
    except Exception:
        _rollback_files(output_files)
        raise


def split_pdf_by_size(input_path: str, max_bytes: int, original_filename: str = "") -> List[str]:
    """
    Splits PDF document page-by-page such that each generated PDF part is approximately <= max_bytes.
    Guarantees valid, uncorrupted PDF documents.
    """
    import pypdf
    if max_bytes < 5120:
        max_bytes = 5120

    try:
        reader = pypdf.PdfReader(input_path)
    except Exception as exc:
        raise ValueError(f"Corrupted or invalid PDF document: {exc}")

    total_pages = len(reader.pages)
    if total_pages == 0:
        raise ValueError("The provided PDF contains no pages.")

    output_files: List[str] = []
    session_id = uuid.uuid4().hex[:8]
    part_idx = 1

    try:
        writer = pypdf.PdfWriter()
        pages_in_writer = 0

        for page_num in range(total_pages):
            page = reader.pages[page_num]
            test_bio = io.BytesIO()
            writer.add_page(page)
            pages_in_writer += 1
            writer.write(test_bio)
            current_size = test_bio.tell()

            if current_size > max_bytes and pages_in_writer > 1:
                prev_writer = pypdf.PdfWriter()
                for p_idx in range(page_num - (pages_in_writer - 1), page_num):
                    prev_writer.add_page(reader.pages[p_idx])

                filename = f"split_{session_id}_part_{part_idx}.pdf"
                out_path = os.path.join(TEMP_DIR, filename)
                with open(out_path, "wb") as f_out:
                    prev_writer.write(f_out)
                output_files.append(out_path)
                part_idx += 1

                writer = pypdf.PdfWriter()
                writer.add_page(page)
                pages_in_writer = 1

        if pages_in_writer > 0:
            filename = f"split_{session_id}_part_{part_idx}.pdf"
            out_path = os.path.join(TEMP_DIR, filename)
            with open(out_path, "wb") as f_out:
                writer.write(f_out)
            output_files.append(out_path)

        return output_files
    except Exception:
        _rollback_files(output_files)
        raise


def split_file(
    input_path: str,
    ext: str,
    chunk_size: int,
    original_filename: str,
    split_mode: str = "count",
) -> List[str]:
    """Router for file splitting based on format extension and mode ('count' vs 'size')."""
    ext = ext.lower()
    if split_mode == "size":
        if ext == ".txt":
            return split_txt_by_size(input_path, max_bytes=chunk_size, original_filename=original_filename)
        elif ext == ".docx":
            return split_docx_by_size(input_path, max_bytes=chunk_size, original_filename=original_filename)
        elif ext == ".epub":
            return split_epub_by_size(input_path, max_bytes=chunk_size, original_filename=original_filename)
        elif ext == ".pdf":
            return split_pdf_by_size(input_path, max_bytes=chunk_size, original_filename=original_filename)
        else:
            raise ValueError(f"Unsupported file format: {ext}")
    else:
        if ext == ".txt":
            return split_txt(input_path, lines_per_file=chunk_size, original_filename=original_filename)
        elif ext == ".docx":
            return split_docx(input_path, paragraphs_per_file=chunk_size, original_filename=original_filename)
        elif ext == ".epub":
            return split_epub(input_path, chapters_per_volume=chunk_size, original_filename=original_filename)
        elif ext == ".pdf":
            return split_pdf(input_path, pages_per_file=chunk_size, original_filename=original_filename)
        else:
            raise ValueError(f"Unsupported file format: {ext}")


# ---------------------------------------------------------------------------
# 7. Resilient Telegram Helpers & Handlers
# ---------------------------------------------------------------------------
async def safe_send_document_with_retry(
    chat,
    document_path: str,
    filename: str,
    caption: Optional[str] = None,
    parse_mode: Optional[str] = None,
    max_retries: int = 3,
):
    """Transmits a document, automatically handling flood control and timeouts. Returns sent Message."""
    for attempt in range(max_retries):
        try:
            with open(document_path, "rb") as doc_file:
                msg = await chat.send_document(
                    document=doc_file,
                    filename=filename,
                    caption=caption,
                    parse_mode=parse_mode,
                )
            return msg
        except BadRequest as b_err:
            if parse_mode:
                try:
                    with open(document_path, "rb") as doc_file:
                        msg = await chat.send_document(
                            document=doc_file,
                            filename=filename,
                            caption=caption,
                            parse_mode=None,
                        )
                    return msg
                except Exception:
                    pass
            logger.error(f"Failed to send document: {b_err}")
            raise
        except RetryAfter as flood_err:
            wait_time = flood_err.retry_after + 1
            logger.warning(f"Telegram rate limit hit. Sleeping {wait_time}s (attempt {attempt + 1}/{max_retries})...")
            await asyncio.sleep(wait_time)
        except TimedOut:
            if attempt == max_retries - 1:
                raise
            await asyncio.sleep(1.0)
        except Exception as exc:
            if attempt == max_retries - 1:
                raise
            logger.warning(f"Error transmitting document (attempt {attempt + 1}/{max_retries}): {exc}")
            await asyncio.sleep(1.0)
    return None


def build_language_keyboard(current_lang: str) -> InlineKeyboardMarkup:
    """Builds an inline keyboard matrix with checkmark on current selection."""
    keyboard = []
    row = []
    for code, label in SUPPORTED_LANGUAGES.items():
        is_selected = (code == current_lang)
        button_text = f"✅ {label}" if is_selected else label
        row.append(InlineKeyboardButton(button_text, callback_data=f"set_lang:{code}"))
        if len(row) == 3:
            keyboard.append(row)
            row = []
    if row:
        keyboard.append(row)
    return InlineKeyboardMarkup(keyboard)


async def start_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    message = update.message or update.effective_message
    if not user or not message:
        return
    if not await enforce_user_access(update, context, action_label="/start"):
        return

    session = get_user_session(user.id)
    session.target_language = get_user_preferred_language(user.id)
    lang_name = SUPPORTED_LANGUAGES.get(session.target_language, session.target_language)

    safe_name = escape_md(user.first_name) or "Friend"
    log_activity(user.id, "command_start", status="allowed", username=getattr(user, "username", None), first_name=getattr(user, "first_name", None))

    admin_hint = ""
    if is_owner(user.id):
        admin_hint = "\n\n👑 *Owner Control:* Send /admin or /owner anytime to open your Control Panel."
    elif is_bot_admin(user.id):
        admin_hint = "\n\n🛡 *Admin Control:* Send /admin to open your permitted Admin Portal."

    group_hint = ""
    chat = update.effective_chat
    if chat and getattr(chat, "type", None) in ("group", "supergroup"):
        if not _is_group_processing_permitted(chat):
            group_hint = (
                "\n\nℹ️ _Note: Group message/file processing is disabled. "
                "Message me in private DM, or ask the Owner to enable this group in /admin._"
            )

    welcome_text = (
        f"👋 *Welcome, {safe_name}!*\n\n"
        "I am your production-grade *Document Translation & File Splitting Bot*.\n\n"
        "✨ *Core Capabilities:*\n"
        "• 📝 *Plain Text Translation:* Send any text to translate directly. "
        "Outputs > 4,000 characters are returned as an in-memory `.txt` file.\n"
        "• 📁 *Document Translation:* Upload `.txt`, `.docx`, `.epub`, or `.pdf` files. "
        "I preserve document formatting, structure, and styling.\n"
        "• ✂️ *Dynamic File Splitting:*\n"
        "   — `.pdf`: Split by pages per document\n"
        "   — `.epub`: Split by chapters per volume\n"
        "   — `.docx`: Split by paragraphs per file\n"
        "   — `.txt`: Split by lines per file\n\n"
        f"🌐 *Target Language:* `{lang_name}`\n"
        "Use /language to switch target language or /help for all commands."
        f"{admin_hint}"
        f"{group_hint}"
    )
    print(f"[*] Received /start from {safe_name} (ID: {user.id})")
    await _safe_reply_md(message, welcome_text)


async def help_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Shows available commands and usage instructions for approved users."""
    user = update.effective_user
    message = update.message or update.effective_message
    if not user or not message:
        return
    if not await enforce_user_access(update, context, action_label="/help"):
        return

    session = get_user_session(user.id)
    session.target_language = get_user_preferred_language(user.id)
    lang_name = SUPPORTED_LANGUAGES.get(session.target_language, session.target_language)

    help_text = (
        "📖 *Bot Commands & Usage*\n\n"
        "• Send any plain text → choose *Translate* or *Split*\n"
        "• Upload `.txt`, `.docx`, `.epub`, or `.pdf` → choose *Translate* or *Split*\n"
        "• /language — Switch target language (`" + lang_name + "`)\n"
        "• /status — Check active status & language\n"
        "• /start — Show welcome overview\n"
    )
    if is_owner(user.id):
        help_text += "• /admin — Open Super Owner Control Panel\n"
    elif is_bot_admin(user.id):
        help_text += "• /admin — Open Bot Admin Portal\n"

    await _safe_reply_md(message, help_text)


async def unknown_command_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handles unrecognized slash commands instead of silently ignoring users."""
    user = update.effective_user
    message = update.message or update.effective_message
    if not user or not message:
        return
    chat = update.effective_chat
    if chat and getattr(chat, "type", None) in ("group", "supergroup"):
        backup_id = str(get_backup_chat_id() or "")
        if backup_id and str(getattr(chat, "id", "")) == backup_id:
            return
    if not await enforce_user_access(update, context, action_label="unknown_command"):
        return
    await _safe_reply_md(
        message,
        "ℹ️ Unknown command. Send any text or `.txt`/`.docx`/`.epub`/`.pdf` file to translate or split, "
        "or use /help, /language, or /status.",
    )


async def language_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    message = update.message or update.effective_message
    if not user or not message:
        return
    if not await enforce_user_access(update, context, action_label="/language"):
        return

    session = get_user_session(user.id)
    session.target_language = get_user_preferred_language(user.id)

    raw_args = getattr(context, "args", None) if context else None
    if isinstance(raw_args, list) and raw_args:
        requested = " ".join(str(a) for a in raw_args).strip()
        resolved = resolve_language_input(requested)
        if resolved:
            set_user_language(user.id, resolved)
            set_user_preferred_language(user.id, resolved)
            log_activity(user.id, "set_language", details=f"lang={resolved}", status="allowed")
            lang_label = SUPPORTED_LANGUAGES[resolved]
            await _safe_reply_md(
                message,
                f"✅ *Target language updated to `{lang_label}`!*\n\n"
                "Any text or document you send/translate will now use this language.",
            )
            return

    reply_markup = build_language_keyboard(session.target_language)
    lang_label = SUPPORTED_LANGUAGES.get(session.target_language, session.target_language)

    prompt = (
        f"🌐 *Select Target Translation Language*\n\n"
        f"Currently selected: *{lang_label}*\n"
        "Choose a language below (or send `/language Tamil` / `/language zh-CN`):"
    )
    await _safe_reply_md(message, prompt, reply_markup=reply_markup)


async def callback_query_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query:
        return
    data = query.data or ""
    user = update.effective_user
    if not user:
        return

    # Admin & Owner Portal Callbacks (strict Owner / Bot Admin auth inside)
    if data.startswith("adm:"):
        await handle_admin_callback(update, context)
        return

    if not await enforce_user_access(update, context, action_label=f"callback:{data}", is_callback=True):
        return

    # Language selection
    if data.startswith("set_lang:"):
        target_code = data.split(":", 1)[1]
        if target_code in SUPPORTED_LANGUAGES:
            set_user_language(user.id, target_code)
            set_user_preferred_language(user.id, target_code)
            log_activity(user.id, "set_language", details=f"lang={target_code}", status="allowed")
            label = SUPPORTED_LANGUAGES[target_code]
            await query.answer(f"Language set to {label}!")
            try:
                await query.edit_message_reply_markup(reply_markup=build_language_keyboard(target_code))
            except Exception:
                pass
        return

    # Action buttons
    if data == "action_translate":
        await handle_action_translate(update, context)
        return
    if data == "action_split":
        await handle_action_split(update, context)
        return

    if data == "split_cancel":
        set_awaiting_split(user.id, False)
        await query.answer("Splitting cancelled.")
        try:
            await query.message.delete()
        except Exception:
            pass
        return

    if data.startswith("split_mode:"):
        mode = data.split(":", 1)[1]
        session = get_user_session(user.id)
        session.split_mode = mode
        set_awaiting_split(user.id, True)
        await query.answer()

        active_file = get_valid_active_file(user.id)
        if mode == "size":
            size_prompt = (
                "💾 *File Splitting by Size (KB / MB)*\n\n"
                "Enter the target size per file part:\n\n"
                "📌 *Examples:*\n"
                "• `500KB` or `250KB`\n"
                "• `1MB` or `2.5MB`\n"
                "• Or enter a number (e.g. `500` for 500 KB)\n\n"
                "_Please reply with your desired size._"
            )
            await _safe_reply_md(query.message, size_prompt)
        else:
            if active_file and active_file.name != "text_message.txt":
                ext = active_file.ext.lower()
                if ext == ".pdf":
                    prompt_text = "📖 *PDF Splitting by Pages*\n\nHow many pages per split PDF? (e.g. `5`, `10`, `20`)\n_Reply with a positive whole number._"
                elif ext == ".epub":
                    prompt_text = "📖 *EPUB Splitting by Chapters*\n\nHow many chapters per volume? (e.g. `5`, `10`)\n_Reply with a positive whole number._"
                elif ext == ".docx":
                    prompt_text = "📄 *DOCX Splitting by Paragraphs*\n\nHow many paragraphs per file? (e.g. `25`, `50`)\n_Reply with a positive whole number._"
                else:
                    prompt_text = "📝 *TXT Splitting by Lines*\n\nHow many lines per file? (e.g. `100`, `250`, `500`)\n_Reply with a positive whole number._"
            else:
                prompt_text = "📝 *Text Splitting by Lines*\n\nHow many lines per part? (e.g. `10`, `50`, `100`)\n_Reply with a positive whole number._"
            await _safe_reply_md(query.message, prompt_text)
        return

    await query.answer("Unknown action.")


async def handle_action_translate(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    user = update.effective_user
    if not user or not update.effective_chat:
        return

    if not await enforce_user_access(update, context, action_label="action_translate", is_callback=True):
        return

    session = get_user_session(user.id)
    session.target_language = get_user_preferred_language(user.id)
    lang_name = SUPPORTED_LANGUAGES.get(session.target_language, session.target_language)

    # 1. Plain Text Action Translation
    if session.active_text:
        await query.answer()
        raw_text = session.active_text
        status_msg = await _safe_send_md(
            update.effective_chat,
            f"⏳ *Translating text to {lang_name}...*",
        )
        try:
            loop = asyncio.get_running_loop()
            translated_text = await loop.run_in_executor(
                THREAD_POOL,
                translate_text,
                raw_text,
                session.target_language,
            )
            bot_inst = context.bot if context and context.bot else getattr(update, "_bot", None)
            await record_usage_event(
                bot_inst,
                user,
                update.effective_chat,
                stat_type="translation",
                action="translate_text",
                details=f"{len(raw_text)} chars -> {session.target_language}",
            )
            if len(translated_text) > TELEGRAM_MAX_MESSAGE_LENGTH:
                bio = io.BytesIO(translated_text.encode("utf-8"))
                bio.name = "translated_text.txt"
                sent_txt = await update.effective_chat.send_document(
                    document=bio,
                    filename="translated_text.txt",
                    caption=f"📄 *Text Translation Output* ({len(translated_text):,} chars)\n🌐 Language: `{lang_name}`",
                    parse_mode=ParseMode.MARKDOWN,
                )
                try:
                    bot_inst = context.bot if context and context.bot else getattr(update, "_bot", None)
                    text_cap = format_text_backup_caption(len(translated_text), user, lang_name)
                    bio.seek(0)
                    file_id = sent_txt.document.file_id if (sent_txt and getattr(sent_txt, "document", None)) else None
                    msg_id = sent_txt.message_id if sent_txt else None
                    chat_id_src = update.effective_chat.id if update.effective_chat else None
                    await send_to_backup_channel_silent(
                        bot=bot_inst,
                        document_bytes=bio,
                        filename="translated_text.txt",
                        caption=text_cap,
                        file_id=file_id,
                        from_chat_id=chat_id_src,
                        message_id=msg_id,
                    )
                except Exception as b_err:
                    logger.warning(f"Non-critical: Failed to archive text translation to backup group: {b_err}")
            else:
                await update.effective_chat.send_message(translated_text)
                try:
                    bot_inst = context.bot if context and context.bot else getattr(update, "_bot", None)
                    direct_backup_text = format_direct_text_backup(raw_text, translated_text, user, lang_name)
                    await send_backup_message_silent(bot=bot_inst, text=direct_backup_text)
                except Exception as b_err:
                    logger.warning(f"Non-critical: Failed to archive direct text to backup group: {b_err}")
            try:
                await status_msg.delete()
            except Exception:
                pass
        except Exception as exc:
            logger.error(f"Error during text translation: {redact_sensitive_text(str(exc))}", exc_info=True)
            safe_err = redact_sensitive_text(str(exc))[:200]
            await update.effective_chat.send_message(f"❌ Translation failed: {safe_err}")
        finally:
            clear_active_file(user.id, remove_file=True)
        return

    # 2. Document Action Translation
    active_file = get_valid_active_file(user.id)
    if not active_file:
        await query.answer("⚠️ File session expired or file not found. Please upload again.", show_alert=True)
        clear_active_file(user.id, remove_file=False)
        return

    await query.answer()

    try:
        status_msg = await update.effective_chat.send_message(
            format_progress_message(active_file.name, lang_name, 0, "Analyzing document structure..."),
            parse_mode=ParseMode.MARKDOWN,
        )
    except Exception:
        status_msg = await update.effective_chat.send_message(
            f"⏳ Translating {active_file.name} to {lang_name}... [0%]\nAnalyzing document structure...",
            parse_mode=None,
        )

    output_path = None

    try:
        loop = asyncio.get_running_loop()
        bot_inst = context.bot if context and context.bot else getattr(update, "_bot", None)
        tracker = ProgressTracker(
            bot=bot_inst,
            chat_id=update.effective_chat.id,
            message_id=status_msg.message_id,
            filename=active_file.name,
            lang_name=lang_name,
            loop=loop,
        )
        print(f"[*] Translating '{active_file.name}' to {lang_name} for {user.first_name}...")
        output_path = await loop.run_in_executor(
            THREAD_POOL,
            translate_file,
            active_file.path,
            active_file.ext,
            session.target_language,
            active_file.name,
            tracker.update,
        )

        stem, _ = os.path.splitext(active_file.name)
        clean_stem = re.sub(r'[\\/*?:"<>|\s]+', '_', stem).strip('_')[:40] or "document"
        out_ext = os.path.splitext(output_path)[1]
        out_filename = f"translated_{clean_stem}{out_ext}"

        sent_doc = await safe_send_document_with_retry(
            chat=update.effective_chat,
            document_path=output_path,
            filename=out_filename,
            caption=f"✅ *Translation Completed!*\n🌐 Language: {lang_name}",
            parse_mode=ParseMode.MARKDOWN,
        )
        print(f"[+] Successfully sent translated document '{out_filename}' to {user.first_name}!")

        # Silently archive translated file to backup group
        try:
            bot_inst = context.bot if context and context.bot else getattr(update, "_bot", None)
            backup_cap = format_translation_backup_caption(out_filename, user, lang_name)
            file_id = sent_doc.document.file_id if (sent_doc and getattr(sent_doc, "document", None)) else None
            msg_id = sent_doc.message_id if sent_doc else None
            chat_id_src = update.effective_chat.id if update.effective_chat else None
            await send_to_backup_channel_silent(
                bot=bot_inst,
                document_path=output_path,
                filename=out_filename,
                caption=backup_cap,
                file_id=file_id,
                from_chat_id=chat_id_src,
                message_id=msg_id,
            )
        except Exception as b_err:
            logger.warning(f"Non-critical: Failed to archive translated file to group: {b_err}")

        try:
            await record_usage_event(
                bot_inst,
                user,
                update.effective_chat,
                stat_type="translation",
                action="translate_file",
                details=f"{active_file.name} -> {session.target_language}",
            )
        except Exception:
            pass

        try:
            await status_msg.delete()
        except Exception:
            pass

    except Exception as exc:
        logger.error(f"Error during file translation: {redact_sensitive_text(str(exc))}", exc_info=True)
        safe_err = redact_sensitive_text(str(exc)).replace("`", "'")[:250]
        try:
            await update.effective_chat.send_message(
                f"❌ *Translation Failed:*\n`{safe_err}`\n\nPlease try again.",
                parse_mode=ParseMode.MARKDOWN,
            )
        except Exception:
            await update.effective_chat.send_message(
                f"❌ Translation Failed: {safe_err}\n\nPlease try again."
            )
    finally:
        if output_path and os.path.exists(output_path):
            try:
                os.remove(output_path)
            except OSError:
                pass
        clear_active_file(user.id, remove_file=True)


async def handle_action_split(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    user = update.effective_user
    if not user:
        return

    if not await enforce_user_access(update, context, action_label="action_split", is_callback=True):
        return

    session = get_user_session(user.id)
    active_file = get_valid_active_file(user.id)
    if not active_file and not session.active_text:
        await query.answer("⚠️ Session expired. Please send your document or text again.", show_alert=True)
        clear_active_file(user.id, remove_file=False)
        return

    set_awaiting_split(user.id, True)
    await query.answer()

    keyboard = [
        [
            InlineKeyboardButton("🔢 By Lines / Pages", callback_data="split_mode:count"),
            InlineKeyboardButton("💾 By File Size (KB/MB)", callback_data="split_mode:size"),
        ],
        [
            InlineKeyboardButton("❌ Cancel", callback_data="split_cancel"),
        ],
    ]
    reply_markup = InlineKeyboardMarkup(keyboard)

    file_label = (active_file.name if active_file else "Text Message").replace("`", "'")
    prompt_text = (
        f"✂️ *Choose Split Method for `{file_label}`:*\n\n"
        "• 🔢 *By Count:* Split by lines, paragraphs, pages, or chapters.\n"
        "• 💾 *By File Size:* Split by maximum size (e.g. `500KB`, `2MB`).\n\n"
        "Select an option below:"
    )
    await _safe_reply_md(query.message, prompt_text, reply_markup=reply_markup)


def _is_group_processing_permitted(chat) -> bool:
    """
    Determines whether passive text/document processing is allowed in the chat.
    - Private chats: allowed (still subject to mandatory per-user Owner approval).
    - Backup group & non-allowed groups: ignored silently to protect privacy.
    - Owner-allowed groups: allowed ONLY when individual user is also Owner-approved.
    """
    if not chat:
        return True
    c_type = getattr(chat, "type", "private")
    if c_type not in ("group", "supergroup"):
        return True
    raw_cid = getattr(chat, "id", None)
    if not isinstance(raw_cid, int) or isinstance(raw_cid, bool):
        return False
    cid = raw_cid

    backup_id = str(get_backup_chat_id() or "")
    if backup_id and str(cid) == backup_id:
        return False

    upsert_group(cid, getattr(chat, "title", None), c_type)
    if get_setting("allow_groups", "0") != "1":
        return False
    return is_group_allowed(cid)


def _is_direct_bot_interaction(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    """
    Detects direct interactions in a group (document upload, reply to bot, or @bot mention)
    while ignoring unrelated casual group chatter. Safe against MagicMock objects in tests.
    """
    msg = update.message or update.effective_message
    if not msg:
        return False
    doc = getattr(msg, "document", None)
    if doc is not None and isinstance(getattr(doc, "file_id", None), str):
        return True

    bot_obj = getattr(context, "bot", None) if context else None
    bot_id = getattr(bot_obj, "id", None)
    reply_msg = getattr(msg, "reply_to_message", None)
    if isinstance(bot_id, int) and not isinstance(bot_id, bool) and reply_msg is not None:
        reply_from = getattr(reply_msg, "from_user", None)
        if getattr(reply_from, "id", None) == bot_id:
            return True

    bot_uname = getattr(bot_obj, "username", None)
    if isinstance(bot_uname, str) and bot_uname:
        tag = f"@{bot_uname.lower()}"
        for field_name in ("text", "caption"):
            val = getattr(msg, field_name, None)
            if isinstance(val, str) and tag in val.lower():
                return True
    return False


async def _ensure_group_or_direct_notice(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    action_label: str,
) -> bool:
    """
    Permits private chats and Owner-enabled groups; on disabled groups, handles direct
    interactions via mandatory access check + informative notice while staying silent on chatter.
    """
    chat = update.effective_chat
    if _is_group_processing_permitted(chat):
        return True

    c_type = getattr(chat, "type", "private") if chat else "private"
    if c_type not in ("group", "supergroup"):
        return True

    raw_cid = getattr(chat, "id", None)
    backup_id = str(get_backup_chat_id() or "")
    if backup_id and raw_cid is not None and str(raw_cid) == backup_id:
        return False

    if not _is_direct_bot_interaction(update, context):
        return False

    if not await enforce_user_access(update, context, action_label=action_label):
        return False

    msg = update.message or update.effective_message
    if msg:
        await _safe_reply_md(
            msg,
            "🔒 *Group Processing Disabled*\n\n"
            "Please message me directly in private DM, or ask the Bot Owner to enable this group in `/admin` → *Group Management*.",
        )
    return False


async def document_upload_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _ensure_group_or_direct_notice(update, context, action_label="upload_document"):
        return
    message = update.message or update.effective_message
    if not message or not message.document:
        return
    user = update.effective_user
    if not user:
        return

    if not await enforce_user_access(update, context, action_label="upload_document"):
        return

    doc = message.document
    original_filename = doc.file_name or "document"
    safe_label_name = original_filename.replace("`", "'")
    ext = os.path.splitext(original_filename)[1].lower()

    if ext not in SUPPORTED_EXTENSIONS:
        supported_str = ", ".join(f"`{e}`" for e in sorted(SUPPORTED_EXTENSIONS))
        await _safe_reply_md(
            message,
            f"⚠️ *Unsupported File Format*\n\n"
            f"Received: `{safe_label_name}`\n"
            f"Supported formats: {supported_str}\n\n"
            "Please send a valid `.txt`, `.docx`, `.epub`, or `.pdf` file.",
        )
        return

    if doc.file_size and doc.file_size > 20 * 1024 * 1024:
        await _safe_reply_md(
            message,
            f"⚠️ *File Too Large*\n\nThe file `{safe_label_name}` ({format_file_size(doc.file_size)}) "
            "exceeds Telegram's 20 MB bot download limit.\nPlease upload a smaller file.",
        )
        return

    safe_name = sanitize_filename(original_filename)
    timestamp = int(time.time())
    temp_filename = f"temp_{user.id}_{timestamp}_{safe_name}"
    local_temp_path = os.path.join(TEMP_DIR, temp_filename)

    status_msg = await _safe_reply_md(message, "📥 *Downloading file asynchronously...*")

    try:
        tg_file = await doc.get_file()
        await tg_file.download_to_drive(custom_path=local_temp_path)
    except Exception as e:
        logger.error(f"Failed to download document from Telegram: {e}")
        if os.path.exists(local_temp_path):
            try:
                os.remove(local_temp_path)
            except OSError:
                pass
        await _safe_edit_md(status_msg, "❌ *Failed to download file from Telegram.* Please try again.")
        return

    set_active_file(user.id, path=local_temp_path, name=original_filename, ext=ext)
    try:
        cleanup_expired_temp_files()
    except Exception:
        pass

    session = get_user_session(user.id)
    session.target_language = get_user_preferred_language(user.id)
    lang_name = SUPPORTED_LANGUAGES.get(session.target_language, session.target_language)

    keyboard = [
        [
            InlineKeyboardButton("🌐 Translate File", callback_data="action_translate"),
            InlineKeyboardButton("✂️ Split File", callback_data="action_split"),
        ]
    ]
    reply_markup = InlineKeyboardMarkup(keyboard)
    file_size_str = format_file_size(doc.file_size or 0)
    caption_text = (
        f"📁 *Document Received:*\n`{safe_label_name}` ({file_size_str})\n\n"
        f"🌐 *Target Language:* `{lang_name}`\n"
        "Select an action to proceed:"
    )
    await _safe_edit_md(status_msg, caption_text, reply_markup=reply_markup)
    print(f"[*] Document '{original_filename}' received from {user.first_name} - awaiting action")


async def unsupported_media_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _ensure_group_or_direct_notice(update, context, action_label="media_message"):
        return
    if not await enforce_user_access(update, context, action_label="media_message"):
        return
    message = update.message or update.effective_message
    if message:
        await _safe_reply_md(
            message,
            "⚠️ *Unsupported Media Type*\n\n"
            "I process documents in `.txt`, `.docx`, `.epub`, or `.pdf` formats, "
            "or direct text messages for instant translation.\n\n"
            "Please send your file as an uncompressed document attachment.",
        )


async def text_message_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _ensure_group_or_direct_notice(update, context, action_label="text_message"):
        return
    message = update.message or update.effective_message
    if not message or not message.text:
        return
    user = update.effective_user
    if not user:
        return

    if await handle_admin_text_input(update, context):
        return

    if not await enforce_user_access(update, context, action_label="text_message"):
        return

    session = get_user_session(user.id)
    session.target_language = get_user_preferred_language(user.id)
    raw_text = message.text.strip()

    # Case 1: Answering split prompt with numeric count or size
    if session.awaiting_split_count:
        try:
            split_mode, split_value = parse_split_input(raw_text, default_mode=getattr(session, "split_mode", "count"))
        except ValueError as err:
            await _safe_reply_md(
                message,
                f"⚠️ *Invalid input!*\n{err}\n\nPlease enter a number (e.g. `50`) or size (e.g. `500KB`, `2MB`).",
            )
            return

        set_awaiting_split(user.id, False)
        active_file = get_valid_active_file(user.id)
        if not active_file:
            await _safe_reply_md(
                message,
                "⚠️ *Session Expired*\nYour uploaded document session has expired (files are stored for 30 mins). "
                "Please upload your document again to proceed.",
            )
            clear_active_file(user.id, remove_file=False)
            return

        if split_mode == "size":
            split_desc = f"max size ~{format_file_size(split_value)}"
        else:
            split_desc = f"chunks of {split_value}"

        safe_active_name = active_file.name.replace("`", "'")
        status_msg = await _safe_reply_md(
            message,
            f"✂️ *Splitting `{safe_active_name}` ({split_desc})...*\nPlease wait...",
        )

        generated_parts = []

        try:
            loop = asyncio.get_running_loop()
            generated_parts = await loop.run_in_executor(
                THREAD_POOL,
                split_file,
                active_file.path,
                active_file.ext,
                split_value,
                active_file.name,
                split_mode,
            )

            total_parts = len(generated_parts)
            await _safe_edit_md(
                status_msg,
                f"📤 *Generated {total_parts} part(s). Transmitting files...*",
            )

            for idx, part_path in enumerate(generated_parts, start=1):
                part_ext = os.path.splitext(part_path)[1]
                part_name = f"part_{idx}{part_ext}"
                await safe_send_document_with_retry(
                    chat=update.effective_chat,
                    document_path=part_path,
                    filename=part_name,
                    caption=f"📦 Part {idx} of {total_parts}",
                )

                if idx < total_parts:
                    await asyncio.sleep(0.3)

            await _safe_send_md(
                update.effective_chat,
                f"✅ *Splitting Completed!*\nSent {total_parts} file part(s).",
            )
            try:
                bot_inst = context.bot if context and context.bot else getattr(update, "_bot", None)
                await record_usage_event(
                    bot_inst,
                    user,
                    update.effective_chat,
                    stat_type="split",
                    action="split_file",
                    details=f"{active_file.name} -> {total_parts} parts ({split_desc})",
                )
            except Exception:
                pass

        except Exception as exc:
            logger.error(f"Error executing file split: {exc}", exc_info=True)
            safe_err = str(exc).replace("`", "'")
            try:
                await update.effective_chat.send_message(
                    f"❌ *Splitting Failed:*\n`{safe_err}`\n\nPlease try again.",
                    parse_mode=ParseMode.MARKDOWN,
                )
            except Exception:
                await update.effective_chat.send_message(
                    f"❌ Splitting Failed: {safe_err}\n\nPlease try again."
                )
        finally:
            for p in generated_parts:
                if os.path.exists(p):
                    try:
                        os.remove(p)
                    except OSError:
                        pass
            clear_active_file(user.id, remove_file=True)
            try:
                await status_msg.delete()
            except Exception:
                pass
        return

    # Case 2: Plain Text Action Selection (Translate Text or Split Text)
    safe_name = f"text_{user.id}_{int(time.time())}.txt"
    temp_path = os.path.join(TEMP_DIR, safe_name)
    with open(temp_path, "w", encoding="utf-8") as f:
        f.write(raw_text)

    set_active_file(user.id, path=temp_path, name="text_message.txt", ext=".txt")
    session.active_text = raw_text

    lang_name = SUPPORTED_LANGUAGES.get(session.target_language, session.target_language)
    keyboard = [
        [
            InlineKeyboardButton("🌐 Translate Text", callback_data="action_translate"),
            InlineKeyboardButton("✂️ Split Text", callback_data="action_split"),
        ]
    ]
    reply_markup = InlineKeyboardMarkup(keyboard)

    preview = (raw_text[:120] + "...") if len(raw_text) > 120 else raw_text
    clean_preview = preview.replace("*", "").replace("`", "").replace("_", "").replace("\\", "").strip()
    preview_line = f"_{clean_preview}_" if clean_preview else "`(text buffered)`"

    await _safe_reply_md(
        message,
        f"📝 *Text Received:* ({len(raw_text):,} characters)\n"
        f"{preview_line}\n\n"
        f"🌐 *Target Language:* `{lang_name}`\n\n"
        "Select an action to proceed:",
        reply_markup=reply_markup,
    )


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Catches uncaught exceptions without crashing polling or exposing secrets."""
    err = context.error

    if isinstance(err, InvalidToken):
        logger.critical("Authentication failed: Telegram API returned 401 Unauthorized (InvalidToken).")
        return

    if isinstance(err, RetryAfter):
        logger.warning(f"Telegram Flood Control triggered: Retry after {err.retry_after} seconds.")
        return

    if isinstance(err, (TimedOut, NetworkError)):
        logger.warning(f"Transient Telegram network error: {err}")
        return

    if isinstance(err, Conflict):
        logger.critical("Conflict: Another bot instance is polling with this token!")
        return

    if isinstance(err, Forbidden):
        logger.warning(f"Telegram Forbidden: {err} (Bot was blocked by user).")
        return

    if isinstance(err, BadRequest):
        logger.warning(f"Telegram BadRequest: {err}")
        return

    error_str = redact_sensitive_text(str(err))

    logger.error(f"Exception while handling update: {error_str}", exc_info=err)
    if isinstance(update, Update) and update.effective_chat:
        clean_err = error_str[:150].replace("`", "'")
        try:
            await update.effective_chat.send_message(
                f"⚠️ *An error occurred while processing:*\n`{clean_err}`\n\nPlease try again.",
                parse_mode=ParseMode.MARKDOWN,
            )
        except Exception:
            try:
                await update.effective_chat.send_message(
                    f"⚠️ An error occurred while processing: {clean_err}\n\nPlease try again."
                )
            except Exception:
                pass


async def status_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    /status: Shows system status and active language (approved users only).
    """
    user = update.effective_user
    chat = update.effective_chat
    if not user or not chat:
        return

    if not await enforce_user_access(update, context, action_label="/status"):
        return

    session = get_user_session(user.id)
    session.target_language = get_user_preferred_language(user.id)
    lang_name = SUPPORTED_LANGUAGES.get(session.target_language, session.target_language)

    status_text = (
        "⚙️ *Bot System Status*\n\n"
        "🤖 *Status:* Online & Active ✅\n"
        f"🌐 *Current Language:* `{lang_name}`\n\n"
        "✨ *Features:*\n"
        "• Send any text or document (`.txt`, `.docx`, `.epub`, `.pdf`)\n"
        "• Choose **Translate** or **Split** directly from the interactive buttons!"
    )

    await _safe_send_md(chat, status_text)


# ---------------------------------------------------------------------------
# 8. Application Builder & Entrypoint
# ---------------------------------------------------------------------------
def create_application():
    if not BOT_TOKEN:
        logger.error("TELEGRAM_BOT_TOKEN is not set. Cannot start bot.")
        return None

    if not is_valid_token_format(BOT_TOKEN):
        logger.warning(
            f"TELEGRAM_BOT_TOKEN '{mask_token(BOT_TOKEN)}' does not match standard pattern (<digits>:<35 chars>). "
            "Verification will occur with Telegram API during connection."
        )

    init_db()
    if get_owner_id() is None:
        logger.warning(
            "OWNER_ID environment variable is not set! Set OWNER_ID=<your_telegram_user_id> "
            "to enable the Permanent Super Owner Control Panel and approval notifications."
        )

    app = ApplicationBuilder().token(BOT_TOKEN).build()

    # Commands
    app.add_handler(CommandHandler("start", start_handler))
    app.add_handler(CommandHandler("help", help_handler))
    app.add_handler(CommandHandler("language", language_handler))
    app.add_handler(CommandHandler("status", status_handler))
    app.add_handler(CommandHandler("admin", admin_panel_handler))
    app.add_handler(CommandHandler("owner", admin_panel_handler))
    app.add_handler(CommandHandler("panel", admin_panel_handler))
    app.add_handler(CommandHandler("addadmin", addadmin_handler))
    app.add_handler(CommandHandler("removeadmin", removeadmin_handler))
    app.add_handler(CommandHandler("listadmins", listadmins_handler))
    app.add_handler(CommandHandler("approve", approve_command_handler))
    app.add_handler(CommandHandler("reject", reject_command_handler))
    app.add_handler(CommandHandler("revoke", revoke_command_handler))
    app.add_handler(CommandHandler("block", block_command_handler))
    app.add_handler(CommandHandler("unblock", unblock_command_handler))
    app.add_handler(CommandHandler("stats", stats_command_handler))
    app.add_handler(CommandHandler("users", users_command_handler))
    app.add_handler(CommandHandler("cancel", cancel_admin_action_handler))
    app.add_handler(CommandHandler("set_backup_group", set_backup_group_handler))

    # Group membership events
    app.add_handler(ChatMemberHandler(my_chat_member_handler, ChatMemberHandler.MY_CHAT_MEMBER))

    # Inline Keyboards
    app.add_handler(CallbackQueryHandler(callback_query_handler))

    # Documents (.txt, .docx, .epub, .pdf)
    app.add_handler(MessageHandler(filters.Document.ALL, document_upload_handler))

    # Unsupported Media Filter
    app.add_handler(
        MessageHandler(
            filters.PHOTO | filters.VIDEO | filters.VIDEO_NOTE | filters.AUDIO | filters.VOICE | filters.ANIMATION | filters.Sticker.ALL,
            unsupported_media_handler,
        )
    )

    # Text Messages
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, text_message_handler))

    # Unrecognized slash commands (must come after all CommandHandlers)
    app.add_handler(MessageHandler(filters.COMMAND, unknown_command_handler))

    # Error Handler
    app.add_error_handler(error_handler)

    # Periodic cleanup of expired temp files (every 15 min)
    if app.job_queue:
        async def scheduled_cleanup(ctx: ContextTypes.DEFAULT_TYPE):
            cleaned = cleanup_expired_temp_files()
            if cleaned > 0:
                logger.info(f"Periodic sweep pruned {cleaned} expired temporary files.")
        app.job_queue.run_repeating(scheduled_cleanup, interval=900, first=60)

    return app


def main() -> None:
    logger.info("Initializing Telegram Document Translation & Splitting Bot...")

    # Start dummy cloud health check HTTP server for Render/Railway if PORT is set
    start_health_server()

    # Prune any orphaned files from previous runs
    initial_clean = cleanup_expired_temp_files()
    if initial_clean > 0:
        logger.info(f"Startup sweep pruned {initial_clean} stale temporary files.")

    if not BOT_TOKEN:
        print(
            "\n" + "=" * 70 + "\n"
            "[CONFIG ERROR] TELEGRAM_BOT_TOKEN is missing!\n"
            "=" * 70 + "\n"
            "To launch the bot, create or edit the .env file containing:\n"
            "TELEGRAM_BOT_TOKEN=your_token_from_botfather\n\n"
            "Obtain your token by messaging @BotFather on Telegram.\n"
            "=" * 70 + "\n"
        )
        sys.exit(1)

    app = create_application()
    if not app:
        sys.exit(1)

    valid, bot_username, err = verify_telegram_token(BOT_TOKEN)
    bot_link = f"https://t.me/{bot_username}" if bot_username else "Telegram"

    print("\n" + "=" * 70)
    print(" 🚀 TELEGRAM BOT IS ONLINE & READY! / बॉट चालू हो गया है!")
    print("=" * 70)
    print(f" 🔗 Bot Username : @{bot_username}")
    print(f" 🌐 Direct Link  : {bot_link}")
    print("=" * 70)
    print(" 👉 Open the link above in Telegram and tap 'START'!")
    print(" 👉 Telegram में ऊपर दिए गए लिंक को खोलें और 'START' दबाएँ!")
    print("=" * 70 + "\n")

    logger.info(f"Bot configured with token: {mask_token(BOT_TOKEN)}")
    logger.info("Starting bot polling loop...")

    try:
        app.run_polling(drop_pending_updates=False, allowed_updates=Update.ALL_TYPES)
    except InvalidToken:
        print(
            "\n" + "=" * 70 + "\n"
            "[CRITICAL AUTHENTICATION ERROR] telegram.error.InvalidToken: Unauthorized\n"
            "=" * 70 + "\n"
            f"The token provided ({mask_token(BOT_TOKEN)}) was rejected by Telegram API (HTTP 401).\n"
            "Please verify or regenerate your token with @BotFather.\n"
            "=" * 70 + "\n"
        )
        sys.exit(1)
    except (NetworkError, TimedOut) as net_err:
        logger.error(f"Network connection to Telegram API failed: {net_err}")
        sys.exit(1)
    finally:
        try:
            from services.state_sync import flush_state_sync
            flush_state_sync(timeout=4.0)
        except Exception:
            pass
        logger.info("Shutting down worker thread pool...")
        THREAD_POOL.shutdown(wait=False)


if __name__ == "__main__":
    main()
