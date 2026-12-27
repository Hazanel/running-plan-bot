#!/usr/bin/env python3
"""
Telegram bot + HTTP health endpoint for Render.

Local (no PUBLIC_URL): long-polling getUpdates.
Render (RENDER_EXTERNAL_URL set): webhook — Telegram POSTs to /telegram.

Message handling is done directly in the webhook path (not only via
python-telegram-bot handlers) so a gallery photo always gets a reply.
"""

from __future__ import annotations

import asyncio
import io
import logging
import os
import tempfile
from pathlib import Path

from aiohttp import web
from datetime import date, timedelta

from telegram import InputFile, Update
from telegram.ext import Application, CommandHandler, ContextTypes, MessageHandler, filters

from analyze import analyze_day
from suunto_uploader import RUNNER_NAME, parse_handwritten_plan, upload_to_intervals

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    force=True,
)
log = logging.getLogger("running-plan-bot")
logging.getLogger("aiohttp.access").setLevel(logging.INFO)
# httpx logs the full Telegram URL including the bot token — keep that out of Render logs.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
PORT = int(os.environ.get("PORT", "8080"))
# Render sets RENDER_EXTERNAL_URL like https://running-plan-bot.onrender.com
PUBLIC_URL = (
    os.environ.get("PUBLIC_URL")
    or os.environ.get("RENDER_EXTERNAL_URL")
    or ""
).rstrip("/")

# Deduplicate Telegram retries of the same update (slow Gemini/upload used to
# delay the webhook 200, so Telegram POSTed again and we uploaded twice).
_seen_update_ids: set[int] = set()


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    if not msg:
        return
    await msg.reply_text(
        f"Send me a photo of the handwritten plan for {RUNNER_NAME}.\n"
        "I'll parse it and upload to Intervals.icu (Suunto).\n\n"
        "Commands:\n"
        "• /analyze — most recent run (or /analyze YYYY-MM-DD / today / yesterday / monday)\n"
        "From WhatsApp: open image → Share → Telegram → this bot."
    )


def _parse_analyze_day(args: list[str]) -> date | None:
    """None means 'most recent run' (not tied to a weekday)."""
    if not args:
        return None
    key = args[0].lower()
    if key in ("recent", "last"):
        return None
    if key in ("monday", "mon"):
        today = date.today()
        return today - timedelta(days=(today.weekday() - 0) % 7)
    if key == "today":
        return date.today()
    if key == "yesterday":
        return date.today() - timedelta(days=1)
    return date.fromisoformat(args[0])


async def analyze_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    if not msg:
        return
    try:
        day = _parse_analyze_day(list(context.args or []))
    except ValueError:
        await msg.reply_text("Usage: /analyze [YYYY-MM-DD|today|yesterday|monday|recent]")
        return

    label = day.isoformat() if day else "most recent run"
    await msg.reply_text(f"Analyzing {label} from Intervals.icu…")
    try:
        report = await asyncio.to_thread(analyze_day, day)
    except Exception as e:
        log.exception("analyze failed")
        await msg.reply_text(f"Analyze failed: {e}")
        return

    text = report["text"]
    # Telegram caption/text limit is 4096.
    if len(text) > 4000:
        text = text[:3990] + "\n…"
    await msg.reply_text(text)

    for caption, png in report["charts"]:
        await msg.reply_photo(
            photo=InputFile(io.BytesIO(png), filename="chart.png"),
            caption=caption[:1000],
        )


def _image_file_id(msg) -> str | None:
    """Telegram photo, or an image sent as a document (common from WhatsApp share)."""
    if msg.photo:
        return msg.photo[-1].file_id
    doc = msg.document
    if doc and (doc.mime_type or "").startswith("image/"):
        return doc.file_id
    return None


async def process_plan_message(msg, bot) -> None:
    """Shared path for webhook and polling handlers."""
    file_id = _image_file_id(msg)
    if not file_id:
        await msg.reply_text("Send a plan photo (or image file), not text.")
        return

    await msg.reply_text("Got it — parsing the plan…")
    tg_file = await bot.get_file(file_id)

    with tempfile.TemporaryDirectory() as tmp:
        img_path = Path(tmp) / "plan.jpg"
        await tg_file.download_to_drive(custom_path=str(img_path))

        parse_task = asyncio.create_task(
            asyncio.to_thread(parse_handwritten_plan, str(img_path))
        )
        # Keep the chat alive while Gemini runs (can take >60s).
        while True:
            try:
                workouts = await asyncio.wait_for(asyncio.shield(parse_task), timeout=30)
                break
            except asyncio.TimeoutError:
                await msg.reply_text("Still parsing with Gemini…")
            except Exception as e:
                log.exception("parse failed")
                await msg.reply_text(f"Parse failed: {e}")
                return

        if not workouts:
            await msg.reply_text("No workouts found in the image.")
            return

        preview = [f"Parsed {len(workouts)} workout(s):"]
        for w in workouts:
            line = f"• {w.get('date')} — {w.get('name')}"
            reps = w.get("hard_reps")
            if reps:
                line += f" ({reps} hard"
                if w.get("elad_override"):
                    line += ", Elad override"
                line += ")"
            preview.append(line)
        await msg.reply_text("\n".join(preview))
        await msg.reply_text("Uploading to Intervals.icu…")

        try:
            n = await asyncio.to_thread(upload_to_intervals, workouts)
        except Exception as e:
            log.exception("upload failed")
            await msg.reply_text(f"Upload failed: {e}")
            return

    await msg.reply_text(
        f"Done. Uploaded {n} workout(s). They should sync to Suunto shortly."
    )


async def handle_plan_image(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    if not msg:
        return
    await process_plan_message(msg, context.bot)


async def health(_request: web.Request) -> web.Response:
    # RENDER_GIT_COMMIT is set by Render so we can see which deploy is live.
    commit = (os.environ.get("RENDER_GIT_COMMIT") or "local")[:7]
    return web.Response(text=f"ok {commit}")


async def webhook_info(request: web.Request) -> web.Response:
    """Safe Telegram webhook diagnostics (no secrets)."""
    app: Application = request.app["bot_app"]
    info = await app.bot.get_webhook_info()
    return web.json_response({
        "url": info.url,
        "pending_update_count": info.pending_update_count,
        "last_error_message": info.last_error_message,
        "last_error_date": info.last_error_date.isoformat() if info.last_error_date else None,
        "ip_address": info.ip_address,
        "public_url": PUBLIC_URL,
    })


async def resync_webhook(request: web.Request) -> web.Response:
    """Re-register the webhook while warm so Telegram retries a 502 backlog."""
    app: Application = request.app["bot_app"]
    if not PUBLIC_URL:
        return web.json_response({"ok": False, "error": "PUBLIC_URL unset"}, status=500)
    webhook = f"{PUBLIC_URL}/telegram"
    await app.bot.set_webhook(
        url=webhook,
        drop_pending_updates=False,
        allowed_updates=["message"],
    )
    info = await app.bot.get_webhook_info()
    log.info(
        "Resynced webhook pending=%s last_error=%s",
        info.pending_update_count,
        info.last_error_message,
    )
    return web.json_response({
        "ok": True,
        "url": info.url,
        "pending_update_count": info.pending_update_count,
        "last_error_message": info.last_error_message,
    })


async def telegram_webhook(request: web.Request) -> web.Response:
    """Ack Telegram immediately, then process. Slow handlers must not block the 200."""
    app: Application = request.app["bot_app"]
    data = await request.json()
    update = Update.de_json(data, app.bot)
    if update is None:
        log.warning("Ignoring undecodable update: %s", data)
        return web.Response(text="ok")

    uid = update.update_id
    if uid in _seen_update_ids:
        log.info("Ignoring duplicate update_id=%s", uid)
        return web.Response(text="ok")
    _seen_update_ids.add(uid)
    if len(_seen_update_ids) > 500:
        _seen_update_ids.clear()

    msg = update.effective_message
    kind = "none"
    if msg is not None:
        if msg.photo:
            kind = "photo"
        elif msg.document:
            kind = f"document:{msg.document.mime_type}"
        elif msg.text:
            kind = "text"
        else:
            kind = "other"
    log.info("Telegram update_id=%s kind=%s", uid, kind)

    async def _run() -> None:
        try:
            # Handle /start via PTB, everything else directly so gallery photos
            # cannot get lost if handler dispatch fails.
            text = (msg.text or "").strip() if msg else ""
            # Commands go through PTB handlers (/start, /analyze, …).
            if text.startswith("/"):
                await app.process_update(update)
                return
            # Telegram only entity-tags "/…"; accept common typos for /start.
            if msg is not None and text in (r"\start", "start"):
                await msg.reply_text(
                    f"Send me a photo of the handwritten plan for {RUNNER_NAME}.\n"
                    "I'll parse it and upload to Intervals.icu (Suunto).\n\n"
                    "Tip: use /start (forward slash)."
                )
                return
            if msg is None:
                return
            await process_plan_message(msg, app.bot)
        except Exception:
            log.exception("process failed for update_id=%s", uid)
            if msg is not None:
                try:
                    await msg.reply_text("Bot error while processing. Check Render logs.")
                except Exception:
                    log.exception("failed to send error reply for update_id=%s", uid)

    asyncio.create_task(_run())
    return web.Response(text="ok")


async def on_startup(web_app: web.Application) -> None:
    bot_app: Application = web_app["bot_app"]
    await bot_app.initialize()
    await bot_app.start()
    if PUBLIC_URL:
        webhook = f"{PUBLIC_URL}/telegram"
        # Keep pending updates — free-tier cold start often wakes on the user's
        # photo, and drop_pending_updates=True makes that look like "nothing happened".
        await bot_app.bot.set_webhook(
            url=webhook,
            drop_pending_updates=False,
            allowed_updates=["message"],
        )
        info = await bot_app.bot.get_webhook_info()
        log.info(
            "Webhook set to %s (pending=%s last_error=%s)",
            info.url,
            info.pending_update_count,
            info.last_error_message,
        )
    else:
        log.info("No PUBLIC_URL/RENDER_EXTERNAL_URL — use local polling mode instead")


async def on_cleanup(web_app: web.Application) -> None:
    bot_app: Application = web_app["bot_app"]
    # Do not delete_webhook here — during redeploy Telegram should keep POSTing
    # to the same URL so the new instance can pick up messages.
    await bot_app.stop()
    await bot_app.shutdown()


def build_bot_app() -> Application:
    if not TOKEN:
        raise SystemExit("TELEGRAM_BOT_TOKEN is required")
    # updater=None: custom aiohttp webhook via process_update (PTB recommendation).
    bot_app = Application.builder().token(TOKEN).updater(None).build()
    bot_app.add_handler(CommandHandler("start", start))
    bot_app.add_handler(CommandHandler("analyze", analyze_cmd))
    # Polling mode still uses handlers.
    bot_app.add_handler(MessageHandler(filters.ALL & ~filters.COMMAND, handle_plan_image))
    return bot_app


def run_webhook_server() -> None:
    bot_app = build_bot_app()
    web_app = web.Application()
    web_app["bot_app"] = bot_app
    web_app.router.add_get("/health", health)
    web_app.router.add_get("/", health)
    web_app.router.add_get("/webhook-info", webhook_info)
    web_app.router.add_get("/resync", resync_webhook)
    web_app.router.add_post("/telegram", telegram_webhook)
    web_app.on_startup.append(on_startup)
    web_app.on_cleanup.append(on_cleanup)
    log.info("Starting webhook server on 0.0.0.0:%s for %s", PORT, RUNNER_NAME)
    web.run_app(web_app, host="0.0.0.0", port=PORT)


def run_polling() -> None:
    bot_app = build_bot_app()
    log.info("Starting polling bot for %s", RUNNER_NAME)
    bot_app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    if PUBLIC_URL:
        run_webhook_server()
    else:
        run_polling()
