"""The eight remaining review items, fixed for the MVP (2026-11-23)."""

from __future__ import annotations

import asyncio
import socket
import threading
from types import SimpleNamespace

import pytest

import bot.handlers.download as hd
import bot.handlers.premium as prem
from bot.services import dl_queue, quota

OWNER = 1


@pytest.fixture(autouse=True)
def ledger(tmp_path, monkeypatch):
    quota._reset_for_tests(tmp_path / "q.sqlite3", enabled=True)
    monkeypatch.setattr(quota, "ADMIN_IDS", {OWNER})
    yield
    quota.flush()
    quota._reset_for_tests(tmp_path / "unused.sqlite3", enabled=False)


# 1 ------------------------------------------- unconfirmed upload is delivered
class TestUnconfirmedUpload:
    async def test_channel_keeps_its_link_when_delivery_is_unconfirmed(self, monkeypatch):
        deleted = []

        async def unconfirmed(*a, **k):
            return hd._DELIVERED_UNCONFIRMED

        async def spy(context, chat_id, mid):
            deleted.append(mid)
            return True

        monkeypatch.setattr(hd, "_send_media", unconfirmed)
        monkeypatch.setattr(hd, "_try_delete", spy)
        out = await hd._replace_channel_post(SimpleNamespace(bot=None), -1, 7, None, None)
        assert out == "sent" and deleted == []


# 2 ------------------------------------------------------------- queue cap
class TestQueueCap:
    async def test_beyond_the_cap_is_refused_not_queued(self):
        q = dl_queue.DownloadQueue(slots=1, max_waiting=2)
        gate = asyncio.Event()

        async def busy():
            await gate.wait()

        running = asyncio.ensure_future(q.run(busy))
        waiters = [asyncio.ensure_future(q.run(busy)) for _ in range(2)]
        await asyncio.sleep(0.05)
        assert q.waiting == 2
        with pytest.raises(dl_queue.QueueFull):
            await q.run(busy)
        gate.set()
        await asyncio.gather(running, *waiters)

    def test_users_get_a_plain_message(self):
        from bot.services.downloader import DownloadManager

        assert DownloadManager._friendly_error(str(dl_queue.QueueFull())) == dl_queue.QUEUE_FULL_TEXT


# 3 ---------------------------------------- payment writes off the loop
class TestWritesDontHoldTheLedgerLock:
    def test_a_slow_commit_does_not_block_checks(self, monkeypatch):
        real = quota._connect
        writing, release = threading.Event(), threading.Event()

        class SlowCon:
            def __init__(self):
                self.c = real()

            def __enter__(self):
                return self.c.__enter__()

            def __exit__(self, *a):
                writing.set()
                release.wait(5)
                return self.c.__exit__(*a)

            def execute(self, *a):
                return self.c.execute(*a)

            def close(self):
                self.c.close()

        quota.status(42)  # load the ledger first
        monkeypatch.setattr(quota, "_connect", SlowCon)
        t = threading.Thread(target=lambda: quota.set_approved(7, True, by=OWNER))
        t.start()
        writing.wait(5)
        done = threading.Event()
        threading.Thread(target=lambda: (quota.can_download(42), done.set())).start()
        assert done.wait(1), "a check waited for the disk"
        release.set()
        t.join()
        assert quota.is_exempt(7)


# 4 ---------------------------------------- connect-time private-address guard
class TestPublicOnly:
    def test_private_connect_refused_in_a_download_thread(self):
        from bot.utils.deadline import PrivateAddressRefused, public_only

        s = socket.socket()
        try:
            with public_only(), pytest.raises(PrivateAddressRefused):
                s.connect(("127.0.0.1", 9))
        finally:
            s.close()

    def test_allowed_local_services_and_other_threads(self):
        from bot.utils.deadline import public_only

        srv = socket.socket()
        srv.bind(("127.0.0.1", 0))
        srv.listen(8)
        port = srv.getsockname()[1]
        try:
            c = socket.socket()
            with public_only({("127.0.0.1", port)}):
                c.connect(("127.0.0.1", port))  # the proxy / PO-token provider
            c.close()
            c = socket.socket()
            c.connect(("127.0.0.1", port))  # outside the block: untouched
            c.close()
        finally:
            srv.close()

    def test_proxy_and_provider_are_allowed(self, monkeypatch):
        import bot.services.downloader as dl

        monkeypatch.setattr(dl, "PROXY", "socks5://localhost:40000")
        monkeypatch.setattr(dl, "POT_PROVIDER_URL", None)
        allowed = dl._local_services()
        assert ("127.0.0.1", 40000) in allowed and ("127.0.0.1", 4416) in allowed


# 5 ---------------------------------------------- direct images fetched once
class TestDirectImageOnce:
    def test_no_page_fetch_for_a_direct_image(self, monkeypatch):
        import bot.services.media_detect as md
        from bot.services.downloader import download_manager

        fetched = []
        monkeypatch.setattr(md, "_fetch_html_cached", lambda u: fetched.append(u) or "")
        assert download_manager._discover_image_urls("https://x.com/a.jpg") == ["https://x.com/a.jpg"]
        assert fetched == []


# 7 -------------------------------------------- linked group mirror counting
class TestLinkedGroupMirror:
    def test_mirrored_post_counts_against_the_group(self, fx):
        fx.chat.type, fx.chat.id = "supergroup", -100200
        m = fx.msg("x")
        m.sender_chat, m.is_automatic_forward = SimpleNamespace(id=-100555), True
        assert hd._actor_id(fx.update(m)) == -100200


# 8 ---------------------------------------------- throwaway channel loophole
class TestChatsPerAdder:
    def test_fourth_chat_by_the_same_person_is_not_free(self):
        for i, chat in enumerate((-1001, -1002, -1003, -1004)):
            quota.chat_added(chat, 42)
        assert all(quota.can_download(c) for c in (-1001, -1002, -1003))
        assert not quota.can_download(-1004)
        text, _ = prem.refusal(-1004, user_id=None, private=False, bot_username="b")
        assert "already has 3 free chats" in text

    def test_removing_the_bot_frees_a_slot(self):
        # Freed FREE_CHAT_RELEASE_DAYS after the removal (audit 2026-11-29 M2),
        # not at once: tests/test_audit_2026_11_29.py covers the hold itself.
        for i, chat in enumerate((-1001, -1002, -1003, -1004)):
            quota.chat_added(chat, 42, at=100.0 + i)
        assert not quota.can_download(-1004)
        quota.chat_removed(-1001, at=200.0)  # long ago
        assert quota.can_download(-1004)

    def test_owner_and_old_chats_are_free(self):
        for chat in (-2001, -2002, -2003, -2004):
            quota.chat_added(chat, OWNER)
        assert quota.can_download(-2004)
        assert quota.can_download(-3000), "added before this existed: no adder known"

    def test_survives_a_restart(self, tmp_path):
        for chat in (-1001, -1002, -1003, -1004):
            quota.chat_added(chat, 42)
        quota._reset_for_tests(tmp_path / "q.sqlite3")
        assert not quota.can_download(-1004)

    async def test_membership_updates_are_recorded(self):
        def upd(old, new, chat=-1005, who=42):
            return SimpleNamespace(my_chat_member=SimpleNamespace(
                chat=SimpleNamespace(id=chat, type="channel"),
                old_chat_member=SimpleNamespace(status=old),
                new_chat_member=SimpleNamespace(status=new),
                from_user=SimpleNamespace(id=who)))

        await prem.handle_my_chat_member(upd("left", "administrator"), SimpleNamespace())
        assert quota._ledger.owner[-1005][0] == 42 and quota._ledger.owner[-1005][2]
        await prem.handle_my_chat_member(upd("administrator", "kicked"), SimpleNamespace())
        assert not quota._ledger.owner[-1005][2], "marked inactive"

    def test_out_of_order_events_keep_the_latest(self):
        quota.chat_removed(-1006, at=200.0)  # unknown chat: ignored
        quota.chat_added(-1006, 42, at=100.0)
        quota.chat_removed(-1006, at=300.0)
        quota.chat_added(-1006, 42, at=250.0)  # older than the removal: stale
        assert not quota._ledger.owner[-1006][2]

    def test_ties_have_a_stable_order(self):
        for chat in (-1001, -1002, -1003, -1004):
            quota.chat_added(chat, 42, at=500.0)  # same instant
        covered = [quota.can_download(c) for c in (-1004, -1003, -1002, -1001)]
        assert covered.count(True) == 3


    def test_added_wins_a_same_second_tie(self):
        quota.chat_added(-1007, 42, at=100.0)
        quota.chat_added(-1007, 42, at=200.0)
        quota.chat_removed(-1007, at=200.0)  # same second as the re-add
        assert quota._ledger.owner[-1007][2]

    def test_inactive_chat_still_gets_the_slot_check(self):
        for chat in (-1001, -1002, -1003):
            quota.chat_added(chat, 42, at=100.0)
        quota.chat_added(-1004, 42, at=200.0)
        quota.chat_removed(-1004, at=300.0)  # misordered/lost: the bot is really there
        assert not quota.can_download(-1004), "4th chat is not free just for being inactive"

    def test_older_chat_owner_table_is_migrated(self, tmp_path):
        import sqlite3

        path = tmp_path / "old.sqlite3"
        con = sqlite3.connect(path)
        con.execute("CREATE TABLE chat_owner (id INTEGER PRIMARY KEY, owner INTEGER NOT NULL,"
                    " ts REAL NOT NULL)")
        con.executemany("INSERT INTO chat_owner VALUES(?,?,?)",
                        [(-1001, 42, 1.0), (-1002, 42, 2.0), (-1003, 42, 3.0), (-1004, 42, 4.0)])
        con.commit()
        con.close()
        quota._reset_for_tests(path)
        assert quota.can_download(-1003) and not quota.can_download(-1004)
        quota.chat_removed(-1001, at=10.0)
        assert quota.can_download(-1004)


class TestProxiedDestinations:
    def test_socks_destination_is_checked(self):
        import bot.services.downloader  # noqa: F401  (installs the guard)
        from yt_dlp.socks import ProxyType, sockssocket

        from bot.utils.deadline import PrivateAddressRefused, public_only

        s = sockssocket()
        s.setproxy(ProxyType.SOCKS5, "127.0.0.1", 40000)
        try:
            with public_only({("127.0.0.1", 40000)}), pytest.raises(PrivateAddressRefused):
                s.connect(("169.254.169.254", 80))
        finally:
            s.close()


class TestSocksDestinationCheck:
    def test_unresolvable_name_fails_closed(self, monkeypatch):
        import socket

        from bot.utils.deadline import PrivateAddressRefused, check_destination, public_only

        def nope(*a, **k):
            raise socket.gaierror("no")

        monkeypatch.setattr(socket, "getaddrinfo", nope)
        with public_only({("127.0.0.1", 40000)}), pytest.raises(PrivateAddressRefused):
            check_destination(("rebind.example", 443))

    def test_checked_ip_is_what_the_proxy_gets(self, monkeypatch):
        import socket

        from bot.utils.deadline import check_destination, public_only

        monkeypatch.setattr(socket, "getaddrinfo",
                            lambda *a, **k: [(2, 1, 6, "", ("93.184.215.14", 443))])
        with public_only({("127.0.0.1", 40000)}):
            assert check_destination(("example.com", 443)) == ("93.184.215.14", 443)
        assert check_destination(("example.com", 443)) == ("example.com", 443), "unguarded: as is"
