"""Binance Pay: config, exact money and order creation."""

from __future__ import annotations

import pytest

from bot import config
from bot.services import binance_pay as bp
from bot.services import quota

U = 10**8


@pytest.fixture(autouse=True)
def ledger(tmp_path):
    quota._reset_for_tests(tmp_path / "q.sqlite3", packs=((100, 100),))
    bp._reset_for_tests(tmp_path / "q.sqlite3")
    yield
    quota.flush()
    quota._reset_for_tests(tmp_path / "unused.sqlite3", enabled=False)
    bp._reset_for_tests(tmp_path / "unused.sqlite3")


def test_units_are_exact():
    assert bp.to_units("1.0037") == bp.to_units("1.00370000") == 100_370_000
    assert bp.fmt_units(100_370_000) == "1.0037"
    assert bp.fmt_units(U) == "1.0000"
    assert bp.fmt_units(50 * U) == "50.0000"
    assert bp.fmt_units(123_456_789) == "1.23456789"
    with pytest.raises(ValueError):
        bp.to_units("1e3")
    with pytest.raises(ValueError):
        bp.to_units("1.123456789")


def test_parse_usdt_packs():
    assert config.parse_usdt_packs("100:1,10000:50,bad,5:0") == ((100, U), (10000, 50 * U))


def test_only_packs_also_sold_for_stars(tmp_path):
    bp._reset_for_tests(tmp_path / "q.sqlite3", packs=((100, U), (500, 5 * U)))
    assert bp.offers() == ((100, U),)


def test_disabled_without_keys(tmp_path):
    bp._reset_for_tests(tmp_path / "q.sqlite3", key="")
    assert bp.enabled() is False
    assert bp.offers() == ()


def test_amounts_unique_over_50_orders():
    units = {bp.create_order(u, 100)["units"] for u in range(1, 51)}
    assert len(units) == 50
    assert all(U < x <= U + 990_000 for x in units)


def test_second_tap_replaces_first():
    a = bp.create_order(7, 100)
    b = bp.create_order(7, 100)
    assert a["id"] != b["id"]
    assert bp._order(a["id"])["status"] == "replaced"
    assert bp.pending_count() == 1


def test_orders_survive_restart(tmp_path):
    bp.create_order(7, 100)
    bp._reset_for_tests(tmp_path / "q.sqlite3")
    assert bp.pending_count() == 1


def test_expired_orders_free_their_amount():
    o = bp.create_order(7, 100, now=0)
    assert o["expires"] == 20 * 60
    assert bp.pending_count(now=21 * 60) == 0


def test_unknown_pack_rejected():
    with pytest.raises(ValueError):
        bp.create_order(7, 999)
