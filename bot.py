import asyncio
import json
import logging
import os
import signal
import tempfile
import time

from dotenv import load_dotenv
from telegram import Update
from telegram.error import TelegramError
from telegram.ext import Application, CommandHandler, ContextTypes

from grinder import VanityGrinder, validate_pattern, MAX_PATTERN_LENGTH

load_dotenv()

logging.basicConfig(
    format="%(asctime)s [%(levelname)s] %(message)s",
    level=logging.INFO,
)
log = logging.getLogger(__name__)

TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
if not TOKEN:
    raise RuntimeError("TELEGRAM_BOT_TOKEN not set — add it as an env var")

ALLOWED_USERS: set[int] | None = None
_raw = os.getenv("ALLOWED_USER_IDS", "").strip()
if _raw:
    ALLOWED_USERS = {int(uid.strip()) for uid in _raw.split(",") if uid.strip()}

MAX_WORKERS = int(os.getenv("MAX_WORKERS", "0")) or None
JOB_TIMEOUT = int(os.getenv("JOB_TIMEOUT_SECONDS", "3600"))

LONG_PATTERN_THRESHOLD = 6
PROGRESS_INTERVAL = 30
POLL_INTERVAL = 2

active_jobs: dict[int, VanityGrinder] = {}
monitor_tasks: dict[int, asyncio.Task] = {}


def _check_access(user_id: int) -> bool:
    if ALLOWED_USERS is None:
        return True
    return user_id in ALLOWED_USERS


def _cleanup_job(user_id: int):
    grinder = active_jobs.pop(user_id, None)
    if grinder:
        grinder.stop()
    task = monitor_tasks.pop(user_id, None)
    if task and not task.done():
        task.cancel()


def _cleanup_all():
    for user_id in list(active_jobs.keys()):
        _cleanup_job(user_id)
    log.info("All active jobs cleaned up")


async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "Solana Vanity Wallet Generator\n\n"
        "/grind <prefix> — find address starting with prefix\n"
        "/grind <prefix> <suffix> — match both prefix and suffix\n"
        "/status — check current job progress\n"
        "/cancel — stop the current grind\n\n"
        f"Max pattern length: {MAX_PATTERN_LENGTH} chars\n"
        f"Job timeout: {JOB_TIMEOUT // 60} minutes\n"
        "Only base58 characters (no 0, O, I, l)."
    )


async def grind_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id

    if not _check_access(user_id):
        await update.message.reply_text("You don't have access to this bot.")
        return

    if user_id in active_jobs:
        await update.message.reply_text("You already have an active job. /cancel first.")
        return

    args = context.args
    if not args or len(args) > 2:
        await update.message.reply_text("Usage: /grind <prefix> [suffix]")
        return

    prefix = args[0]
    suffix = args[1] if len(args) == 2 else ""

    if not validate_pattern(prefix):
        await update.message.reply_text(
            f"Invalid prefix — base58 only (no 0, O, I, l), max {MAX_PATTERN_LENGTH} chars."
        )
        return
    if suffix and not validate_pattern(suffix):
        await update.message.reply_text(
            f"Invalid suffix — base58 only (no 0, O, I, l), max {MAX_PATTERN_LENGTH} chars."
        )
        return

    total_len = len(prefix) + len(suffix)
    if total_len > MAX_PATTERN_LENGTH:
        await update.message.reply_text(
            f"Combined pattern is {total_len} chars — max is {MAX_PATTERN_LENGTH}."
        )
        return

    warning = ""
    if total_len >= LONG_PATTERN_THRESHOLD:
        warning = f"\n\nPattern is {total_len} chars — this could take a very long time."

    grinder = VanityGrinder(prefix, suffix, max_workers=MAX_WORKERS)
    active_jobs[user_id] = grinder
    grinder.start()

    log.info("User %d started grind: prefix=%s suffix=%s workers=%d", user_id, prefix, suffix, grinder.num_workers)

    pattern_desc = f"prefix=`{prefix}`"
    if suffix:
        pattern_desc += f" suffix=`{suffix}`"

    await update.message.reply_text(
        f"Grinding with {grinder.num_workers} workers\n"
        f"Pattern: {pattern_desc}\n"
        f"Timeout: {JOB_TIMEOUT // 60} min{warning}",
        parse_mode="Markdown",
    )

    task = asyncio.create_task(_monitor_job(user_id, update.effective_chat.id, context.bot))
    monitor_tasks[user_id] = task


async def _monitor_job(user_id: int, chat_id: int, bot):
    last_progress = time.monotonic()

    try:
        while user_id in active_jobs:
            await asyncio.sleep(POLL_INTERVAL)

            grinder = active_jobs.get(user_id)
            if not grinder:
                return

            if grinder.get_elapsed() >= JOB_TIMEOUT:
                attempts = grinder.get_attempts()
                _cleanup_job(user_id)
                log.info("User %d job timed out after %d attempts", user_id, attempts)
                await bot.send_message(
                    chat_id=chat_id,
                    text=f"Job timed out after {JOB_TIMEOUT // 60} minutes ({attempts:,} attempts). Try a shorter pattern.",
                )
                return

            result = grinder.get_result()
            if result:
                attempts = grinder.get_attempts()
                elapsed = grinder.get_elapsed()
                _cleanup_job(user_id)

                address = result["address"]
                keypair = result["keypair"]
                speed = attempts / elapsed if elapsed > 0 else 0

                log.info("User %d match found: %s in %.1fs (%d attempts)", user_id, address, elapsed, attempts)

                await bot.send_message(
                    chat_id=chat_id,
                    text=(
                        f"Match found\n\n"
                        f"`{address}`\n\n"
                        f"Attempts: {attempts:,}\n"
                        f"Speed: {speed:,.0f} keys/sec\n"
                        f"Time: {elapsed:.1f}s\n\n"
                        f"This keypair was transmitted over Telegram. "
                        f"Import it and move funds to a fresh wallet immediately."
                    ),
                    parse_mode="Markdown",
                )

                tmp_path = None
                try:
                    with tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False) as f:
                        json.dump(keypair, f)
                        tmp_path = f.name

                    with open(tmp_path, "rb") as f:
                        await bot.send_document(
                            chat_id=chat_id,
                            document=f,
                            filename=f"{address}.json",
                        )
                finally:
                    if tmp_path:
                        try:
                            os.unlink(tmp_path)
                        except OSError:
                            pass
                return

            error = grinder.get_error()
            if error:
                _cleanup_job(user_id)
                log.error("User %d worker error: %s", user_id, error[:200])
                await bot.send_message(
                    chat_id=chat_id,
                    text=f"Worker crashed:\n```\n{error[:500]}\n```",
                    parse_mode="Markdown",
                )
                return

            if not grinder.is_running():
                _cleanup_job(user_id)
                log.error("User %d all workers died", user_id)
                await bot.send_message(chat_id=chat_id, text="All workers died unexpectedly.")
                return

            now = time.monotonic()
            if now - last_progress >= PROGRESS_INTERVAL:
                last_progress = now
                attempts = grinder.get_attempts()
                elapsed = grinder.get_elapsed()
                speed = attempts / elapsed if elapsed > 0 else 0
                remaining = JOB_TIMEOUT - elapsed
                await bot.send_message(
                    chat_id=chat_id,
                    text=(
                        f"Grinding...\n"
                        f"Attempts: {attempts:,}\n"
                        f"Speed: {speed:,.0f} keys/sec\n"
                        f"Elapsed: {elapsed:.0f}s\n"
                        f"Timeout in: {remaining:.0f}s"
                    ),
                )

    except TelegramError as e:
        log.error("Telegram API error for user %d: %s", user_id, e)
        _cleanup_job(user_id)
    except asyncio.CancelledError:
        pass
    except Exception as e:
        log.error("Monitor error for user %d: %s", user_id, e, exc_info=True)
        _cleanup_job(user_id)


async def cancel_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    grinder = active_jobs.get(user_id)

    if not grinder:
        await update.message.reply_text("No active job.")
        return

    attempts = grinder.get_attempts()
    elapsed = grinder.get_elapsed()
    _cleanup_job(user_id)
    log.info("User %d cancelled after %d attempts", user_id, attempts)
    await update.message.reply_text(f"Cancelled after {attempts:,} attempts ({elapsed:.1f}s).")


async def status_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    grinder = active_jobs.get(user_id)

    if not grinder:
        await update.message.reply_text("No active job.")
        return

    attempts = grinder.get_attempts()
    elapsed = grinder.get_elapsed()
    speed = attempts / elapsed if elapsed > 0 else 0
    remaining = max(0, JOB_TIMEOUT - elapsed)

    pattern_desc = f"prefix=`{grinder.prefix}`"
    if grinder.suffix:
        pattern_desc += f" suffix=`{grinder.suffix}`"

    await update.message.reply_text(
        f"Pattern: {pattern_desc}\n"
        f"Workers: {grinder.num_workers}\n"
        f"Attempts: {attempts:,}\n"
        f"Speed: {speed:,.0f} keys/sec\n"
        f"Elapsed: {elapsed:.0f}s\n"
        f"Timeout in: {remaining:.0f}s",
        parse_mode="Markdown",
    )


async def post_shutdown(app: Application):
    _cleanup_all()


def main():
    signal.signal(signal.SIGTERM, lambda *_: _cleanup_all())

    app = Application.builder().token(TOKEN).build()
    app.add_handler(CommandHandler("start", start_cmd))
    app.add_handler(CommandHandler("grind", grind_cmd))
    app.add_handler(CommandHandler("cancel", cancel_cmd))
    app.add_handler(CommandHandler("status", status_cmd))
    app.post_shutdown = post_shutdown

    log.info(
        "Bot starting — workers=%s timeout=%ds allowed_users=%s",
        MAX_WORKERS or "auto",
        JOB_TIMEOUT,
        ALLOWED_USERS or "all",
    )
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
