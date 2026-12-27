import os
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    ApplicationBuilder,
    CommandHandler,
    CallbackQueryHandler,
    MessageHandler,
    ContextTypes,
    filters,
)

BOT_TOKEN = os.environ["BOT_TOKEN"]
ADMIN_ID = int(os.environ["ADMIN_ID"])
QR_IMAGE_PATH = os.environ.get("QR_IMAGE_PATH", "qr.png")
PRICE_TEXT = os.environ.get("PRICE_TEXT", "₹33")
VIP_INVITE_LINK = os.environ["VIP_INVITE_LINK"]

# Simple in-memory store (replace with Postgres/Firestore for restarts)
USER_STATUS = {}  # user_id -> "pending" | "approved" | "rejected"


def main_menu_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("💎 Buy VIP", callback_data="buy_vip")],
        [InlineKeyboardButton("📊 My Status", callback_data="my_status")],
    ])


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = "👋 Welcome to our VIP Bot! Neeche diye gaye menu se option select karein:"
    await update.message.reply_text(text, reply_markup=main_menu_keyboard())


async def button_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    user = query.from_user

    if query.data == "buy_vip":
        caption = (
            f"💎 VIP Access ({PRICE_TEXT})\n\n"
            "Kripya upar diye gaye QR par payment karein.\n"
            "📸 Payment ke baad yahan payment ka CLEAR screenshot bhejein "
            "(Sirf image allowed hai, transaction ID / UTR clear dikhna chahiye)."
        )
        if os.path.exists(QR_IMAGE_PATH):
            with open(QR_IMAGE_PATH, "rb") as qr:
                await query.message.reply_photo(photo=qr, caption=caption)
        else:
            await query.message.reply_text(
                f"⚠️ QR image (`{QR_IMAGE_PATH}`) nahi mili.\n\n{caption}",
                parse_mode="Markdown",
            )

    elif query.data == "my_status":
        status = USER_STATUS.get(user.id, "none")
        labels = {
            "none": "❌ No active membership found.",
            "pending": "⏳ Payment under verification.",
            "approved": "✅ Active VIP member.",
            "rejected": "🚫 Last payment was rejected. Please retry with a clear UTR screenshot.",
        }
        await query.message.reply_text(labels[status], reply_markup=main_menu_keyboard())

    elif query.data.startswith(("approve:", "reject:")):
        if user.id != ADMIN_ID:
            await query.message.reply_text("Unauthorized.")
            return

        action, target_id_str = query.data.split(":", 1)
        target_id = int(target_id_str)

        if USER_STATUS.get(target_id) == "approved" and action == "approve":
            await query.edit_message_reply_markup(reply_markup=None)
            return

        if action == "approve":
            USER_STATUS[target_id] = "approved"
            await context.bot.send_message(
                chat_id=target_id,
                text=f"🎉 Aapka payment approve ho gaya!\nYeh raha aapka VIP link:\n{VIP_INVITE_LINK}",
            )
            await query.edit_message_caption(
                caption=(query.message.caption or "") + f"\n\n✅ Approved by {user.id}",
                reply_markup=None,
            )
        else:
            USER_STATUS[target_id] = "rejected"
            await context.bot.send_message(
                chat_id=target_id,
                text="❌ Payment reject ho gaya. Kripya clear UTR/Transaction ID ke saath dobara screenshot bhejein.",
            )
            await query.edit_message_caption(
                caption=(query.message.caption or "") + f"\n\n🚫 Rejected by {user.id}",
                reply_markup=None,
            )


async def handle_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    photo = update.message.photo[-1]

    USER_STATUS[user.id] = "pending"
    await update.message.reply_text("⏳ Verifying and sending to Admin...")

    admin_kb = InlineKeyboardMarkup([
        [
            InlineKeyboardButton("✅ Approve", callback_data=f"approve:{user.id}"),
            InlineKeyboardButton("❌ Reject", callback_data=f"reject:{user.id}"),
        ]
    ])

    caption = (
        "🆕 New VIP Payment Proof\n"
        f"Name: {user.full_name}\n"
        f"Username: @{user.username or 'N/A'}\n"
        f"User ID: `{user.id}`"
    )
    await context.bot.send_photo(
        chat_id=ADMIN_ID,
        photo=photo.file_id,
        caption=caption,
        parse_mode="Markdown",
        reply_markup=admin_kb,
    )


async def reject_non_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "⚠️ Sirf payment screenshot (image) allowed hai. Text/file bhejne ke bajay photo upload karein."
    )


def main():
    app = ApplicationBuilder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CallbackQueryHandler(button_handler))
    app.add_handler(MessageHandler(filters.PHOTO, handle_photo))
    app.add_handler(MessageHandler(~filters.COMMAND & ~filters.PHOTO, reject_non_photo))
    app.run_polling()


if __name__ == "__main__":
    main()
