# Binance Pay (personal Pay ID) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Let buyers pay for download packs in USDT by Binance Pay transfer to the owner's personal Pay ID, credited automatically by polling the owner's Pay history.

**Architecture:** A pure service module (`bot/services/binance_pay.py`) owns orders, matching and the Binance HTTP call, storing its tables in the existing quota SQLite file and crediting through `quota.add_pack`. A handler module (`bot/handlers/binance.py`) owns the button, the repeating poll job and `/binanceok`. `premium.py` only gains buttons, texts and a refund branch.

**Tech Stack:** Python 3.13, python-telegram-bot 21.10 (job-queue), stdlib `urllib`/`hmac`/`sqlite3`/`decimal` — no new dependencies.

**Spec:** `docs/superpowers/specs/2026-11-29-binance-pay-design.md`

## Global Constraints

- Feature enabled only when `BINANCE_PAY_ID`, `BINANCE_API_KEY`, `BINANCE_API_SECRET` are all non-empty; otherwise no button, no job, no HTTP.
- `BINANCE_PACKS` default `"100:1,10000:50"` (downloads:USDT); only packs whose download count is also in `quota.PACKS` are offered.
- Money as integers in 1e-8 units (`UNITS = 10**8`); never floats.
- Suffix 0.0001–0.0499 USDT (`randint(1, 499) * 10_000` units; widened from 0.0099 after review), unique among USDT orders still inside the late grace.
- Order TTL `BINANCE_ORDER_TTL_MIN` default 20; late grace 24 h; poll `BINANCE_POLL_SECONDS` default 45, floor 30.
- Endpoint `GET https://api.binance.com/sapi/v1/pay/transactions`, params `startTime,endTime,limit=100,recvWindow=10000,timestamp`, HMAC-SHA256 hex `signature`, header `X-MBX-APIKEY`.
- Only `orderType == "C2C"` with amount > 0 counts. Charge id `binance:<transactionId>`, `stars=0`.
- No secrets or the Pay ID in the repo; `.env.example` gets empty keys.
- Blocking I/O (HTTP, SQLite) never on the event loop: `asyncio.to_thread`.
- Buyer-facing copy for the order message (exact):
  `"💳 <b>Pay with Binance</b>\n\nSend <b>exactly</b> <code>{amount}</code> USDT to Binance Pay ID <code>{pay_id}</code>.\n\nValid for {ttl} minutes. Downloads are added automatically within about a minute.\n<i>Any other amount needs a manual check by the owner.</i>"`

## Review Focus

1. Buyer sends the right amount twice (double tap / two transfers) → first credits, second goes to review, never two credits for one order.
2. Bot restarts mid-order → cursor and pending orders survive in SQLite; the next poll still credits.
3. Binance returns an error, HTTP 4xx (IP not whitelisted, geo-block) or malformed JSON → logged, no crash, cursor not advanced, admins told once per hour at most.
4. Buyer taps Binance twice → the first order is replaced (status `replaced`), only the new amount is valid.
5. Amount strings with fewer/more decimals (`"1.0037"`, `"1.00370000"`) → equal units.

Each is pinned by a test in the owning task below.

---

### Task 1: Config, money and order creation

**Files:**
- Modify: `bot/config.py` (after `FREE_CHATS_PER_USER`)
- Create: `bot/services/binance_pay.py`
- Modify: `.env.example`
- Test: `tests/test_binance_pay.py`

**Interfaces:**
- Produces (config): `BINANCE_PAY_ID: str`, `BINANCE_API_KEY: str`, `BINANCE_API_SECRET: str`, `BINANCE_PACKS: tuple[tuple[int, int], ...]` (downloads, USDT units), `BINANCE_ORDER_TTL_MIN: int`, `BINANCE_POLL_SECONDS: int` (≥30), `parse_usdt_packs(raw: str | None) -> tuple[tuple[int, int], ...]`.
- Produces (service): `to_units(s: str) -> int`, `fmt_units(u: int) -> str` (trailing zeros stripped, at least 4 decimals kept: `"1.0037"`, `"1.0000"`), `enabled() -> bool`, `offers() -> tuple[tuple[int, int], ...]`, `create_order(user: int, downloads: int, now: float | None = None) -> dict` (keys `id, user, downloads, units, status, created, expires`), `pending_count(now: float | None = None) -> int`, `_reset_for_tests(path: Path, *, packs=((100, 10**8),), pay_id="test-pay-id", key="k", secret="s") -> None`.
- Tables (in `quota._PATH`, own `executescript`): `binance_orders(id TEXT PK, user INTEGER, downloads INTEGER, units INTEGER, status TEXT, created REAL, expires REAL, tx TEXT)` with `status ∈ pending|paid|expired|replaced|review`; `binance_payments(transaction_id TEXT PK, units INTEGER, currency TEXT, tx_time REAL, payer TEXT, outcome TEXT, order_id TEXT, raw TEXT)`; `binance_kv(k TEXT PK, v TEXT)`.

- [ ] **Step 1: Write the failing tests**

```python
def test_units_are_exact():
    assert bp.to_units("1.0037") == bp.to_units("1.00370000") == 100_370_000
    assert bp.fmt_units(100_370_000) == "1.0037"
    with pytest.raises(ValueError): bp.to_units("1e3")

def test_parse_usdt_packs():
    assert config.parse_usdt_packs("100:1,10000:50,bad,5:0") == ((100, 10**8), (10000, 50 * 10**8))

def test_only_packs_also_sold_for_stars(): ...  # quota.PACKS=((100,100),); BINANCE packs 100 and 500 → offers() == ((100, 10**8),)
def test_disabled_without_keys(): ...           # key="" → enabled() is False, offers() == ()
def test_amounts_unique_over_50_orders():       # 50 users, same pack → 50 distinct units, all in (1e8, 1e8+4_990_000]
def test_second_tap_replaces_first():           # same user twice → first row status 'replaced', pending_count()==1
def test_orders_survive_restart(tmp_path):      # create, _reset_for_tests(same path) → pending_count()==1
def test_expired_orders_free_their_amount():    # create at now=0, then pending_count(now=21*60) == 0
```

- [ ] **Step 2: Run** `.venv/Scripts/python -m pytest tests/test_binance_pay.py -q` — Expected: FAIL (module missing).
- [ ] **Step 3: Implement** config parsing (reuse `parse_packs` style; USDT via `to_units`, skip ≤0) and the service functions above. `create_order` runs in one SQLite transaction: expire stale pending, mark the user's pending order `replaced`, pick a free suffix (200 tries, else `RuntimeError("busy")`). Order id = `secrets.token_hex(8)`. Add empty `BINANCE_*` lines with a comment to `.env.example`.
- [ ] **Step 4: Run** the same command — Expected: PASS.
- [ ] **Step 5: Commit** `feat(binance): config, money and orders`.

### Task 2: Matching and polling

**Files:**
- Modify: `bot/services/binance_pay.py`
- Test: `tests/test_binance_pay.py`

**Interfaces:**
- Consumes: Task 1; `quota.add_pack(account, payer, *, charge_id, stars, downloads)` (idempotent per charge id, raises `quota.NotSaved`).
- Produces: `fetch_transactions(start_ms: int, end_ms: int) -> list[dict]` (raises `BinanceError` on non-2xx, `success is False`, or bad JSON); `poll_once(fetch=fetch_transactions, now: float | None = None) -> list[dict]` returning events `{"kind": "paid"|"review", "user": int|None, "downloads": int|None, "order_id": str|None, "tx": str, "amount": str, "reason": str}`; `needs_poll(now: float | None = None) -> bool` (any pending, or any order expired < 24 h ago and unpaid); `credit_manually(tx: str, user: int, downloads: int) -> dict` (quota status; raises `KeyError` if tx unknown, `ValueError` if already credited); `class BinanceError(Exception)`.

- [ ] **Step 1: Write the failing tests** (fake `fetch` returns canned rows `{"orderType":"C2C","transactionId":"t1","transactionTime":ms,"amount":"1.0037","currency":"USDT","payerInfo":{"binanceId":"9"}}`)

```python
def test_exact_payment_credits():          # event kind 'paid'; quota.status(user)['bought'] == 100
def test_same_tx_twice_credits_once():     # poll_once twice with same row → bought == 100, second returns []
def test_second_transfer_same_amount_goes_to_review():  # t1 then t2 same amount → t2 event 'review', bought == 100
def test_ignores_outgoing_and_non_c2c():   # amount "-1.0037" and orderType "PAY" → no events, no payment rows
def test_wrong_amount_goes_to_review():    # "1.0000" → 'review', reason 'unmatched'
def test_late_payment_goes_to_review():    # tx time after expires, within 24h → 'review', reason 'late', not credited
def test_full_page_is_bisected():          # fetch returns 100 rows for wide windows, fewer for narrow → every row seen once
def test_binance_error_keeps_cursor():     # fetch raises BinanceError → raises out of poll_once, binance_kv cursor unchanged
def test_restart_mid_order_still_credits(tmp_path):  # create, reset same path, poll → 'paid'
def test_credit_manually():                 # review tx credited for user 7 → bought +100; again → ValueError
def test_signature(monkeypatch):           # patch urlopen; query has signature == hmac_sha256(secret, qs-before-signature); header X-MBX-APIKEY == key
```

- [ ] **Step 2: Run** `.venv/Scripts/python -m pytest tests/test_binance_pay.py -q` — Expected: new tests FAIL.
- [ ] **Step 3: Implement.** Cursor key `cursor_ms` (default now − 24 h); window `max(cursor − 5 min, now − 85 d)`..now; bisect when 100 rows (stop at < 1 s span). Per row, in order: skip if `transaction_id` already in `binance_payments`; match pending/expired order by `units` and `created ≤ tx_time ≤ expires + 24h`; on in-window match call `quota.add_pack(user, user, charge_id=f"binance:{tx}", stars=0, downloads=...)` **before** inserting the payment row and setting the order `paid` (crash between them re-credits idempotently on the overlap re-scan); late/unmatched/order-already-paid → payment `outcome='review'`, order (if any) `review`. Advance cursor to the newest tx time only after all rows are stored. `fetch_transactions` uses `urllib.request` with 15 s timeout; currency compared upper-case, only `"USDT"`.
- [ ] **Step 4: Run** — Expected: PASS.
- [ ] **Step 5: Commit** `feat(binance): match Pay history to orders`.

### Task 3: Bot wiring — buttons, job, admin commands, refund, texts

**Files:**
- Create: `bot/handlers/binance.py`
- Modify: `bot/handlers/premium.py` (`quota_text`, `_packs_markup`, `cmd_refund`, `cmd_paysupport` text)
- Modify: `bot/handlers/download.py:1023-1032` (route `bnb:` prefix to `binance.handle_callback`)
- Modify: `bot/main.py` (register `/binanceok`, repeating job)
- Modify: `docs/OPERATIONS.md` (setup + go-live checklist from the spec)
- Test: `tests/test_binance_handlers.py`

**Interfaces:**
- Consumes: Tasks 1–2.
- Produces: `handle_callback(update, context)` for `bnb:<downloads>`; `poll_job(context)` (job-queue callback); `cmd_binanceok(update, context)` — admin only, `/binanceok <transactionId> <user id> [downloads]` (downloads defaults to the matched order's, else the pack the amount covers, else the count is required).

- [ ] **Step 1: Write the failing tests** (use the fakes style of `tests/test_ship_fixes.py`)

```python
async def test_button_sends_exact_amount():      # private chat, bnb:100 → reply text contains "exactly", the Pay ID and fmt_units(order units)
async def test_button_refused_in_groups():        # group chat → no order created, reply points to the private chat
async def test_markup_has_binance_only_when_enabled():  # disabled → no "bnb:" buttons; enabled → one per offer, label "💳 {n} downloads — {usdt} USDT"
async def test_poll_job_skips_when_idle():        # needs_poll False → fetch never called
async def test_poll_job_notifies_buyer_and_admins():  # 'paid' → buyer gets "✅", admins get a line; 'review' → only admins get tx, amount, reason and the /binanceok hint
async def test_poll_job_error_alerts_at_most_hourly():  # BinanceError twice within an hour → one admin message
async def test_refund_of_binance_charge_does_not_call_stars():  # last charge id "binance:t1" → refund_star_payment not called, mark_refunded called, reply tells admin to send the USDT back manually
async def test_binanceok_admin_only():            # non-admin → silent; admin → credit_manually called, reply confirms
```

- [ ] **Step 2: Run** `.venv/Scripts/python -m pytest tests/test_binance_handlers.py -q` — Expected: FAIL.
- [ ] **Step 3: Implement.** Order message uses the exact copy from Global Constraints, `ParseMode.HTML`. `poll_job` runs `needs_poll`/`poll_once` via `asyncio.to_thread`, guarded by a module-level `asyncio.Lock` (skip if held). In `main.py`, inside `if app.job_queue:` add `run_repeating(binance.poll_job, interval=BINANCE_POLL_SECONDS, first=BINANCE_POLL_SECONDS)` only when `binance_pay.enabled()`; register `command("binanceok", binance.cmd_binanceok)`. `quota_text` adds one line "💳 Or pay in USDT with Binance Pay." when enabled; `/paysupport` text mentions Binance payments are refunded manually by the owner.
- [ ] **Step 4: Run** focused tests, then the full suite `.venv/Scripts/python -m pytest -q` — Expected: all PASS.
- [ ] **Step 5: Commit** `feat(binance): Pay buttons, polling job, /binanceok, manual refunds`.
