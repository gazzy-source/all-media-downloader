"""PR #23 review findings: one regression test (or a few) per finding."""

from __future__ import annotations

import asyncio
import socket
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import bot.handlers.binance as bh
import bot.handlers.download as hd
import bot.handlers.inline as inl
import bot.handlers.premium as prem
from bot.services import binance_pay as bp
from bot.services import inline_cache, jobs, quota
from bot.services.dl_queue import QueueFull
from bot.services.downloader import MediaInfo
from bot.services.session import DownloadSession, sessions
from tests.conftest import FakeCallbackQuery, FakeMessage
from tests.test_download_packs import _done, _Flow, _res
from tests.test_inline import InlineBot, _chosen, _update

OWNER, USER = 1, 42
ANON = 1087968824  # GroupAnonymousBot
GROUP = -100200
U = 10**8
URL = "https://youtu.be/x"


@pytest.fixture(autouse=True)
def ledger(tmp_path, monkeypatch):
    quota._reset_for_tests(tmp_path / "q.sqlite3", enabled=True, free=100,
                           packs=((100, 100), (10000, 10000)))
    bp._reset_for_tests(tmp_path / "q.sqlite3", pay_id="PAYID-1")
    monkeypatch.setattr(quota, "ADMIN_IDS", {OWNER})
    monkeypatch.setattr(prem, "ADMIN_IDS", {OWNER})
    monkeypatch.setattr(bh, "_last_alert", float("-inf"))
    monkeypatch.setattr(bh, "_last_busy_alert", {}, raising=False)
    hd._last_quota_notice.clear()
    jobs._JOBS.clear()
    yield
    jobs._JOBS.clear()
    quota.flush()
    quota._reset_for_tests(tmp_path / "unused.sqlite3", enabled=False)
    bp._reset_for_tests(tmp_path / "unused.sqlite3", pay_id="", key="", secret="")


def use_up(account: int, n: int) -> None:
    for _ in range(n):
        quota.count(account)


def _left(account: int) -> bool:
    """What the next link of `account` would be told right now."""
    return quota.can_download(account, active=jobs.active_for(account))


def _query(chat):
    q = FakeCallbackQuery(data="q:s:720", message=FakeMessage(chat=chat))
    q.edits = []

    async def edit(text, **kw):
        q.edits.append((text, kw))

    q.edit_message_text = edit
    return q


def _session(sid, account=USER, chat_id=USER):
    return DownloadSession(session_id=sid, user_id=account, chat_id=chat_id, url=URL,
                           mode="video", quality="720")


# 1 ---------------------------------------- named PO-token provider resolved
class TestNamedLocalService:
    def test_provider_by_name_is_allowed_at_its_ip(self, monkeypatch):
        import bot.services.downloader as dl
        from bot.utils.deadline import PrivateAddressRefused, _check_address, public_only

        real = socket.getaddrinfo

        def fake(host, port, *a, **k):
            if host == "bgutil-provider":
                return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("172.18.0.5", port))]
            return real(host, port, *a, **k)

        monkeypatch.setattr(socket, "getaddrinfo", fake)
        monkeypatch.setattr(dl, "POT_PROVIDER_URL", "http://bgutil-provider:4416")
        with public_only(dl._local_services()):
            _check_address(("172.18.0.5", 4416))  # what connect() really sees
            with pytest.raises(PrivateAddressRefused):
                _check_address(("172.18.0.5", 4417))  # only the provider's port

    def test_unresolvable_name_keeps_the_name_only(self, monkeypatch):
        import bot.services.downloader as dl

        def nope(*a, **k):
            raise socket.gaierror("no")

        monkeypatch.setattr(socket, "getaddrinfo", nope)
        monkeypatch.setattr(dl, "POT_PROVIDER_URL", "http://bgutil-provider:4416")
        assert dl._local_services() == frozenset({("bgutil-provider", 4416)})


# 2 ------------------------------------------- cached deliveries are reserved
class TestCachedReservation(_Flow):
    @pytest.fixture
    def cached(self, monkeypatch):
        gate, sends = asyncio.Event(), []
        monkeypatch.setattr(hd.inline_cache, "get",
                            lambda url, key: {"file_id": "F", "kind": "video", "title": "C"})

        async def slow(*a, **k):
            sends.append(1)
            await gate.wait()  # a real send suspends: the others run meanwhile
            return SimpleNamespace(message_id=5)

        monkeypatch.setattr(hd, "_send_cached", slow)
        return SimpleNamespace(gate=gate, sends=sends)

    async def test_five_cached_links_with_one_left(self, fx, flow, cached):
        use_up(USER, 99)
        fx.chat.type, fx.chat.id = "supergroup", GROUP
        tasks = [asyncio.ensure_future(hd.auto_download_flow(fx.update(fx.msg(URL)), fx.ctx, URL))
                 for _ in range(5)]
        await asyncio.sleep(0.05)
        cached.gate.set()
        out = await asyncio.gather(*tasks)
        quota.flush()
        assert sum(out) == 1 and len(cached.sends) == 1
        assert quota.status(USER)["remaining"] == 0
        assert jobs._JOBS == {}, "reservations released"

    async def test_five_cached_menus_with_one_left(self, fx, flow, cached):
        use_up(USER, 99)
        tasks = [asyncio.ensure_future(hd.execute_download(_query(fx.chat), fx.ctx,
                                                           _session(f"s{i}")))
                 for i in range(5)]
        await asyncio.sleep(0.05)
        cached.gate.set()
        await asyncio.gather(*tasks)
        quota.flush()
        assert len(cached.sends) == 1 and flow.downloads == []
        assert quota.status(USER)["remaining"] == 0

    async def test_refused_cache_falls_back_to_a_download(self, fx, flow, monkeypatch):
        use_up(USER, 99)
        monkeypatch.setattr(hd.inline_cache, "get",
                            lambda url, key: {"file_id": "F", "kind": "video", "title": "C"})
        monkeypatch.setattr(hd, "_send_cached", lambda *a, **k: _done(None))
        fx.chat.type = "supergroup"
        assert await hd.auto_download_flow(fx.update(fx.msg(URL)), fx.ctx, URL)
        assert flow.downloads == [URL], "the reservation did not refuse its own download"


# 3 ---------------------------------------------- start_url_flow's account
class TestWizardAccount(_Flow):
    @pytest.fixture
    def wizard(self, fx, monkeypatch):
        monkeypatch.setattr(hd, "AUTO_DOWNLOAD_GROUPS", False)
        info = MediaInfo(url=URL, title="Clip", platform="YouTube", has_video=True,
                         available_heights=[720])
        monkeypatch.setattr(hd, "_extract_with_job_id", lambda url, jid: _done(info))
        fx.chat.type, fx.chat.id = "supergroup", GROUP
        fx.user.id = ANON

    async def test_anonymous_admin_is_the_group(self, fx, flow, wizard):
        m = fx.msg(URL)
        m.sender_chat = SimpleNamespace(id=GROUP)
        await hd.start_url_flow(fx.update(m), fx.ctx, URL)
        assert flow.rate_hits == [GROUP]
        s = sessions.get_for_user(ANON)
        assert s is not None, "the wizard opened"
        s.mode, s.quality = "video", "720"
        await hd.execute_download(_query(fx.chat), fx.ctx, s)
        quota.flush()
        assert quota.status(GROUP)["today"] == 1
        assert quota.status(ANON)["used"] == 0, "not the shared stand-in user"

    async def test_group_out_of_downloads_refuses_the_anonymous_admin(self, fx, flow, wizard):
        use_up(GROUP, 10)
        m = fx.msg(URL)
        m.sender_chat = SimpleNamespace(id=GROUP)
        await hd.start_url_flow(fx.update(m), fx.ctx, URL)
        assert sessions.get_for_user(ANON) is None and flow.rate_hits == []
        assert m.replies and "today's 10 free downloads" in m.replies[0][0]

    async def test_member_posting_as_own_channel_is_refused(self, fx, flow, wizard):
        fx.user.id = 777000
        m = fx.msg(URL)
        m.sender_chat = SimpleNamespace(id=-100555)
        await hd.start_url_flow(fx.update(m), fx.ctx, URL)
        assert sessions.get_for_user(777000) is None
        assert flow.rate_hits == [] and m.replies == []


# 4 ------------------------------------- a counted job is no longer "active"
class TestCountedNotActive(_Flow):
    async def test_auto_flow(self, fx, flow, monkeypatch):
        use_up(USER, 98)
        seen = []
        monkeypatch.setattr(hd, "record_download", lambda *a, **k: seen.append(_left(USER)))
        fx.chat.type = "supergroup"
        assert await hd.auto_download_flow(fx.update(fx.msg(URL)), fx.ctx, URL)
        assert seen == [True], "counted once, not used + active"

    async def test_execute_download(self, fx, flow, monkeypatch):
        use_up(USER, 98)
        seen = []
        monkeypatch.setattr(hd, "record_download", lambda *a, **k: seen.append(_left(USER)))
        await hd.execute_download(_query(fx.chat), fx.ctx, _session("s1"))
        assert seen == [True]

    async def test_inline(self, ictx, monkeypatch, tmp_path):
        use_up(USER, 98)
        seen = []

        async def fake_send(*a, **k):
            return SimpleNamespace(message_id=9, video=SimpleNamespace(file_id="NEWVID"),
                                   audio=None, document=None, photo=None)

        monkeypatch.setattr(inl.download_manager, "download", lambda **kw: _done(_res(tmp_path)))
        monkeypatch.setattr(inl.download_manager, "cleanup_result_files", lambda r: None)
        monkeypatch.setattr(hd, "_send_media", fake_send)
        monkeypatch.setattr(inl, "record_download", lambda *a, **k: seen.append(_left(USER)))
        await inl.handle_chosen_inline_result(_update(chosen_inline_result=_chosen("vp:x")), ictx)
        assert seen == [True]


@pytest.fixture
def ictx(monkeypatch, tmp_path):
    inline_cache._reset_for_tests(tmp_path / "inline_cache.json")
    monkeypatch.setattr(inl, "STORAGE_CHAT_ID", None)
    monkeypatch.setattr(inl, "ADMIN_IDS", {OWNER})
    monkeypatch.setattr(inl, "INLINE_ENABLED", True)
    monkeypatch.setattr(inl, "check_public_url", lambda url: None)
    monkeypatch.setattr(inl, "_fetch_title", lambda url: "Cool Clip")
    monkeypatch.setattr(inl, "record_download", lambda *a, **k: None)
    monkeypatch.setattr(inl.rate_limiter, "allow", lambda uid: (True, 0))
    return SimpleNamespace(bot=InlineBot())


# 5 ------------------------------------------------- wider amount suffixes
def _fill(units_list, now):
    with closing(bp._connect()) as con:
        con.executemany("INSERT INTO binance_orders (id, user, downloads, units, status, "
                        "created, expires) VALUES (?,?,?,?, 'pending', ?, ?)",
                        [(f"f{i}", 10_000 + i, 100, u, now, now + 3600)
                         for i, u in enumerate(units_list)])


class TestWiderSuffix:
    def test_amounts_span_the_wider_range(self):
        units = {bp.create_order(u, 100, now=1000.0)["units"] for u in range(1, 151)}
        assert len(units) == 150, "150 buyers of one pack, no 'busy'"
        assert all(U < x <= U + 4_990_000 for x in units)

    def test_last_free_amount_is_found(self):
        _fill([U + s * 10_000 for s in range(1, 500) if s != 321], now=1000.0)
        assert bp.create_order(1, 100, now=1000.0)["units"] == U + 321 * 10_000

    def test_busy_only_when_every_amount_is_reserved(self):
        _fill([U + s * 10_000 for s in range(1, 500)], now=1000.0)
        with pytest.raises(RuntimeError, match="busy"):
            bp.create_order(1, 100, now=1000.0)

    async def test_busy_alerts_admins_once_an_hour(self, monkeypatch):
        def busy(*a, **k):
            raise RuntimeError("busy")

        monkeypatch.setattr(bp, "create_order", busy)
        ctx = SimpleNamespace(bot=AsyncMock(), args=[])
        for _ in range(3):
            msg = SimpleNamespace(reply_text=AsyncMock())
            upd = SimpleNamespace(
                callback_query=SimpleNamespace(data="bnb:100", message=msg, answer=AsyncMock()),
                effective_user=SimpleNamespace(id=USER),
                effective_chat=SimpleNamespace(type="private", id=USER), effective_message=msg)
            await bh.handle_callback(upd, ctx)
            assert "busy" in msg.reply_text.await_args.args[0]
        alerts = [c.args[1] for c in ctx.bot.send_message.await_args_list if c.args[0] == OWNER]
        assert len(alerts) == 1
        assert "100-download pack are all reserved" in alerts[0]


# 6 ------------------------------------------- poll start after an idle spell
T0 = 1_700_000_000.0


def _row(tx, units, t, **kw):
    r = {"orderType": "C2C", "transactionId": tx, "transactionTime": int(t * 1000),
         "amount": bp.fmt_units(units), "currency": "USDT", "payerInfo": {"binanceId": "9"}}
    r.update(kw)
    return r


def _recording(rows, starts):
    def fetch(start_ms, end_ms):
        starts.append(start_ms)
        return [r for r in rows if start_ms <= r["transactionTime"] <= end_ms]
    return fetch


def _set_cursor(ms):
    with closing(bp._connect()) as con:
        con.execute("INSERT OR REPLACE INTO binance_kv VALUES ('cursor_ms', ?)", (str(ms),))


class TestIdleCursor:
    def test_resumes_from_the_oldest_payable_order(self):
        _set_cursor(int(T0 * 1000))  # last poll saw history up to T0
        later = T0 + 30 * 24 * 3600  # a month without orders
        o = bp.create_order(USER, 100, now=later)
        personal = _row("old", 7 * U, T0 + 3600)  # an unrelated personal transfer
        paid = _row("p1", o["units"], later + 60)
        starts = []
        events = bp.poll_once(_recording([personal, paid], starts), now=later + 120)
        assert starts[0] == int(later * 1000) - bp._OVERLAP_MS
        assert [e["tx"] for e in events] == ["p1"] and events[0]["kind"] == "paid"

    def test_outage_longer_than_the_grace_still_reads_an_on_time_payment(self):
        a = bp.create_order(USER, 100, now=T0)
        _set_cursor(int(T0 * 1000))  # polling stopped right after A was created
        paid_a = _row("pa", a["units"], T0 + 60)  # on time, never polled
        back = T0 + 30 * 3600  # polling was down for 30 h
        bp.create_order(USER + 1, 100, now=back)  # B: still payable
        starts = []
        events = bp.poll_once(_recording([paid_a], starts), now=back + 120)
        assert starts[0] <= int(T0 * 1000)
        assert [e["tx"] for e in events] == ["pa"]

    def test_no_payable_order_keeps_the_cursor(self):
        _set_cursor(int(T0 * 1000))
        starts = []
        bp.poll_once(_recording([], starts), now=T0 + 7 * 24 * 3600)
        assert starts[0] == int(T0 * 1000) - bp._OVERLAP_MS


# 7 ------------------------------------------ automatic-forward reply target
class TestTargetAutomaticForward:
    def test_reply_to_mirrored_post_targets_the_group(self):
        reply = SimpleNamespace(sender_chat=SimpleNamespace(id=-100555),
                                chat=SimpleNamespace(id=GROUP), is_automatic_forward=True,
                                from_user=None)
        upd = SimpleNamespace(effective_message=SimpleNamespace(reply_to_message=reply))
        assert prem._target_id(upd, SimpleNamespace(args=[])) == GROUP


# 8 ------------------------------------------- /binanceok derives the pack
def _payment(tx, units, *, currency="USDT", reason="unmatched"):
    with closing(bp._connect()) as con:
        con.execute("INSERT INTO binance_payments (transaction_id, units, currency, tx_time, "
                    "payer, outcome, order_id, raw, reason) VALUES (?,?,?,?,?, 'review', NULL, "
                    "'{}', ?)", (tx, units, currency, T0, "9", reason))


def _admin():
    return SimpleNamespace(effective_message=SimpleNamespace(reply_text=AsyncMock()),
                           effective_user=SimpleNamespace(id=OWNER))


class TestBinanceOkDerivesPack:
    @pytest.fixture
    def packs(self, tmp_path):
        quota._reset_for_tests(tmp_path / "q.sqlite3", packs=((100, 100), (500, 500)))
        bp._reset_for_tests(tmp_path / "q.sqlite3", pay_id="PAYID-1",
                            packs=((100, U), (500, 5 * U)))

    async def test_unmatched_amount_gets_its_pack(self, packs):
        _payment("t5", 5 * U + 1_230_000)  # the 500 pack + its suffix
        ctx = SimpleNamespace(bot=AsyncMock(), args=["t5", str(USER)])
        admin = _admin()
        await bh.cmd_binanceok(admin, ctx)
        assert "Credited 500 downloads" in admin.effective_message.reply_text.await_args.args[0]
        assert quota.status(USER)["bought"] == 500

    async def test_no_matching_pack_requires_a_count(self, packs):
        _payment("t7", 7 * U)
        ctx = SimpleNamespace(bot=AsyncMock(), args=["t7", str(USER)])
        admin = _admin()
        await bh.cmd_binanceok(admin, ctx)
        assert "Usage" in admin.effective_message.reply_text.await_args.args[0]
        assert quota.status(USER)["bought"] == 0

    async def test_unsupported_currency_requires_a_count(self, packs):
        _payment("tb", U + 10_000, currency="BUSD", reason="unsupported")
        ctx = SimpleNamespace(bot=AsyncMock(), args=["tb", str(USER)])
        admin = _admin()
        await bh.cmd_binanceok(admin, ctx)
        assert "Usage" in admin.effective_message.reply_text.await_args.args[0]
        assert quota.status(USER)["bought"] == 0

    async def test_review_hint_shows_the_pack_or_asks_for_a_count(self, packs):
        ctx = SimpleNamespace(bot=AsyncMock())
        ev = {"kind": "review", "tx": "t5", "amount": "5.0123", "units": 5 * U + 1_230_000,
              "reason": "unmatched", "user": None, "downloads": None, "payer": "9",
              "currency": "USDT"}
        await bh._announce(ctx, ev)
        text = ctx.bot.send_message.await_args.args[1]
        assert "500 downloads" in text
        ctx = SimpleNamespace(bot=AsyncMock())
        await bh._announce(ctx, dict(ev, tx="t7", amount="7.0000", units=7 * U))
        text = ctx.bot.send_message.await_args.args[1]
        assert "&lt;downloads&gt;" in text and "count" in text

    def test_unannounced_events_carry_units_and_currency(self, packs):
        _payment("t5", 5 * U + 1_230_000)
        ev = bp.unannounced()[0]
        assert ev["units"] == 5 * U + 1_230_000 and ev["currency"] == "USDT"


# 9 ---------------------------------------------- strict id argument parsing
class TestTargetIdParsing:
    @pytest.mark.parametrize("raw", ["--5", "-", "5-", "+5", "٤٢"])
    def test_malformed_ids_show_usage(self, raw):
        upd = SimpleNamespace(effective_message=SimpleNamespace(reply_to_message=None))
        assert prem._target_id(upd, SimpleNamespace(args=[raw])) is None

    def test_plain_ids(self):
        upd = SimpleNamespace(effective_message=SimpleNamespace(reply_to_message=None))
        assert prem._target_id(upd, SimpleNamespace(args=["-1001234"])) == -1001234
        assert prem._target_id(upd, SimpleNamespace(args=["42"])) == 42


# 10 ------------------------------------- refusals refund and say why
class TestRefusalRefunds(_Flow):
    @pytest.fixture
    def refunds(self, monkeypatch):
        out = []
        monkeypatch.setattr(hd.rate_limiter, "refund", lambda uid: out.append(uid))
        return out

    async def test_second_check_refunds_and_explains(self, fx, flow, refunds, monkeypatch):
        use_up(USER, 99)
        other = []

        async def concurrent_link(*a, **k):
            # Another link of the same account starts during the awaits.
            other.append(jobs.start("dm:1:99", USER))
            return False

        monkeypatch.setattr(hd, "_refuse_private_url", concurrent_link)
        fx.chat.type, fx.chat.id = "supergroup", GROUP
        m = fx.msg(URL)
        assert not await hd.auto_download_flow(fx.update(m), fx.ctx, URL)
        assert flow.downloads == [] and refunds == [USER]
        status = m.children[0]
        assert status.edits == [], "the progress message is removed, not edited"
        assert [r[0] for r in m.replies[1:]] == [
            prem.refusal(USER, user_id=None, private=False, bot_username="mediabot")[0]]

    @pytest.mark.parametrize("chat_type", ["private", "supergroup"])
    async def test_five_links_one_left_one_refusal(self, fx, flow, refunds, monkeypatch,
                                                   chat_type):
        use_up(USER, 99)

        async def public(*a, **k):
            await asyncio.sleep(0)  # all five pass the first check before any job exists
            return False

        monkeypatch.setattr(hd, "_refuse_private_url", public)
        fx.chat.type = chat_type
        fx.chat.id = USER if chat_type == "private" else GROUP
        msgs = [fx.msg(URL) for _ in range(5)]
        for i, m in enumerate(msgs):
            m._next_id = 1000 + 10 * i  # distinct status messages, as in Telegram
        out = await asyncio.gather(*(hd.auto_download_flow(fx.update(m), fx.ctx, URL)
                                     for m in msgs))
        assert sum(out) == 1 and len(refunds) == 4
        said = [t for m in msgs for t, _ in m.replies if "used" in t]  # "used all" / "used your"
        said += [t for m in msgs for c in m.children for t, _ in c.edits if "used" in t]
        assert len(said) == 1, "one refusal, not one per link"

    async def test_channel_second_check_keeps_the_throttled_notice(self, fx, flow, refunds,
                                                                   monkeypatch):
        from tests.test_download_packs import _channel_post

        use_up(-100300, 9)

        async def concurrent_post(*a, **k):
            jobs.start("dm:-100300:99", -100300)
            return False

        monkeypatch.setattr(hd, "_refuse_private_url", concurrent_post)
        upd = _channel_post(fx)
        m = upd.effective_message
        assert not await hd.auto_download_flow(upd, fx.ctx, URL)
        assert refunds == [-100300] and flow.downloads == []
        assert m.children[0].edits == [], "the progress message is removed, not edited"
        assert [r[0] for r in m.replies[1:]] == [
            "⏳ This chat has used today's 10 free downloads. More from 00:00 UTC."]

    async def test_queue_full_refunds_auto_flow(self, fx, flow, refunds, monkeypatch):
        async def full(*a, **k):
            raise QueueFull()

        monkeypatch.setattr(jobs, "run_queued", full)
        fx.chat.type = "supergroup"
        assert not await hd.auto_download_flow(fx.update(fx.msg(URL)), fx.ctx, URL)
        assert refunds == [USER]

    async def test_queue_full_refunds_execute_download(self, fx, flow, refunds, monkeypatch):
        async def full(*a, **k):
            raise QueueFull()

        monkeypatch.setattr(jobs, "run_queued", full)
        await hd.execute_download(_query(fx.chat), fx.ctx, _session("s1"))
        assert refunds == [USER]

    async def test_queue_full_refunds_inline(self, ictx, refunds, monkeypatch):
        async def full(*a, **k):
            raise QueueFull()

        inl_refunds = []
        monkeypatch.setattr(inl.rate_limiter, "refund", lambda uid: inl_refunds.append(uid))
        monkeypatch.setattr(jobs, "run_queued", full)
        await inl.handle_chosen_inline_result(_update(chosen_inline_result=_chosen("vp:x")), ictx)
        assert inl_refunds == [USER]
