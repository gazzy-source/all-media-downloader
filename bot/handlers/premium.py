"""
Download packs, paid with Telegram Stars (currency "XTR", no payment provider).

Each user gets FREE_DOWNLOADS free downloads (see services/quota.py), then:

  /premium (also /buy, ⭐ in the menu) → pick a pack → Stars invoice in the
  buyer's private chat → pre_checkout_query (we re-check account, buyer, pack
  and price) → successful_payment adds the pack. Every charge keeps its
  telegram_payment_charge_id, so the owner can /refund it.

Channels (and groups' anonymous admins) are free, capped per day; they have
nothing to buy.

Owner commands: /approvefree <id> (lifetime free, never counted),
/revokefree <id>, /refund <user id>.

Telegram requires bots selling digital goods to answer /paysupport.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, LabeledPrice, Update
from telegram.constants import ParseMode
from telegram.error import TelegramError
from telegram.ext import ContextTypes

from bot.config import ADMIN_IDS
from bot.services import binance_pay, quota

logger = logging.getLogger(__name__)

CURRENCY = "XTR"  # Telegram Stars


def _html(s: str) -> str:
    return str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _n(x: int) -> str:
    return f"{x:,}"


# ----------------------------------------------------------------- payload
def _payload(account: int, payer: int, downloads: int, stars: int) -> str:
    return f"dl:{account}:{payer}:{downloads}:{stars}"


def _parse_payload(payload: str) -> tuple[int, int, int, int] | None:
    parts = (payload or "").split(":")
    if len(parts) != 5 or parts[0] != "dl":
        return None
    try:
        return int(parts[1]), int(parts[2]), int(parts[3]), int(parts[4])
    except ValueError:
        return None


# ------------------------------------------------------------------- texts
def quota_text(user_id: int) -> str:
    """The user's balance and the packs on offer."""
    st = quota.status(user_id)
    if st["admin"] or st["approved"]:
        head = "♾ <b>You have unlimited free downloads</b> (approved by the owner).\n\n"
    elif st["remaining"] > 0:
        head = (f"📥 You have <b>{_n(st['remaining'])}</b> downloads left "
                f"({_n(st['used'])} of {_n(st['allowance'])} used).\n\n")
    else:
        head = (f"🚫 You've used all <b>{_n(st['allowance'])}</b> downloads "
                f"({_n(quota.FREE)} free" + (f" + {_n(st['bought'])} bought" if st["bought"] else "")
                + ").\n\n")
    packs = "\n".join(f"• ⭐ <b>{_n(s)} Stars</b> → <b>{_n(n)}</b> more downloads"
                      for n, s in quota.PACKS)
    return (
        f"{head}⭐ <b>Get more downloads</b>\n\n"
        f"Everyone gets {_n(quota.FREE)} free downloads: in this chat, inline and in "
        "groups, all counted together. Then:\n\n"
        f"{packs}\n\n"
        "Packs never expire and stack. Buyers also skip ahead in the queue.\n"
        f"Channels are free, up to {_n(quota.CHAT_DAILY)} downloads a day.\n\n"
        + ("💳 Or pay in USDT with Binance Pay.\n\n" if binance_pay.enabled() else "")
        + "<i>Stars payments are handled by Telegram. Help: /paysupport</i>"
    )


def _packs_markup() -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton(
        f"⭐ {_n(n)} downloads — {_n(s)} Stars", callback_data=f"pay:{n}")]
        for n, s in quota.PACKS]
    rows += [[InlineKeyboardButton(
        f"💳 {_n(n)} downloads — {_usdt(u)} USDT", callback_data=f"bnb:{n}")]
        for n, u in binance_pay.offers()]
    return InlineKeyboardMarkup(rows)


def _usdt(units: int) -> str:
    return binance_pay.fmt_units(units).rstrip("0").rstrip(".")


def refusal(account: int, *, user_id: int | None, private: bool,
            bot_username: str) -> tuple[str, InlineKeyboardMarkup | None]:
    """What to say when an account is out of downloads, and the way on."""
    if quota.is_chat(account):
        # Channels and anonymous admins: free, capped per day; nothing to buy.
        if not quota.status(account)["covered"]:
            days = quota.FREE_CHAT_RELEASE_DAYS
            if days > 0:
                shown = f"{days:g} day" + ("" if days == 1 else "s")
                way = (f"A chat I'm removed from keeps its place for {shown}, so ask the "
                       "bot owner to approve this one.")
            else:
                way = "Remove me from one of them, or ask the bot owner to approve this one."
            return (f"🚫 The person who added me here already has {_n(quota.FREE_CHATS)} "
                    f"free chats with me. {way}", None)
        return (f"⏳ This chat has used today's {_n(quota.CHAT_DAILY)} free downloads. "
                "More from 00:00 UTC.", None)
    if private and user_id == account:
        return quota_text(account), _packs_markup()
    text = (f"🚫 You've used your {_n(quota.status(account)['allowance'])} downloads. "
            "Get more in a private chat with me ⭐")
    if not bot_username:
        return text, None
    return text, InlineKeyboardMarkup([[InlineKeyboardButton(
        "⭐ Get more downloads", url=f"https://t.me/{bot_username}?start=buy")]])


# ---------------------------------------------------------------- commands
async def cmd_premium(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/premium and /buy: the balance and the packs."""
    msg, user = update.effective_message, update.effective_user
    if not msg or not user:
        return
    chat = update.effective_chat
    if chat is not None and chat.type != "private":
        me = getattr(context.bot, "username", "") or ""
        await msg.reply_text(
            "⭐ Downloads are bought in a private chat with me.",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton(
                "⭐ Open", url=f"https://t.me/{me}?start=buy")]]) if me else None)
        return
    await msg.reply_text(quota_text(user.id), parse_mode=ParseMode.HTML,
                         reply_markup=_packs_markup())


async def handle_premium_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """pay:<downloads> sends the invoice; prem:* (older menus) shows the packs."""
    query, user = update.callback_query, update.effective_user
    if not query or not user:
        return
    data = query.data or ""
    if data.startswith("prem:"):
        if query.message:
            await query.message.reply_text(quota_text(user.id), parse_mode=ParseMode.HTML,
                                           reply_markup=_packs_markup())
        return
    parts = data.split(":")
    if len(parts) != 2 or parts[0] != "pay" or not parts[1].isdigit():
        return  # incl. pay:<n>:<chat> from older menus: chats no longer buy
    offer = quota.pack(int(parts[1]))
    if offer is None:
        if query.message:
            await query.message.reply_text("That offer has changed — open /premium again.")
        return
    downloads, stars = offer
    chat = update.effective_chat
    target = user.id if chat is None or chat.type != "private" else chat.id
    try:
        await context.bot.send_invoice(
            chat_id=target,
            title=f"{_n(downloads)} downloads",
            description=f"{_n(downloads)} more downloads. Never expire.",
            payload=_payload(user.id, user.id, downloads, stars),
            provider_token="",  # Stars: no provider
            currency=CURRENCY,
            prices=[LabeledPrice(f"{_n(downloads)} downloads", stars)],
        )
    except TelegramError as e:
        logger.warning("could not send the %s-download invoice: %s", downloads, e)
        if query.message:
            await query.message.reply_text(
                "Couldn't open the payment. Start a private chat with me and try /premium.")


async def handle_precheckout(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Telegram asks before charging: approve only OUR invoice, at OUR price, for its buyer."""
    q = update.pre_checkout_query
    if not q:
        return
    parsed = _parse_payload(q.invoice_payload)
    ok = (
        parsed is not None
        and parsed[0] == parsed[1] == q.from_user.id
        and quota.pack(parsed[2]) == (parsed[2], parsed[3])
        and q.currency == CURRENCY
        and q.total_amount == parsed[3]
    )
    try:
        if ok:
            await q.answer(ok=True)
        else:
            await q.answer(ok=False, error_message=(
                "This offer has changed. Please open /premium again for the current price."))
    except TelegramError as e:
        logger.warning("pre-checkout answer failed: %s", e)


_IN = ("member", "administrator", "creator")
_OUT = ("left", "kicked", "banned")


async def handle_my_chat_member(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Who added the bot to a channel or group (each person gets FREE_CHATS free ones)."""
    cm = update.my_chat_member
    if not cm or cm.chat.type == "private":
        return
    old = getattr(cm.old_chat_member, "status", None)
    new = getattr(cm.new_chat_member, "status", None)
    # Telegram's own time orders the events: handled concurrently, an "added"
    # and a "removed" can be processed in the wrong order.
    at = cm.date.timestamp() if getattr(cm, "date", None) else None
    try:
        if new in _IN and old not in _IN and cm.from_user:
            await asyncio.to_thread(quota.chat_added, cm.chat.id, cm.from_user.id, at)
            logger.info("added to chat %s by %s", cm.chat.id, cm.from_user.id)
        elif new in _OUT and old not in _OUT:
            await asyncio.to_thread(quota.chat_removed, cm.chat.id, at)
            logger.info("removed from chat %s", cm.chat.id)
    except Exception:  # noqa: BLE001 — bookkeeping only
        logger.exception("could not record a membership change for %s", cm.chat.id)


async def _tell_admins(context, text: str) -> None:
    for admin in ADMIN_IDS:
        try:
            await context.bot.send_message(admin, text, parse_mode=ParseMode.HTML)
        except TelegramError:
            pass


async def handle_successful_payment(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg, user = update.effective_message, update.effective_user
    sp = getattr(msg, "successful_payment", None) if msg else None
    if not sp or not user:
        return
    parsed = _parse_payload(sp.invoice_payload)
    charge = sp.telegram_payment_charge_id
    if sp.currency != CURRENCY or parsed is None or parsed[1] != user.id:
        logger.error("unexpected payment from %s: %s %s (charge %s)",
                     user.id, sp.currency, sp.invoice_payload, charge)
        await _tell_admins(context, f"⚠️ Unexpected payment from <code>{user.id}</code>: "
                                    f"{_html(sp.invoice_payload)}. Charge: <code>{_html(charge)}</code>")
        return
    account, _, downloads, _ = parsed
    try:
        st = await asyncio.to_thread(
            quota.add_pack, account, user.id, charge_id=charge, stars=sp.total_amount,
            downloads=downloads)
    except quota.NotSaved:
        # The charge id is the refund trail: it must reach the log and the owner.
        logger.error("PACK NOT SAVED for %s (payer %s): charge %s, %s Stars, %s downloads",
                     account, user.id, charge, sp.total_amount, downloads)
        await _tell_admins(context, f"⚠️ Payment from <code>{user.id}</code> could not be saved. "
                                    f"Charge: <code>{_html(charge)}</code> ({downloads} downloads "
                                    f"for {account}) — /refund {user.id}.")
        await msg.reply_text(
            "⚠️ Your payment went through, but I couldn't add the downloads just "
            "now. The owner has been told and will fix it — or use /paysupport.")
        return
    logger.info("pack bought: %s downloads for %s by %s, %s Stars", downloads, account,
                user.id, sp.total_amount)
    await _tell_admins(context, f"⭐ <code>{user.id}</code> bought {_n(downloads)} downloads"
                                f"{'' if account == user.id else f' for {account}'} "
                                f"({sp.total_amount} Stars).")
    who = "You now have" if account == user.id else f"<code>{account}</code> now has"
    await msg.reply_text(
        f"✅ <b>{_n(downloads)} downloads added.</b>\n\n"
        f"{who} <b>{_n(max(0, st['remaining']))}</b> downloads left. Thank you for "
        "supporting the bot!",
        parse_mode=ParseMode.HTML,
    )


_SUPPORT_COOLDOWN = 600  # one forwarded request per user per 10 min
_last_support: dict[int, float] = {}
_all_support: list[float] = []
_SUPPORT_PER_MINUTE = 5


async def cmd_paysupport(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    Required by Telegram for bots that sell digital goods. "/paysupport <what
    happened>" reaches the owner; a plain reply in the chat would go nowhere.
    """
    msg, user = update.effective_message, update.effective_user
    if not msg or not user:
        return
    text = " ".join(getattr(context, "args", None) or []).strip()
    if not text:
        await msg.reply_text(
            "💬 <b>Payment support</b>\n\n"
            "Downloads are paid with Telegram Stars"
            + (" or Binance Pay (USDT)" if binance_pay.enabled() else "")
            + ". If you were charged but the "
            "downloads weren't added, or you want a refund, send:\n\n"
            "<code>/paysupport what happened and the date</code>\n\n"
            "It goes straight to the bot owner. Refunds return to your Stars "
            "balance."
            + ("\n\nBinance payments are refunded manually by the owner."
               if binance_pay.enabled() else ""),
            parse_mode=ParseMode.HTML,
        )
        return
    now = time.monotonic()
    if now - _last_support.get(user.id, -_SUPPORT_COOLDOWN) < _SUPPORT_COOLDOWN:
        await msg.reply_text("✅ Your earlier request was received — the owner "
                             "will get back to you here.")
        return
    # All accounts together: at most a few forwards a minute to the owner.
    recent = [t for t in _all_support if now - t < 60]
    if len(recent) >= _SUPPORT_PER_MINUTE:
        await msg.reply_text("⏳ Support is busy right now — please try again in a minute.")
        return
    # Claimed BEFORE the awaits below: with concurrent updates, a burst of
    # /paysupport all passed the check and all reached the owner.
    _last_support[user.id] = now
    _all_support[:] = recent + [now]
    if len(_last_support) > 5000:
        for k in [k for k, t in _last_support.items() if now - t > _SUPPORT_COOLDOWN]:
            del _last_support[k]
    who = f"@{user.username}" if getattr(user, "username", None) else "no username"
    try:
        st = quota.status(user.id)
        bal = f"{st['used']} used of {st['allowance']}" + (" (approved)" if st["approved"] else "")
    except Exception:  # noqa: BLE001 — the request must still reach the owner
        bal = "unknown"
    note = (
        f"💬 <b>Payment support</b> from <code>{user.id}</code> ({_html(who)})\n"
        f"Downloads: {bal}\n\n"
        f"<blockquote>{_html(text[:1500])}</blockquote>\nRefund: <code>/refund {user.id}</code>"
    )
    delivered = False
    for admin in ADMIN_IDS:
        try:
            await context.bot.send_message(admin, note, parse_mode=ParseMode.HTML,
                                           disable_web_page_preview=True)
            delivered = True
        except TelegramError as e:
            logger.warning("paysupport forward to %s failed: %s", admin, e)
    if not delivered:
        logger.error("paysupport from %s not delivered (no reachable admin)",
                     user.id)
        _last_support.pop(user.id, None)  # let them try again
        await msg.reply_text("⚠️ Couldn't reach the owner right now — please try "
                             "again in a little while.")
        return
    await msg.reply_text("✅ Sent to the bot owner. You'll get an answer in this "
                         "chat.")


async def cmd_refund(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Admin only: /refund <user_id> — refunds that user's latest Stars purchase."""
    msg, user = update.effective_message, update.effective_user
    if not msg or not user or user.id not in ADMIN_IDS:
        return
    args = getattr(context, "args", None) or []
    if len(args) != 1 or not args[0].isdigit():
        await msg.reply_text("Usage: /refund <user_id> (the person who paid)")
        return
    payer = int(args[0])
    charge = quota.last_charge(payer)
    if not charge:
        await msg.reply_text("No refundable purchase for that user.")
        return
    if charge["charge_id"].startswith("binance:"):
        # Paid in USDT: there is nothing to refund through Telegram.
        try:
            await asyncio.to_thread(quota.mark_refunded, charge["charge_id"])
        except Exception:  # noqa: BLE001
            logger.exception("refund of %s not recorded", charge["charge_id"])
            await msg.reply_text("⚠️ Couldn't take the downloads back; try again.")
            return
        logger.info("admin %s took back Binance charge %s", user.id, charge["charge_id"])
        await msg.reply_text(
            f"✅ Took back the {charge['downloads']} downloads from {payer}. Send the USDT "
            f"back manually in Binance (<code>{_html(charge['charge_id'])}</code>).",
            parse_mode=ParseMode.HTML)
        return
    try:
        await context.bot.refund_star_payment(
            user_id=payer, telegram_payment_charge_id=charge["charge_id"])
    except TelegramError as e:
        await msg.reply_text(f"Refund failed: {e}")
        return
    try:
        await asyncio.to_thread(quota.mark_refunded, charge["charge_id"])
    except Exception:  # noqa: BLE001 — the Stars are already back with the payer
        # Unrecorded, the pack would stay live and a retry fails at Telegram
        # ("already refunded"): say exactly what to fix.
        logger.exception("refund of %s not recorded", charge["charge_id"])
        await msg.reply_text(
            f"⚠️ Refunded {charge['stars']} Stars to {payer}, but couldn't record it: "
            f"the {charge['downloads']} downloads are still on their balance. "
            f"Charge: <code>{_html(charge['charge_id'])}</code>", parse_mode=ParseMode.HTML)
        return
    logger.info("admin %s refunded %s Stars to %s", user.id, charge["stars"], payer)
    await msg.reply_text(f"✅ Refunded {charge['stars']} Stars to {payer}; the "
                         f"{charge['downloads']} downloads were taken back.")


async def handle_refunded_payment(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    Telegram tells the bot about refunds made outside /refund (e.g. through
    Telegram support): take that pack's downloads back too.
    """
    msg = update.effective_message
    rp = getattr(msg, "refunded_payment", None) if msg else None
    if not rp:
        return
    charge = rp.telegram_payment_charge_id
    try:
        await asyncio.to_thread(quota.mark_refunded, charge)
    except Exception:  # noqa: BLE001
        logger.exception("could not record the refund of %s", charge)
        await _tell_admins(context, f"⚠️ Refund of <code>{_html(charge)}</code> could not be "
                                    "recorded: its downloads are still on the balance.")
        return
    logger.info("payment %s refunded by Telegram (%s Stars)", charge, rp.total_amount)


def _target_id(update: Update, context) -> int | None:
    """An id argument (negative for a channel/group), or the replied-to sender."""
    args = getattr(context, "args", None) or []
    if args:
        raw = args[0].strip()
        return int(raw) if re.fullmatch(r"-?[0-9]+", raw) else None  # "--5": usage
    reply = getattr(update.effective_message, "reply_to_message", None)
    if reply is not None:
        sender_chat = getattr(reply, "sender_chat", None)
        if sender_chat is not None:
            # Only a chat that IS an account: the channel itself, or the
            # group (anonymous admins). A member posting "as" their own
            # channel is neither, and approving that channel would leave the
            # member's own allowance untouched: ask for the id instead.
            here = getattr(getattr(reply, "chat", None), "id", None)
            if sender_chat.id == here:
                return sender_chat.id
            if getattr(reply, "is_automatic_forward", False):
                # A linked channel's post mirrored into its group: counted
                # against the group (_actor_id), so that is what to approve.
                return here
            return None
        if getattr(reply, "from_user", None) is not None:
            return reply.from_user.id
    return None


async def cmd_approvefree(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Owner only: /approvefree <id> — lifetime free, never counted."""
    msg, user = update.effective_message, update.effective_user
    if not msg or not user or user.id not in ADMIN_IDS:
        return
    target = _target_id(update, context)
    if target is None:
        usage = ("Usage: <code>/approvefree &lt;user or channel id&gt;</code> (or reply to "
                 "their message). Undo with /revokefree.")
        chat = update.effective_chat
        if chat is None or chat.type == "private":  # the list never goes to a group
            ids = quota.approved_accounts()
            listing = ", ".join(f"<code>{i}</code>" for i in ids) if ids else "none yet"
            usage += f"\n\nApproved: {listing}"
        await msg.reply_text(usage, parse_mode=ParseMode.HTML)
        return
    await asyncio.to_thread(quota.set_approved, target, True, user.id)
    logger.info("admin %s approved %s as free", user.id, target)
    await msg.reply_text(f"♾ <code>{target}</code> is approved: unlimited downloads, never "
                         "counted, no daily cap. Undo with /revokefree.",
                         parse_mode=ParseMode.HTML)


async def cmd_revokefree(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Owner only: /revokefree <id> — back to the normal allowance."""
    msg, user = update.effective_message, update.effective_user
    if not msg or not user or user.id not in ADMIN_IDS:
        return
    target = _target_id(update, context)
    if target is None:
        await msg.reply_text("Usage: <code>/revokefree &lt;user or channel id&gt;</code> "
                             "(or reply to their message).", parse_mode=ParseMode.HTML)
        return
    await asyncio.to_thread(quota.set_approved, target, False, user.id)
    st = quota.status(target)
    logger.info("admin %s revoked free access of %s", user.id, target)
    left = (f"{_n(max(0, quota.CHAT_DAILY - st['today']))} of {_n(quota.CHAT_DAILY)} "
            "downloads left today" if st["chat"] else
            f"{_n(max(0, st['remaining']))} of {_n(st['allowance'])} downloads left")
    await msg.reply_text(
        f"↩️ <code>{target}</code> is back on the normal allowance: {left} "
        "(downloads made while approved were not counted).", parse_mode=ParseMode.HTML)
