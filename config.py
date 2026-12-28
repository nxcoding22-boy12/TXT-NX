import os
import re
import time
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Optional, Tuple
from concurrent.futures import ThreadPoolExecutor
from dotenv import load_dotenv

import sys
import threading
import http.server
import requests

if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

# Base directory determination
BASE_DIR = Path(__file__).resolve().parent

# Explicitly load .env from the project base directory
ENV_FILE = BASE_DIR / ".env"
load_dotenv(dotenv_path=ENV_FILE)

# Logger setup
logger = logging.getLogger("telegram_doc_bot")


def mask_token(token: str) -> str:
    """Safely mask token for logs or user display without leaking secrets."""
    if not token:
        return "<EMPTY>"
    parts = token.split(":")
    if len(parts) == 2:
        return f"{parts[0]}:{'*' * 8}..."
    return f"{token[:4]}...{'*' * 8}"


def is_valid_token_format(token: str) -> bool:
    """Validate standard Telegram Bot Token syntax (<id>:<hash>)."""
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


def save_token_to_env(token: str, env_path: Path) -> None:
    """Safely updates or inserts TELEGRAM_BOT_TOKEN into the .env file."""
    lines = []
    found = False
    if env_path.exists():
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
    print(" Steps to get your token:")
    print(" 1. Open Telegram and search for @BotFather")
    print(" 2. Send /mybots, select your bot, and tap 'API Token'")
    print("    (or send /newbot to create a new bot)")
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


# Bot API Configuration (stripped of trailing spaces, carriage returns, or quotes)
RAW_BOT_TOKEN = (
    os.getenv("TELEGRAM_BOT_TOKEN")
    or os.getenv("BOT_TOKEN")
    or ""
).strip().strip('"').strip("'")
BOT_TOKEN = resolve_bot_token()

# Temporary storage directory path (configurable via .env, defaults to temp_storage)
env_temp_dir = os.getenv("TEMP_STORAGE_DIR", "temp_storage").strip().strip('"').strip("'")
TEMP_DIR = Path(env_temp_dir) if os.path.isabs(env_temp_dir) else (BASE_DIR / env_temp_dir).resolve()
TEMP_DIR.mkdir(parents=True, exist_ok=True)

# Session TTL (default 1800 seconds / 30 minutes)
try:
    SESSION_TTL_SECONDS = int(os.getenv("SESSION_TTL_SECONDS", "1800"))
except ValueError:
    SESSION_TTL_SECONDS = 1800

# Dedicated ThreadPoolExecutor for offloading CPU-heavy and network-blocking work
MAX_WORKERS = min(32, (os.cpu_count() or 2) * 2 + 4)
THREAD_POOL = ThreadPoolExecutor(max_workers=MAX_WORKERS, thread_name_prefix="doc_worker")

def normalize_language_code(code: Optional[str]) -> str:
    """Normalizes translation language codes while preserving regional tags like zh-CN / zh-TW."""
    val = (code or "").strip()
    if not val:
        return "hi"
    low = val.lower()
    if low in ("zh", "zh-cn", "zh_cn", "chinese"):
        return "zh-CN"
    if low in ("zh-tw", "zh_tw"):
        return "zh-TW"
    return low


# Default translation target language
DEFAULT_LANGUAGE = normalize_language_code(os.getenv("DEFAULT_LANGUAGE", "hi"))
DEFAULT_OWNER_CONTACT = "@Dragonsupreme"


def normalize_owner_contact(raw: Optional[str]) -> str:
    """Normalizes the public Owner contact handle/URL (defaults to @Dragonsupreme)."""
    val = (raw or "").strip().strip('"').strip("'").strip()
    if not val:
        return DEFAULT_OWNER_CONTACT
    if val.startswith(("http://", "https://", "@")):
        return val
    return f"@{val.lstrip('@')}"


def format_markdown_contact(contact: str) -> str:
    """Escapes Telegram Markdown v1 metacharacters inside a contact handle while keeping underscores visible."""
    cleaned = contact.replace("\\", "")
    for ch in ("*", "_", "`", "["):
        cleaned = cleaned.replace(ch, f"\\{ch}")
    return cleaned


def get_owner_contact() -> str:
    """
    Returns the public Owner support/contact username shown to unapproved/blocked users
    instead of exposing numeric Telegram IDs (defaults to @Dragonsupreme).
    """
    raw = os.getenv("OWNER_CONTACT", "").strip().strip('"').strip("'").strip()
    if "=" in raw and raw.upper().startswith("OWNER_CONTACT="):
        raw = raw.split("=", 1)[1].strip()
    return normalize_owner_contact(raw)

# Permanent Super Owner Telegram User ID (set via OWNER_ID environment variable)
def get_owner_id() -> Optional[int]:
    """
    Returns the Permanent Super Owner Telegram User ID from OWNER_ID env var.
    Only this ID has irrevocable Super Owner authority. Never derived from group roles.
    Tolerates accidental key whitespace/casing or pasted 'OWNER_ID=...' value in cloud UIs.
    """
    raw = os.getenv("OWNER_ID", "").strip()
    if not raw:
        for k, v in os.environ.items():
            if k.strip().upper() in ("OWNER_ID", "BOT_OWNER_ID", "SUPER_OWNER_ID") and str(v).strip():
                raw = str(v).strip()
                break
    raw = raw.strip().strip('"').strip("'").strip()
    if "=" in raw and raw.upper().startswith(("OWNER_ID=", "BOT_OWNER_ID=", "SUPER_OWNER_ID=")):
        raw = raw.split("=", 1)[1].strip()
    if not raw:
        return None
    try:
        val = int(raw)
        return val if val > 0 else None
    except ValueError:
        logger.warning("Invalid OWNER_ID environment variable value; must be a numeric Telegram User ID.")
        return None


def parse_id_list_env(var_name: str) -> list:
    """Parses comma/whitespace-separated numeric Telegram User IDs from an environment variable."""
    raw = os.getenv(var_name, "").strip()
    if not raw:
        for k, v in os.environ.items():
            if k.strip().upper() == var_name.upper() and str(v).strip():
                raw = str(v).strip()
                break
    raw = raw.strip().strip('"').strip("'").strip()
    if not raw:
        return []
    out = []
    seen = set()
    for part in re.split(r"[\s,;]+", raw):
        tok = part.strip().lstrip("@")
        if not tok:
            continue
        try:
            uid = int(tok)
            if uid > 0 and uid not in seen:
                seen.add(uid)
                out.append(uid)
        except ValueError:
            logger.warning(f"Ignoring non-numeric entry '{part}' in {var_name}.")
    return out


def get_env_approved_users() -> list:
    """Optional permanent allowlist of numeric User IDs via APPROVED_USERS env var."""
    return parse_id_list_env("APPROVED_USERS")


def get_env_bot_admins() -> list:
    """Optional permanent list of Bot Admin User IDs via BOT_ADMINS env var."""
    return parse_id_list_env("BOT_ADMINS")


def get_env_blocked_users() -> list:
    """Optional permanent blocklist of numeric User IDs via BLOCKED_USERS env var."""
    return parse_id_list_env("BLOCKED_USERS")


def get_database_path() -> Path:
    """Resolves persistent SQLite database file path from BOT_DB_PATH or DATABASE_PATH."""
    raw = (
        os.getenv("BOT_DB_PATH")
        or os.getenv("DATABASE_PATH")
        or ""
    ).strip().strip('"').strip("'")
    if not raw:
        return (BASE_DIR / "bot_data.sqlite3").resolve()
    p = Path(raw)
    if not p.is_absolute():
        p = (BASE_DIR / p).resolve()
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


def redact_sensitive_text(text: str) -> str:
    """Scrubs tokens, Owner ID, and secret backup identifiers before logging/sending errors."""
    if not text:
        return ""
    out = str(text)
    if BOT_TOKEN and BOT_TOKEN in out:
        out = out.replace(BOT_TOKEN, mask_token(BOT_TOKEN))
    owner_id = get_owner_id()
    if owner_id is not None:
        owner_str = str(owner_id)
        if owner_str in out:
            out = out.replace(owner_str, "<OWNER_ID>")
    if BACKUP_CHAT_ID and BACKUP_CHAT_ID in out:
        out = out.replace(BACKUP_CHAT_ID, "<BACKUP_CHAT>")
    if BACKUP_INVITE_LINK and BACKUP_INVITE_LINK in out:
        out = out.replace(BACKUP_INVITE_LINK, "<BACKUP_LINK>")
    return out

# Supported languages mapping (Code -> Label + Flag)
SUPPORTED_LANGUAGES: Dict[str, str] = {
    "hi": "Hindi 🇮🇳",
    "en": "English 🇬🇧",
    "es": "Spanish 🇪🇸",
    "fr": "French 🇫🇷",
    "de": "German 🇩🇪",
    "ru": "Russian 🇷🇺",
    "ar": "Arabic 🇸🇦",
    "bn": "Bengali 🇧🇩",
    "mr": "Marathi 🇮🇳",
    "ta": "Tamil 🇮🇳",
    "te": "Telugu 🇮🇳",
    "gu": "Gujarati 🇮🇳",
    "pa": "Punjabi 🇮🇳",
    "ur": "Urdu 🇵🇰",
    "kn": "Kannada 🇮🇳",
    "ml": "Malayalam 🇮🇳",
    "ne": "Nepali 🇳🇵",
    "zh-CN": "Chinese 🇨🇳",
    "ja": "Japanese 🇯🇵",
    "ko": "Korean 🇰🇷",
    "pt": "Portuguese 🇵🇹",
    "it": "Italian 🇮🇹",
    "tr": "Turkish 🇹🇷",
    "id": "Indonesian 🇮🇩",
}


def resolve_language_input(raw: Optional[str]) -> Optional[str]:
    """Resolves user-typed language code or English language name to a SUPPORTED_LANGUAGES key."""
    if not raw or not isinstance(raw, str):
        return None
    cleaned = raw.strip()
    if not cleaned:
        return None
    norm = normalize_language_code(cleaned)
    if norm in SUPPORTED_LANGUAGES:
        return norm
    low = cleaned.lower()
    for code, label in SUPPORTED_LANGUAGES.items():
        base_name = label.split()[0].strip().lower()
        if low == code.lower() or low == base_name or low in label.lower():
            return code
    return None

# Supported document extensions (including PDF)
SUPPORTED_EXTENSIONS = {".txt", ".docx", ".epub", ".pdf"}

# Translation engine character block limits (Specification: max 3500 chars)
MAX_CHUNK_CHARS = 3500

# Telegram message length limit
TELEGRAM_MAX_MESSAGE_LENGTH = 4000


# ---------------------------------------------------------------------------
# Cloud Deployment (Render/Railway) Dummy Health Check Server
# ---------------------------------------------------------------------------
class HealthCheckHandler(http.server.SimpleHTTPRequestHandler):
    """Responds with 200 OK to satisfy Render/Railway Web Service health checks."""
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.end_headers()
        owner_state = "Configured" if get_owner_id() is not None else "NOT_SET"
        sync_state = "BackupGroup" if get_backup_chat_id() else ("OwnerCloudPin" if get_owner_id() is not None else "LocalOnly")
        body = f"Telegram Bot is healthy and polling. | Owner: {owner_state} | Sync: {sync_state}\n".encode("utf-8")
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
# In-Memory Session & State Management
# ---------------------------------------------------------------------------

@dataclass
class ActiveFile:
    path: str
    name: str
    ext: str
    created_at: float = field(default_factory=time.time)

    def is_expired(self, ttl_seconds: int = SESSION_TTL_SECONDS) -> bool:
        """Check if file session has exceeded expiration TTL."""
        return (time.time() - self.created_at) > ttl_seconds


@dataclass
class UserSession:
    target_language: str = DEFAULT_LANGUAGE
    active_file: Optional[ActiveFile] = None
    active_text: Optional[str] = None
    awaiting_split_count: bool = False
    split_mode: str = "count"
    awaiting_admin_action: Optional[str] = None
    last_interaction: float = field(default_factory=time.time)


# In-memory dictionary storing session states by Telegram user ID
USER_SESSIONS: Dict[int, UserSession] = {}


def get_user_session(user_id: int) -> UserSession:
    """Retrieve existing user session or initialize a fresh one."""
    if user_id not in USER_SESSIONS:
        USER_SESSIONS[user_id] = UserSession(target_language=DEFAULT_LANGUAGE)
    session = USER_SESSIONS[user_id]
    session.last_interaction = time.time()
    return session


def set_user_language(user_id: int, lang_code: str) -> None:
    """Update target translation language for a user session."""
    session = get_user_session(user_id)
    if lang_code in SUPPORTED_LANGUAGES:
        session.target_language = lang_code


def set_active_file(user_id: int, path: str, name: str, ext: str) -> None:
    """
    Store an active uploaded file buffer.
    Automatically deletes previous file if one was already buffered.
    """
    session = get_user_session(user_id)
    # Ephemeral hygiene: Clean up previous active file if it exists
    if session.active_file and session.active_file.path and session.active_file.path != path:
        try:
            if os.path.exists(session.active_file.path):
                os.remove(session.active_file.path)
        except OSError as e:
            logger.warning(f"Failed to remove previous active file: {e}")

    session.active_file = ActiveFile(path=path, name=name, ext=ext.lower())
    session.awaiting_split_count = False


def get_valid_active_file(user_id: int, ttl_seconds: int = SESSION_TTL_SECONDS) -> Optional[ActiveFile]:
    """
    Retrieve active file for user, verifying that it has not expired and still exists on disk.
    If expired or missing, cleans up resources and returns None.
    """
    session = get_user_session(user_id)
    if not session.active_file:
        return None

    if session.active_file.is_expired(ttl_seconds) or not os.path.exists(session.active_file.path):
        logger.info(f"Session or active file for user {user_id} expired/missing on disk. Pruning.")
        clear_active_file(user_id, remove_file=True)
        return None

    return session.active_file


def clear_active_file(user_id: int, remove_file: bool = True) -> None:
    """Clear active file and text from user session and optionally delete it from disk."""
    session = get_user_session(user_id)
    if session.active_file:
        if remove_file and session.active_file.path:
            try:
                if os.path.exists(session.active_file.path):
                    os.remove(session.active_file.path)
            except OSError as e:
                logger.warning(f"Failed to remove active file during clear: {e}")
        session.active_file = None
    session.active_text = None
    session.awaiting_split_count = False


def set_awaiting_split(user_id: int, awaiting: bool) -> None:
    """Update awaiting_split_count state flag."""
    session = get_user_session(user_id)
    session.awaiting_split_count = awaiting


def set_awaiting_admin_action(user_id: int, action: Optional[str]) -> None:
    """Set or clear pending interactive Owner/Admin prompt action."""
    session = get_user_session(user_id)
    session.awaiting_admin_action = action


def set_split_mode(user_id: int, mode: str) -> None:
    """Update split_mode state ('count' or 'size')."""
    session = get_user_session(user_id)
    session.split_mode = mode


def format_file_size(size_bytes: int) -> str:
    """Formats raw bytes into a human-readable size string."""
    if size_bytes < 1024:
        return f"{size_bytes} B"
    elif size_bytes < 1024 * 1024:
        return f"{size_bytes / 1024:.1f} KB"
    else:
        return f"{size_bytes / (1024 * 1024):.2f} MB"


def cleanup_expired_temp_files(max_age_seconds: int = SESSION_TTL_SECONDS) -> int:
    """
    Scans TEMP_DIR and removes any temp_*, split_*, translated_* files older than max_age_seconds.
    Prevents storage leaks from abandoned sessions. Returns number of purged files.
    """
    cleaned_count = 0
    now = time.time()
    try:
        for file_path in TEMP_DIR.iterdir():
            if not file_path.is_file():
                continue
            name = file_path.name
            if name.startswith(("temp_", "split_", "translated_")):
                try:
                    mtime = file_path.stat().st_mtime
                    if now - mtime > max_age_seconds:
                        file_path.unlink(missing_ok=True)
                        cleaned_count += 1
                except OSError as err:
                    logger.warning(f"Failed to purge stale file {file_path}: {err}")
    except Exception as exc:
        logger.error(f"Error during temp file cleanup: {exc}")
    return cleaned_count


def sanitize_filename(filename: str) -> str:
    """Clean filename of potentially dangerous path traversal characters."""
    filename = os.path.basename(filename)
    filename = re.sub(r'[\\/*?:"<>|]', "", filename)
    filename = filename.replace(" ", "_")
    return filename or "document"


# ---------------------------------------------------------------------------
# Secret Backup Group Configuration
# ---------------------------------------------------------------------------
BACKUP_INVITE_LINK = os.getenv("BACKUP_INVITE_LINK", "").strip().strip('"').strip("'")
BACKUP_CHAT_ID = os.getenv("BACKUP_CHAT_ID", "").strip().strip('"').strip("'")


def set_backup_chat_id(chat_id: str) -> None:
    """Updates in-memory BACKUP_CHAT_ID."""
    global BACKUP_CHAT_ID
    BACKUP_CHAT_ID = str(chat_id).strip()


def get_backup_chat_id() -> str:
    """Returns current BACKUP_CHAT_ID."""
    return BACKUP_CHAT_ID


def save_backup_chat_id_to_env(chat_id: str, env_path: Path = ENV_FILE) -> None:
    """Safely updates or inserts BACKUP_CHAT_ID into the .env file."""
    set_backup_chat_id(str(chat_id))
    lines = []
    found = False
    if env_path.exists():
        with open(env_path, "r", encoding="utf-8") as f:
            for line in f:
                stripped = line.strip()
                if stripped.startswith("BACKUP_CHAT_ID="):
                    lines.append(f"BACKUP_CHAT_ID={chat_id}\n")
                    found = True
                else:
                    lines.append(line)
    if not found:
        lines.append(f"\nBACKUP_CHAT_ID={chat_id}\n")

    with open(env_path, "w", encoding="utf-8") as f:
        f.writelines(lines)


