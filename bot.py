import os
import re
import io
import hashlib
from datetime import datetime, timedelta, timezone
import asyncpg
import qrcode
from telegram import (
    Update,
    BotCommand,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
)
from telegram.ext import (
    ApplicationBuilder,
    CommandHandler,
    CallbackQueryHandler,
    MessageHandler,
    ChatMemberHandler,
    ContextTypes,
    filters,
)

BOT_TOKEN = os.environ["BOT_TOKEN"]
ADMIN_ID = int(os.environ["ADMIN_ID"])
CHANNEL_ID = int(os.environ["CHANNEL_ID"])
DATABASE_URL = os.environ["DATABASE_URL"]

UPI_ID = os.environ.get("UPI_ID", "merchant@upi")
PAYEE_NAME = os.environ.get("PAYEE_NAME", "VIP Access")
QR_IMAGE_PATH = os.environ.get("QR_IMAGE_PATH", "")

PLANS = {
    "monthly": {
        "label": "Monthly VIP",
        "price": int(os.environ.get("PRICE_MONTHLY", "33")),
        "days": 30,
    },
    "yearly": {
        "label": "Yearly VIP",
        "price": int(os.environ.get("PRICE_YEARLY", "299")),
        "days": 365,
    },
}

POOL: asyncpg.Pool | None = None


def build_upi_qr(amount: int, note: str) -> io.BytesIO:
    upi_uri = f"upi://pay?pa={UPI_ID}&pn={PAYEE_NAME}&am={amount}&cu=INR&tn={note}"
    qr = qrcode.make(upi_uri)
    buf = io.BytesIO()
    qr.save(buf, format="PNG")
    buf.seek(0)
    return buf


def main_menu() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("💎 Buy VIP", callback_data="buy_vip")],
        [InlineKeyboardButton("📊 My Status", callback_data="my_status")],
    ])


def plans_menu() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton(
                f"{plan['label']} — ₹{plan['price']}",
                callback_data=f"plan:{key}",
            )
        ]
        for key, plan in PLANS.items()
    ])


def admin_member_actions(user_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🔓 Unban & Re-Invite", callback_data=f"reinvite:{user_id}")],
        [
            InlineKeyboardButton("👤 Member Card", callback_data=f"card:{user_id}"),
            InlineKeyboardButton("📊 Dashboard", callback_data="dashboard"),
        ],
    ])


async def init_db():
    global POOL
    POOL = await asyncpg.create_pool(DATABASE_URL, min_size=1, max_size=10)
    async with POOL.acquire() as conn:
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id BIGINT PRIMARY KEY,
                full_name TEXT,
                username TEXT,
                status TEXT NOT NULL DEFAULT 'none',
                plan_key TEXT,
                source_tag TEXT,
                in_channel BOOLEAN NOT NULL DEFAULT FALSE,
                joined_at TIMESTAMPTZ,
                expires_at TIMESTAMPTZ,
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );
            CREATE TABLE IF NOT EXISTS used_utrs (
                utr_hash TEXT PRIMARY KEY,
                user_id BIGINT NOT NULL,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );
        """)


async def get_live_members(context: ContextTypes.DEFAULT_TYPE) -> int | None:
    try:
        return await context.bot.get_chat_member_count(CHANNEL_ID)
    except Exception:
        return None


def fmt_dt(dt: datetime | None) -> str:
    if not dt:
        return "N/A"
    return dt.astimezone(timezone.utc).strftime("%b %d, %Y %H:%M UTC")


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    async with POOL.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO users (user_id, full_name, username, updated_at)
            VALUES ($1, $2, $3, NOW())
            ON CONFLICT (user_id) DO UPDATE
            SET full_name=COALESCE($2, users.full_name),
                username=COALESCE($3, users.username),
                updated_at=NOW()
            """,
            user.id,
            user.full_name,
            user.username,
        )
    live_count = await get_live_members(context)
    count_line = f"👥 Live VIP Members: *{live_count}*\n" if live_count is not None else ""
    text = (
        "👋 *Welcome to VIP Membership Bot!*\n"
        f"{count_line}"
        "Discount chal raha hai — neeche se option chunein:"
    )
    await update.message.reply_text(text, parse_mode="Markdown", reply_markup=main_menu())


async def chats_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return
    live_count = await get_live_members(context)
    chat = await context.bot.get_chat(CHANNEL_ID)
    await update.message.reply_text(
        f"📌 *Managed Chats*\n• {chat.title} (`{CHANNEL_ID}`) — *{live_count}* members",
        parse_mode="Markdown",
    )


async def pending_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return
    async with POOL.acquire() as conn:
        rows = await conn.fetch(
            "SELECT user_id, full_name, plan_key FROM users WHERE status='pending' ORDER BY updated_at DESC LIMIT 20"
        )
    if not rows:
        await update.message.reply_text("✅ Koi pending payment request nahi hai.")
        return
    lines = ["⏳ *Pending Requests*"]
    for r in rows:
        lines.append(f"• `{r['user_id']}` — {r['full_name'] or 'User'} ({r['plan_key'] or 'monthly'})")
    await update.message.reply_text("\n".join(lines), parse_mode="Markdown")


async def expiring_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return
    cutoff = datetime.now(timezone.utc) + timedelta(days=3)
    async with POOL.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT user_id, full_name, expires_at
            FROM users
            WHERE status='approved' AND expires_at IS NOT NULL AND expires_at <= $1
            ORDER BY expires_at ASC LIMIT 20
            """,
            cutoff,
        )
    if not rows:
        await update.message.reply_text("ℹ️ Agle 3 din mein koi membership expire nahi ho rahi.")
        return
    lines = ["⌛ *Expiring Soon (≤ 3 days)*"]
    for r in rows:
        lines.append(f"• `{r['user_id']}` — {r['full_name'] or 'User'} ({fmt_dt(r['expires_at'])})")
    await update.message.reply_text("\n".join(lines), parse_mode="Markdown")


async def set_price_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return
    if len(context.args) != 2 or context.args[0] not in PLANS:
        await update.message.reply_text("Usage: `/setprice monthly 49`", parse_mode="Markdown")
        return
    key, amount_str = context.args
    if not amount_str.isdigit() or int(amount_str) <= 0:
        await update.message.reply_text("Price positive number hona chahiye.")
        return
    PLANS[key]["price"] = int(amount_str)
    await update.message.reply_text(f"✅ {PLANS[key]['label']} price updated to ₹{PLANS[key]['price']}")


async def send_member_card(chat_id: int, target_id: int, context: ContextTypes.DEFAULT_TYPE):
    async with POOL.acquire() as conn:
        row = await conn.fetchrow("SELECT * FROM users WHERE user_id=$1", target_id)
    if not row:
        await context.bot.send_message(chat_id, f"User `{target_id}` not found.", parse_mode="Markdown")
        return
    text = (
        "🪪 *Member Card*\n"
        f"ID: `{row['user_id']}` · {row['full_name'] or 'User'}\n"
        f"Status: *{row['status']}* | In Channel: *{row['in_channel']}*\n"
        f"Joined: {fmt_dt(row['joined_at'])}\n"
        f"Expires: {fmt_dt(row['expires_at'])}\n"
        f"Source: `{row['source_tag'] or 'N/A'}`"
    )
    await context.bot.send_message(
        chat_id, text, parse_mode="Markdown", reply_markup=admin_member_actions(target_id)
    )


async def button_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    user = query.from_user
    data = query.data

    if data == "buy_vip":
        await query.message.reply_text(
            "💎 *Apna VIP Plan Select Karein:*",
            parse_mode="Markdown",
            reply_markup=plans_menu(),
        )

    elif data.startswith("plan:"):
        plan_key = data.split(":", 1)[1]
        plan = PLANS.get(plan_key)
        if not plan:
            return
        context.user_data["selected_plan"] = plan_key

        caption = (
            f"💎 *{plan['label']} — ₹{plan['price']}* ({plan['days']} days)\n"
            f"UPI ID: `{UPI_ID}`\n\n"
            "1. QR code gallery mein save karein ya UPI app se scan karke *exact ₹"
            f"{plan['price']}* pay karein.\n"
            "2. Payment ke baad *UTR / Transaction ID* clearly dikhta hua screenshot yahan bhejein."
        )
        if QR_IMAGE_PATH and os.path.exists(QR_IMAGE_PATH):
            with open(QR_IMAGE_PATH, "rb") as f:
                await query.message.reply_photo(photo=f, caption=caption, parse_mode="Markdown")
        else:
            qr_buf = build_upi_qr(plan["price"], f"VIP-{user.id}")
            await query.message.reply_photo(photo=qr_buf, caption=caption, parse_mode="Markdown")

    elif data == "my_status":
        async with POOL.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT status, plan_key, expires_at, in_channel FROM users WHERE user_id=$1",
                user.id,
            )
        live_count = await get_live_members(context)
        status = row["status"] if row else "none"
        labels = {
            "none": "❌ Koi active membership nahi mili.",
            "pending": "⏳ Aapka payment admin verify kar raha hai.",
            "approved": "✅ Active VIP Member.",
            "rejected": "🚫 Pichla payment reject hua. Clear UTR screenshot ke saath dobara bhejein.",
            "expired": "⌛ Membership expire ho gayi. Renew karne ke liye Buy VIP dabayein.",
        }
        exp_line = f"\n⏳ Expires: *{fmt_dt(row['expires_at'])}*" if row and row["expires_at"] else ""
        ch_line = f"\n👥 Live Channel Members: *{live_count}*" if live_count is not None else ""
        await query.message.reply_text(
            labels.get(status, "❌ Unknown status") + exp_line + ch_line,
            parse_mode="Markdown",
            reply_markup=main_menu(),
        )

    elif data == "dashboard":
        if user.id != ADMIN_ID:
            return
        live_count = await get_live_members(context)
        async with POOL.acquire() as conn:
            active = await conn.fetchval("SELECT COUNT(*) FROM users WHERE status='approved'")
            pending = await conn.fetchval("SELECT COUNT(*) FROM users WHERE status='pending'")
            expired = await conn.fetchval("SELECT COUNT(*) FROM users WHERE status='expired'")
        await query.message.reply_text(
            "📊 *Dashboard*\n"
            f"• Live Channel Members: *{live_count}*\n"
            f"• Active VIPs: *{active}*\n"
            f"• Pending: *{pending}*\n"
            f"• Expired: *{expired}*",
            parse_mode="Markdown",
        )

    elif data.startswith("card:"):
        if user.id != ADMIN_ID:
            return
        await send_member_card(query.message.chat_id, int(data.split(":", 1)[1]), context)

    elif data.startswith("reinvite:"):
        if user.id != ADMIN_ID:
            return
        target_id = int(data.split(":", 1)[1])
        try:
            await context.bot.unban_chat_member(CHANNEL_ID, target_id, only_if_banned=True)
        except Exception:
            pass
        invite = await context.bot.create_chat_invite_link(
            chat_id=CHANNEL_ID,
            member_limit=1,
            name=f"reinvite_{target_id}_{int(datetime.now(timezone.utc).timestamp())}",
        )
        expires_at = datetime.now(timezone.utc) + timedelta(days=30)
        async with POOL.acquire() as conn:
            await conn.execute(
                """
                UPDATE users
                SET status='approved', source_tag='reinvite:30d', expires_at=$2, updated_at=NOW()
                WHERE user_id=$1
                """,
                target_id,
                expires_at,
            )
        await context.bot.send_message(
            target_id,
            f"🔓 Aapko re-invite kiya gaya hai (30 days):\n{invite.invite_link}",
        )
        await query.message.reply_text(f"✅ Re-invite sent to `{target_id}`.", parse_mode="Markdown")

    elif data.startswith(("approve:", "reject:")):
        if user.id != ADMIN_ID:
            await query.message.reply_text("Unauthorized.")
            return

        action, target_str, plan_key = data.split(":", 2)
        target_id = int(target_str)
        plan = PLANS.get(plan_key, PLANS["monthly"])
        caption_text = query.message.caption or ""
        utr_match = re.search(r"UTR:\s*`?([A-Za-z0-9_-]+)`?", caption_text)
        utr_val = utr_match.group(1) if utr_match else None

        if action == "approve":
            if utr_val and utr_val != "MISSING":
                utr_hash = hashlib.sha256(utr_val.lower().encode()).hexdigest()
                async with POOL.acquire() as conn:
                    exists = await conn.fetchval("SELECT 1 FROM used_utrs WHERE utr_hash=$1", utr_hash)
                    if exists:
                        await query.message.reply_text("⚠️ Yeh UTR pehle hi use ho chuka hai!")
                        return
                    await conn.execute(
                        "INSERT INTO used_utrs (utr_hash, user_id) VALUES ($1, $2)",
                        utr_hash,
                        target_id,
                    )

            try:
                await context.bot.unban_chat_member(CHANNEL_ID, target_id, only_if_banned=True)
            except Exception:
                pass

            source_tag = f"invite:{plan['days']}d"
            invite = await context.bot.create_chat_invite_link(
                chat_id=CHANNEL_ID,
                member_limit=1,
                name=f"vip_{target_id}_{int(datetime.now(timezone.utc).timestamp())}",
            )
            now = datetime.now(timezone.utc)
            expires_at = now + timedelta(days=plan["days"])

            async with POOL.acquire() as conn:
                await conn.execute(
                    """
                    INSERT INTO users (user_id, status, plan_key, source_tag, expires_at, updated_at)
                    VALUES ($1, 'approved', $2, $3, $4, NOW())
                    ON CONFLICT (user_id) DO UPDATE
                    SET status='approved', plan_key=$2, source_tag=$3, expires_at=$4, updated_at=NOW()
                    """,
                    target_id,
                    plan_key,
                    source_tag,
                    expires_at,
                )

            await context.bot.send_message(
                chat_id=target_id,
                text=(
                    f"🎉 Payment approve ho gaya ({plan['label']} — {plan['days']} days)!\n"
                    f"Valid till: {fmt_dt(expires_at)}\n"
                    f"One-time VIP link:\n{invite.invite_link}"
                ),
            )
            await query.edit_message_caption(caption=caption_text + f"\n\n✅ Approved by {user.id}")
            await send_member_card(ADMIN_ID, target_id, context)

        else:
            async with POOL.acquire() as conn:
                await conn.execute(
                    """
                    INSERT INTO users (user_id, status, plan_key, updated_at)
                    VALUES ($1, 'rejected', $2, NOW())
                    ON CONFLICT (user_id) DO UPDATE
                    SET status='rejected', plan_key=$2, updated_at=NOW()
                    """,
                    target_id,
                    plan_key,
                )
            await context.bot.send_message(
                chat_id=target_id,
                text="❌ Payment reject ho gaya. Kripya clear UTR/Transaction ID ke saath dobara screenshot bhejein.",
            )
            await query.edit_message_caption(caption=caption_text + f"\n\n🚫 Rejected by {user.id}")


async def handle_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    plan_key = context.user_data.get("selected_plan", "monthly")
    plan = PLANS[plan_key]
    caption_input = (update.message.caption or "").strip()
    utr_match = re.search(r"\b[0-9]{12}\b|\b[A-Za-z0-9]{10,22}\b", caption_input)
    utr_val = utr_match.group(0) if utr_match else "MISSING"

    async with POOL.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO users (user_id, full_name, username, status, plan_key, updated_at)
            VALUES ($1, $2, $3, 'pending', $4, NOW())
            ON CONFLICT (user_id) DO UPDATE
            SET full_name=COALESCE($2, users.full_name),
                username=COALESCE($3, users.username),
                status='pending', plan_key=$4, updated_at=NOW()
            """,
            user.id,
            user.full_name,
            user.username,
            plan_key,
        )

    await update.message.reply_text("⏳ Verifying and sending to Admin...")

    kb = InlineKeyboardMarkup([[
        InlineKeyboardButton("✅ Approve", callback_data=f"approve:{user.id}:{plan_key}"),
        InlineKeyboardButton("❌ Reject", callback_data=f"reject:{user.id}:{plan_key}"),
    ]])

    photo = update.message.photo[-1]
    admin_caption = (
        "🆕 *New VIP Payment Proof*\n"
        f"Plan: {plan['label']} (₹{plan['price']})\n"
        f"Name: {user.full_name}\n"
        f"User ID: `{user.id}`\n"
        f"UTR: `{utr_val}`"
    )
    await context.bot.send_photo(
        chat_id=ADMIN_ID,
        photo=photo.file_id,
        caption=admin_caption,
        parse_mode="Markdown",
        reply_markup=kb,
    )


async def track_channel_members(update: Update, context: ContextTypes.DEFAULT_TYPE):
    cm = update.chat_member
    if not cm or cm.chat.id != CHANNEL_ID:
        return
    u = cm.new_chat_member.user
    in_ch = cm.new_chat_member.status in ("member", "administrator", "creator")

    async with POOL.acquire() as conn:
        existing = await conn.fetchrow(
            "SELECT status, expires_at FROM users WHERE user_id=$1", u.id
        )
        if in_ch and existing and existing["status"] == "expired":
            await context.bot.send_message(
                ADMIN_ID,
                f"⚠️ *Expired member rejoined*\n• {u.full_name} (`{u.id}`)",
                parse_mode="Markdown",
                reply_markup=admin_member_actions(u.id),
            )

        await conn.execute(
            """
            INSERT INTO users (user_id, full_name, username, in_channel, joined_at, updated_at)
            VALUES ($1, $2, $3, $4, CASE WHEN $4 THEN NOW() END, NOW())
            ON CONFLICT (user_id) DO UPDATE
            SET full_name=COALESCE($2, users.full_name),
                username=COALESCE($3, users.username),
                in_channel=$4,
                joined_at=CASE WHEN $4 AND users.joined_at IS NULL THEN NOW() ELSE users.joined_at END,
                updated_at=NOW()
            """,
            u.id,
            u.full_name,
            u.username,
            in_ch,
        )


async def check_expired_members(context: ContextTypes.DEFAULT_TYPE):
    now = datetime.now(timezone.utc)
    async with POOL.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT user_id, full_name, joined_at, expires_at, source_tag
            FROM users
            WHERE status='approved' AND expires_at IS NOT NULL AND expires_at <= $1
            """,
            now,
        )
    for r in rows:
        uid = r["user_id"]
        try:
            # Soft-kick: ban then unban so user isn't permanently blocked
            await context.bot.ban_chat_member(CHANNEL_ID, uid)
            await context.bot.unban_chat_member(CHANNEL_ID, uid)
        except Exception:
    
