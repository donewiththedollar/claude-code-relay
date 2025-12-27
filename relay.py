#!/usr/bin/env python3
"""
Telegram <-> TMux Terminal Bridge
Persistent relay that streams terminal output to Telegram in real-time.

Control any tmux session from your phone!
"""

import os
import asyncio
import subprocess
import logging
import time
from telegram import Update, Bot
from telegram.ext import Application, CommandHandler, MessageHandler, filters, ContextTypes

# Config from environment variables
BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN")
ALLOWED_USERS = [int(uid) for uid in os.environ.get("ALLOWED_USER_IDS", "").split(",") if uid.strip()]
DEFAULT_SESSION = os.environ.get("DEFAULT_TMUX_SESSION", "main")

CURRENT_SESSION = DEFAULT_SESSION
ACTIVE_CHAT_ID = None

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)


def run_cmd(cmd: str) -> str:
    """Run a shell command and return output."""
    result = subprocess.run(cmd, shell=True, capture_output=True, text=True)
    return result.stdout + result.stderr


def get_pane_content() -> str:
    """Capture current tmux pane content."""
    return run_cmd(f"tmux capture-pane -t {CURRENT_SESSION} -p -S -200")


def send_to_tmux(text: str):
    """Send keystrokes to tmux session."""
    escaped = text.replace("\\", "\\\\").replace('"', '\\"').replace("$", "\\$").replace("`", "\\`")
    run_cmd(f'tmux send-keys -t {CURRENT_SESSION} -l "{escaped}"')
    time.sleep(0.1)
    run_cmd(f'tmux send-keys -t {CURRENT_SESSION} Enter')


def session_exists(session_name: str = None) -> bool:
    """Check if tmux session exists."""
    target = session_name or CURRENT_SESSION
    result = run_cmd(f"tmux has-session -t {target} 2>&1")
    return "no session" not in result.lower() and "error" not in result.lower()


def list_sessions() -> list:
    """List all tmux sessions."""
    result = run_cmd("tmux list-sessions -F '#{session_name}'")
    return [s.strip() for s in result.strip().split('\n') if s.strip()]


async def send_to_telegram(bot: Bot, text: str):
    """Send a message to the active chat, splitting if needed."""
    global ACTIVE_CHAT_ID
    if not ACTIVE_CHAT_ID:
        return

    max_len = 4000
    if len(text) <= max_len:
        try:
            await bot.send_message(chat_id=ACTIVE_CHAT_ID, text=text)
        except Exception as e:
            logger.error(f"Failed to send: {e}")
    else:
        chunks = []
        remaining = text
        while remaining:
            if len(remaining) <= max_len:
                chunks.append(remaining)
                break
            split_point = remaining.rfind('\n', 0, max_len)
            if split_point == -1:
                split_point = max_len
            chunks.append(remaining[:split_point])
            remaining = remaining[split_point:].strip()

        for i, chunk in enumerate(chunks):
            try:
                await bot.send_message(chat_id=ACTIVE_CHAT_ID, text=f"[{i+1}/{len(chunks)}]\n{chunk}")
                await asyncio.sleep(0.3)
            except Exception as e:
                logger.error(f"Failed to send chunk: {e}")


async def terminal_watcher(bot: Bot):
    """Background task that watches terminal and sends new output to Telegram."""
    global ACTIVE_CHAT_ID, CURRENT_SESSION

    last_content = ""
    last_sent_time = 0
    pending_text = ""
    MIN_SEND_INTERVAL = 3

    logger.info("Terminal watcher started")

    while True:
        try:
            await asyncio.sleep(2)

            if not ACTIVE_CHAT_ID:
                continue

            if not session_exists():
                continue

            current = get_pane_content()
            current_lines = current.strip().split('\n')
            current_time = asyncio.get_event_loop().time()

            if current != last_content:
                if last_content:
                    last_lines = last_content.strip().split('\n')
                    new_lines = []

                    min_len = min(len(last_lines), len(current_lines))
                    diverge_point = 0
                    for i in range(min_len):
                        if last_lines[i] != current_lines[i]:
                            diverge_point = i
                            break
                        diverge_point = i + 1

                    if len(current_lines) > diverge_point:
                        new_lines = current_lines[diverge_point:]

                    if new_lines:
                        filtered_lines = []
                        for line in new_lines:
                            if line.strip().startswith('─') or line.strip().startswith('-' * 10):
                                continue
                            if line.strip().startswith('●') or line.strip().startswith('⎿'):
                                continue
                            if line.strip() in ['>', '❯', '$', '#', '> ']:
                                continue
                            if 'system-reminder' in line.lower():
                                continue
                            filtered_lines.append(line)

                        new_text = '\n'.join(filtered_lines).strip()
                        if new_text and len(new_text) > 5:
                            pending_text += ("\n" if pending_text else "") + new_text

                last_content = current

            if pending_text and (current_time - last_sent_time) >= MIN_SEND_INTERVAL:
                await asyncio.sleep(2)
                new_check = get_pane_content()
                if new_check == current:
                    to_send = pending_text
                    if len(to_send) > 2000:
                        to_send = to_send[-2000:]
                        newline_pos = to_send.find('\n')
                        if newline_pos > 0:
                            to_send = to_send[newline_pos+1:]
                        to_send = "...\n" + to_send
                    await send_to_telegram(bot, to_send)
                    pending_text = ""
                    last_sent_time = current_time

        except Exception as e:
            logger.error(f"Watcher error: {e}")
            await asyncio.sleep(5)


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle /start command."""
    global ACTIVE_CHAT_ID, CURRENT_SESSION
    user_id = update.effective_user.id

    if ALLOWED_USERS and user_id not in ALLOWED_USERS:
        await update.message.reply_text("Not authorized.")
        return

    ACTIVE_CHAT_ID = update.effective_chat.id

    await update.message.reply_text(
        f"Terminal Bridge Active!\n\n"
        f"Session: {CURRENT_SESSION}\n"
        f"Relay: ENABLED\n\n"
        f"Commands:\n"
        f"/screen - Current terminal view\n"
        f"/sessions - List tmux sessions\n"
        f"/switch <name> - Switch session\n"
        f"/mute - Pause relay\n"
        f"/unmute - Resume relay\n\n"
        f"Type anything to send to terminal."
    )


async def screen(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Get current terminal screen."""
    if ALLOWED_USERS and update.effective_user.id not in ALLOWED_USERS:
        return

    if not session_exists():
        await update.message.reply_text("No session.")
        return

    content = get_pane_content().strip()
    if not content:
        content = "(empty)"

    if len(content) > 4000:
        content = content[-4000:]
        content = "...(truncated)\n" + content

    await update.message.reply_text(content)


async def sessions(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """List all tmux sessions."""
    global CURRENT_SESSION

    if ALLOWED_USERS and update.effective_user.id not in ALLOWED_USERS:
        return

    all_sessions = list_sessions()
    if not all_sessions:
        await update.message.reply_text("No sessions found.")
        return

    msg = "Sessions:\n\n"
    for s in all_sessions:
        if s == CURRENT_SESSION:
            msg += f"→ {s} ✓\n"
        else:
            msg += f"  {s}\n"
    await update.message.reply_text(msg)


async def switch(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Switch to a different tmux session."""
    global CURRENT_SESSION

    if ALLOWED_USERS and update.effective_user.id not in ALLOWED_USERS:
        return

    if not context.args:
        await update.message.reply_text("Usage: /switch <session_name>")
        return

    target = context.args[0]
    if not session_exists(target):
        await update.message.reply_text(f"Session '{target}' not found.")
        return

    CURRENT_SESSION = target
    await update.message.reply_text(f"Switched to: {target}")


async def mute(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Mute the relay."""
    global ACTIVE_CHAT_ID

    if ALLOWED_USERS and update.effective_user.id not in ALLOWED_USERS:
        return

    ACTIVE_CHAT_ID = None
    await update.message.reply_text("Relay muted. Use /unmute to resume.")


async def unmute(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Unmute the relay."""
    global ACTIVE_CHAT_ID

    if ALLOWED_USERS and update.effective_user.id not in ALLOWED_USERS:
        return

    ACTIVE_CHAT_ID = update.effective_chat.id
    await update.message.reply_text("Relay active!")


async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle regular messages - send to terminal."""
    global ACTIVE_CHAT_ID

    if ALLOWED_USERS and update.effective_user.id not in ALLOWED_USERS:
        await update.message.reply_text("Not authorized.")
        return

    if not session_exists():
        await update.message.reply_text("No session.")
        return

    ACTIVE_CHAT_ID = update.effective_chat.id
    text = update.message.text
    send_to_tmux(text)


async def post_init(application):
    """Start the terminal watcher after bot initializes."""
    asyncio.create_task(terminal_watcher(application.bot))


def main():
    """Start the bot."""
    if not BOT_TOKEN:
        print("Error: TELEGRAM_BOT_TOKEN environment variable not set")
        print("Usage: TELEGRAM_BOT_TOKEN=xxx ALLOWED_USER_IDS=123,456 python relay.py")
        exit(1)

    print(f"Starting Telegram TMux Relay...")
    print(f"Default session: {DEFAULT_SESSION}")
    print(f"Allowed users: {ALLOWED_USERS if ALLOWED_USERS else 'ALL (not recommended)'}")

    app = Application.builder().token(BOT_TOKEN).post_init(post_init).build()

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("screen", screen))
    app.add_handler(CommandHandler("sessions", sessions))
    app.add_handler(CommandHandler("switch", switch))
    app.add_handler(CommandHandler("mute", mute))
    app.add_handler(CommandHandler("unmute", unmute))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))

    print("Bot running!")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
