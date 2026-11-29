"""
Binance Pay (USDT) as a second way to buy download packs.

  bnb:<downloads> button -> order with a unique amount -> buyer pays the owner's
  Pay ID -> poll_job (repeating job) matches the Pay history -> pack added.
  Anything that cannot be matched safely is parked for the owner:
  /binanceok <transactionId> <user id> [downloads] credits it by hand.

All HTTP and SQLite work runs in worker threads, never on the event loop.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from contextlib import closing

from telegram import Update
from telegram.constants import ParseMode
from telegram.error import TelegramError
from telegram.ext import ContextTypes

from bot import config
from bot.handlers import premium
from bot.handlers.premium import _html, _n, _tell_admins
from bot.services import binance_pay

logger = logging.getLogger(__name__)

_poll_lock = asyncio.Lock()
_ALERT_EVERY = 3600.0
_last_alert = float("-inf")  # monotonic time of the last error alert to the owner
_last_busy_alert: dict[int, float] = {}  # pack -> monotonic time of its "all reserved" alert


def _order_text(units: int) -> str:
    return (
        "💳 <b>Pay with Binance</b>\n\n"
        f"Send <b>exactly</b> <code>{binance_pay.fmt_units(units)}</code> USDT to Binance "
        f"Pay ID <code>{_html(binance_pay._PAY_ID)}</code>.\n\n"
        f"Valid for {config.BINANCE_ORDER_TTL_MIN} minutes. Downloads are added "
        "automatically within about a minute.\n"
        "<i>Any other amount needs a manual check by the owner.</i>"
    )


async def handle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """bnb:<downloads> — create an order and show the exact amount to send."""
    query, user = update.callback_query, update.effective_user
    if not query or not user:
        return
    msg = getattr(query, "message", None) or update.effective_message
    if msg is None:
        return
    chat = update.effective_chat
    if chat is None or chat.type != "private":
        await msg.reply_text("💳 Pay in a private chat with me, then open /premium.")
        return
    parts = (query.data or "").split(":")
    if len(parts) != 2 or parts[0] != "bnb" or not parts[1].isdigit():
        return
    try:
        order = await asyncio.to_thread(binance_pay.create_order, user.id, int(parts[1]))
    except ValueError:
        await msg.reply_text("That offer has changed — open /premium again.")
        return
    except RuntimeError as e:
        if str(e) == "too_many":
            await msg.reply_text("⏳ You have several unpaid Binance orders. Pay one of "
                                 "them, or try again tomorrow.")
        else:  # "busy": no free amount right now
            logger.warning("no free Binance amount for the %s-download pack", parts[1])
            await msg.reply_text("Binance payments are busy right now — try again in a minute.")
            await _alert_busy(context, int(parts[1]))
        return
    except Exception:  # noqa: BLE001
        logger.exception("could not create a Binance order for %s", user.id)
        await msg.reply_text("Couldn't start the payment. Please try again shortly.")
        return
    try:
        await msg.reply_text(_order_text(order["units"]), parse_mode=ParseMode.HTML)
    except TelegramError as e:
        logger.warning("could not show the Binance order to %s: %s", user.id, e)


async def _alert_error(context, exc: Exception) -> None:
    global _last_alert
    now = time.monotonic()
    if now - _last_alert < _ALERT_EVERY:
        return
    _last_alert = now
    await _tell_admins(context, "⚠️ Binance Pay polling failed: "
                                f"<code>{_html(type(exc).__name__)}: {_html(str(exc)[:200])}</code>")


async def _alert_busy(context, downloads: int) -> None:
    """Every amount of a pack is reserved: tell the owner, at most once an hour per pack."""
    now = time.monotonic()
    if now - _last_busy_alert.get(downloads, float("-inf")) < _ALERT_EVERY:
        return
    _last_busy_alert[downloads] = now
    await _tell_admins(context, f"⚠️ Binance amounts for the {_n(downloads)}-download pack "
                                "are all reserved: buyers are told to try again later.")


def _hint_downloads(ev: dict) -> int | None:
    """The pack /binanceok would credit for this event without a count, or None."""
    if ev.get("downloads"):
        return ev["downloads"]
    if ev.get("reason") == "unsupported" or str(ev.get("currency", "")).upper() != "USDT":
        return None
    return binance_pay.pack_for_units(int(ev.get("units") or 0))


async def _tell_admins_ok(context, text: str) -> bool:
    """Like premium._tell_admins, but says whether at least one admin got it."""
    delivered = False
    for admin in premium.ADMIN_IDS:
        try:
            await context.bot.send_message(admin, text, parse_mode=ParseMode.HTML)
            delivered = True
        except TelegramError as e:
            logger.warning("could not reach admin %s: %s", admin, e)
    return delivered


async def _announce(context, ev: dict) -> bool:
    """Send an event's messages; True when it is safe to mark it announced."""
    tx, amount = _html(ev["tx"]), _html(ev["amount"])
    # The payment's own currency: a review payment may be BUSD, BNB, ... and
    # "5 USDT" for 5 BNB would mislead whoever credits it by hand.
    currency = _html(ev.get("currency") or "?")
    if ev["kind"] == "paid":
        await _tell_admins(context, f"💳 <code>{ev['user']}</code> paid {amount} {currency} "
                                    f"for {_n(ev['downloads'])} downloads "
                                    f"(<code>{tx}</code>).")
        try:
            await context.bot.send_message(
                ev["user"], f"✅ <b>{_n(ev['downloads'])} downloads added.</b> "
                            "Thank you for supporting the bot!", parse_mode=ParseMode.HTML)
        except TelegramError as e:
            logger.warning("could not tell %s about their Binance payment: %s", ev["user"], e)
        return True
    who = f" from Binance ID <code>{_html(ev['payer'])}</code>" if ev.get("payer") else ""
    uid = ev.get("user") or "&lt;user id&gt;"
    n = _hint_downloads(ev)
    credit = (f"<code>/binanceok {tx} {uid}</code> ({_n(n)} downloads)" if n else
              f"<code>/binanceok {tx} {uid} &lt;downloads&gt;</code> (no pack matches "
              "this amount: give the count)")
    # A review payment nobody was told about would be hidden for good.
    return await _tell_admins_ok(
        context,
        f"🔎 Binance payment needs a manual check{who}.\n"
        f"Tx: <code>{tx}</code>\nAmount: {amount} {currency}\nReason: {_html(ev['reason'])}\n"
        f"Credit with: {credit}")


async def poll_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Repeating job: match new Pay history to open orders (skipped when idle)."""
    if _poll_lock.locked():
        return
    async with _poll_lock:
        try:
            if await asyncio.to_thread(binance_pay.needs_poll):
                await asyncio.to_thread(binance_pay.poll_once)
        except Exception as e:  # noqa: BLE001 — BinanceError, NotSaved, sqlite3.Error, ...
            logger.warning("Binance poll failed: %s: %s", type(e).__name__, e)
            await _alert_error(context, e)
        # Always, even after a failed poll: payments committed before the failure
        # (or before a restart) are announced from the persisted state.
        try:
            events = await asyncio.to_thread(binance_pay.unannounced)
        except Exception:  # noqa: BLE001
            logger.exception("could not list unannounced Binance payments")
            return
        for ev in events:
            try:
                done = await _announce(context, ev)
            except Exception:  # noqa: BLE001 — a broken chat must not block marking
                logger.exception("could not announce Binance event %s", ev.get("tx"))
                done = ev["kind"] != "review"
            if not done:
                continue  # retried on the next run
            try:
                await asyncio.to_thread(binance_pay.mark_announced, ev["tx"])
            except Exception:  # noqa: BLE001
                logger.exception("could not mark %s announced", ev.get("tx"))


async def cmd_binancepending(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Admin only: payments waiting for a manual /binanceok."""
    msg, user = update.effective_message, update.effective_user
    if not msg or not user or user.id not in premium.ADMIN_IDS:
        return
    rows = await asyncio.to_thread(binance_pay.pending_reviews, 20)
    if not rows:
        await msg.reply_text("No Binance payments waiting for review.")
        return
    lines = []
    for r in rows:
        when = time.strftime("%Y-%m-%d %H:%M", time.gmtime(r["time"])) if r["time"] else "?"
        who = f", from <code>{_html(r['payer'])}</code>" if r["payer"] else ""
        lines.append(f"• <code>{_html(r['tx'])}</code> {_html(r['amount'])} {_html(r['currency'])} "
                     f"— {_html(r['reason'])}, {when} UTC{who}")
    await msg.reply_text("🔎 <b>Binance payments to review</b>\n\n" + "\n".join(lines)
                         + "\n\nCredit with <code>/binanceok &lt;tx&gt; &lt;user id&gt; "
                           "[downloads]</code>",
                         parse_mode=ParseMode.HTML)


def _default_downloads(tx: str) -> int | None:
    """
    The matched order's pack for this payment, else the offer its USDT amount
    pays for (base up to base + the largest suffix). None: give the count.
    KeyError: the poller has not seen this transaction.
    """
    try:
        with closing(binance_pay._connect()) as con:
            r = con.execute("SELECT order_id, units, currency, reason FROM binance_payments "
                            "WHERE transaction_id=?", (tx,)).fetchone()
    except Exception:  # noqa: BLE001 — the admin gives the count instead
        logger.exception("could not look up the order of %s", tx)
        return None
    if r is None:
        raise KeyError(tx)
    try:
        o = binance_pay._order(r[0]) if r[0] else None
        if o:
            return o["downloads"]
        return _hint_downloads({"units": r[1], "currency": r[2], "reason": r[3]})
    except Exception:  # noqa: BLE001 — the admin gives the count instead
        logger.exception("could not look up the order of %s", tx)
        return None


async def cmd_binanceok(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Admin only: /binanceok <transactionId> <user id> [downloads]."""
    msg, user = update.effective_message, update.effective_user
    if not msg or not user or user.id not in premium.ADMIN_IDS:
        return
    args = getattr(context, "args", None) or []
    if len(args) not in (2, 3) or not all(re.fullmatch(r"[0-9]+", a) for a in args[1:]):
        await msg.reply_text("Usage: /binanceok <transactionId> <user id> [downloads]")
        return
    tx, target = args[0], int(args[1])
    try:
        downloads = (int(args[2]) if len(args) == 3
                     else await asyncio.to_thread(_default_downloads, tx))
    except KeyError:
        await msg.reply_text("Unknown transaction id (the poller has not seen it).")
        return
    if not downloads:
        await msg.reply_text("Usage: /binanceok <transactionId> <user id> <downloads> — "
                             "no pack matches this payment, so give the count.")
        return
    try:
        st = await asyncio.to_thread(binance_pay.credit_manually, tx, target, downloads)
    except KeyError:
        await msg.reply_text("Unknown transaction id (the poller has not seen it).")
        return
    except ValueError as e:
        await msg.reply_text(f"Not credited: {e}")
        return
    except Exception as e:  # noqa: BLE001
        logger.exception("manual Binance credit of %s failed", tx)
        await msg.reply_text(f"⚠️ Could not credit: {type(e).__name__}")
        return
    logger.info("admin %s credited binance:%s to %s (%s downloads)", user.id, tx, target, downloads)
    await msg.reply_text(f"✅ Credited {_n(downloads)} downloads to {target} "
                         f"({_n(max(0, st['remaining']))} left).")
    try:
        await context.bot.send_message(
            target, f"✅ <b>{_n(downloads)} downloads added.</b> Thank you for supporting "
                    "the bot!", parse_mode=ParseMode.HTML)
    except TelegramError:
        await msg.reply_text(f"(Could not message {target}; tell them yourself.)")
