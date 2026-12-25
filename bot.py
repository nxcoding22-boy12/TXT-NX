import os
import re
import io
import hashlib
from datetime import datetime, timezone
import asyncpg
import qrcode
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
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

# Payment / Price config (env se update kar sakte ho)
UPI_ID = os.environ.get("UPI_ID", "merchant@upi")
PAYEE_NAME = os.environ.get("PAYEE_NAME", "VIP Access")
QR_IMAGE_PATH = os.environ.get("QR_IMAGE_PATH", "")  # optional custom QR image

PLANS = {
    "monthly": {"label": "Monthly VIP", "price": int(os.environ.get("PRICE_MONTHLY", "33")), "days": 30},
    "yearly": {"label": "Yearly VIP", "price": int(os.environ.get("PRICE_YEARLY", "299")), "days": 365},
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
    rows = []
    for key, plan in PLANS.items():
        rows.append([
            InlineKeyboardButton(
                f"{plan['label']} — ₹{plan['price']}",
                callback_data=f"plan:{key}",
            )
        ])
    return InlineKeyboardMarkup(rows)


async def init_db():
    global POOL
    POOL = await asyncpg.create_pool(DATABASE_URL)
    async with POOL.acquire() as conn:
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id BIGINT PRIMARY KEY,
                status TEXT NOT NULL DEFAULT 'none',
                plan_key TEXT,
                in_channel BOOLEAN NOT NULL DEFAULT FALSE,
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


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    live_count = await get_live_members(context)
    count_line = f"👥 Live VIP Members: *{live_count}*\n" if live_count is not None else ""
    text = (
        "👋 *Welcome to VIP Membership Bot!*\n"
        f"{count_line}"
        "Discount chal raha hai — neeche se option chunein:"
    )
    await update.message.reply_text(text, parse_mode="Markdown", reply_markup=main_menu())


async def set_price_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    # Usage: /setprice monthly 49  ya  /setprice yearly 399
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
            f"💎 *{plan['label']} — ₹{plan['price']}*\n"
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
            row = await conn.fetchrow("SELECT status, plan_key, in_channel FROM users WHERE user_id=$1", user.id)
        live_count = await get_live_members(context)
        status = row["status"] if row else "none"
        labels = {
            "none": "❌ Koi active membership nahi mili.",
            "pending": "⏳ Aapka payment admin verify kar raha hai.",
            "approved": "✅ Active VIP Member.",
            "rejected": "🚫 Pichla payment reject hua. Clear UTR screenshot ke saath dobara bhejein.",
        }
        extra = f"\n👥 Live Channel Members: *{live_count}*" if live_count is not None else ""
        await query.message.reply_text(labels[status] + extra, parse_mode="Markdown", reply_markup=main_menu())

    elif data.startswith(("approve:", "reject:")):
        if user.id != ADMIN_ID:
            await query.message.reply_text("Unauthorized.")
            return

        action, target_str, plan_key = data.split(":", 2)
        target_id = int(target_str)
        plan = PLANS.get(plan_key, PLANS["monthly"])
        caption_text = query.message.caption or ""
        utr_match = re.search(r"UTR:\s*([A-Za-z0-9_-]+)", caption_text)
        utr_val = utr_match.group(1) if utr_match else None

        if action == "approve":
            if utr_val:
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

            invite = await context.bot.create_chat_invite_link(
                chat_id=CHANNEL_ID,
                member_limit=1,
                name=f"vip_{target_id}_{int(datetime.now(timezone.utc).timestamp())}",
            )
            async with POOL.acquire() as conn:
                await conn.execute(
                    """
                    INSERT INTO users (user_id, status, plan_key, updated_at)
                    VALUES ($1, 'approved', $2, NOW())
                    ON CONFLICT (user_id) DO UPDATE
                    SET status='approved', plan_key=$2, updated_at=NOW()
                    """,
                    target_id,
                    plan_key,
                )
            await context.bot.send_message(
                chat_id=target_id,
                text=f"🎉 Payment approve ho gaya ({plan['label']})!\nOne-time VIP link:\n{invite.invite_link}",
            )
            await query.edit_message_caption(caption=caption_text + f"\n\n✅ Approved by {user.id}")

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
    utr_match = re.search(r"\b[0-9]{12}\b|[A-Za-z0-9]{10,22}", caption_input)
    utr_val = utr_match.group(0) if utr_match else "MISSING"

    async with POOL.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO users (user_id, status, plan_key, updated_at)
            VALUES ($1, 'pending', $2, NOW())
            ON CONFLICT (user_id) DO UPDATE
            SET status='pending', plan_key=$2, updated_at=NOW()
            """,
            user.id,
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
    uid = cm.new_chat_member.user.id
    in_ch = cm.new_chat_member.status in ("member", "administrator", "creator")
    async with POOL.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO users (user_id, in_channel, updated_at)
            VALUES ($1, $2, NOW())
            ON CONFLICT (user_id) DO UPDATE SET in_channel=$2, updated_at=NOW()
            """,
            uid,
            in_ch,
        )


async def reject_non_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("⚠️ Sirf payment screenshot (image) bhejein.")


async def post_init(app):
    await init_db()


def main():
    app = (
        ApplicationBuilder()
        .token(BOT_TOKEN)
        .post_init(post_init)
        .build()
    )
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("setprice", set_price_cmd))
    app.add_handler(CallbackQueryHandler(button_handler))
    app.add_handler(MessageHandler(filters.PHOTO, handle_photo))
    app.add_handler(MessageHandler(~filters.COMMAND & ~filters.PHOTO, reject_non_photo))
    app.add_handler(ChatMemberHandler(track_channel_members, ChatMemberHandler.CHAT_MEMBER))
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
