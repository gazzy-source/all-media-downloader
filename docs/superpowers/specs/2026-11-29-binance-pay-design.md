# Binance Pay (personal Pay ID) as a second way to buy download packs

Status: approved by the owner, 2026-11-29.

## Intent

Some buyers would rather pay in USDT from their Binance account than buy
Telegram Stars. The owner has no Binance Pay merchant account and does not
want one: buyers send a normal Binance Pay transfer to the owner's personal
Pay ID, and the bot notices it and adds the pack. Stars stays exactly as it
is. Wider aim: easy payments help the bot grow toward 100+ monthly users.

## Goals

- `/premium` offers each pack for Stars **and** for USDT via Binance Pay.
- A correct transfer is credited automatically within about a minute.
- A transfer is never credited twice; an unclear one is never credited
  automatically.
- Binance-bought packs count, stack and never expire like Stars packs
  (same `charges` ledger, same `bought` total, same queue priority).

## Non-goals

- No other payment methods (no CryptoBot / Telegram Wallet, no on-chain
  deposits, no merchant API). Owner's decision.
- No separate gateway service, HTTP API or webhook: the poller runs inside
  the bot process (single-node philosophy, AGENTS.md).
- No automatic Binance refunds (Binance has no API for that without a
  merchant account).

## Anti-goals

- Crediting downloads for a payment that did not happen, or crediting one
  payment twice.
- Leaking the API secret, or a key that can trade or withdraw.
- Noticeable load on the 2-core VPS or the event loop when nobody is paying.

## Constraints

- Binance endpoint `GET /sapi/v1/pay/transactions` (signed HMAC-SHA256,
  `X-MBX-APIKEY`, weight 3000, `limit` max 100). No note/remark field is
  documented, so orders are matched by **unique exact amount**, currency
  and time window. Poll no faster than every 30 s.
- API key: "Enable Reading" only, IP-whitelisted to the VPS, no trading or
  withdrawals. Secrets in the VPS `.env` only; the public repo holds none,
  and the Pay ID is config (`BINANCE_PAY_ID`), not code.
- Money as integers (1e-8 units), never floats.
- The bot egress firewall (MEDIABOT_EGRESS) allows public hosts; Binance
  must accept calls from the VPS IP — verified with a test before launch.
- Feature is off unless `BINANCE_PAY_ID`, `BINANCE_API_KEY` and
  `BINANCE_API_SECRET` are all set.

## Approaches considered

1. **In-bot poller (picked).** A small module in the bot polls Binance
   only while orders are pending and credits via `quota.add_pack`. Fits
   the single-process design; nothing new to run or secure.
2. Separate gateway service with HTTP API + signed webhook back to the
   bot. More moving parts, a new port and process on a 1 GB box, no gain
   for one consumer.
3. Binance merchant API / CryptoBot. Ruled out by the owner.

## Design

- **Prices** (owner approved): 100 downloads = 1 USDT, 10,000 downloads =
  50 USDT. Config `BINANCE_PACKS="100:1,10000:50"` (downloads:USDT); only
  packs also present in `DOWNLOAD_PACKS` are offered.
- **Order**: buyer taps "Pay with Binance (USDT)" on a pack (private chat
  only). Bot creates an order: base price + random suffix 0.0001–0.0099,
  unique among pending USDT orders, valid 20 minutes. Message shows the
  Pay ID and the exact amount (copyable), with a warning that any other
  amount needs manual review. One pending order per user; a new tap
  replaces it.
- **Poller**: asyncio task, wakes every 45 s **only while an order is
  pending or within the late-grace window**; the HTTP call runs off the
  event loop. Window = cursor − 5 min overlap to now; a full page of 100
  rows is bisected. Keeps `orderType == "C2C"` with positive amount.
- **Matching**: currency + exact amount + transaction time inside the
  order window → credit with charge id `binance:<transactionId>`. The
  `binance_payments` table has `transaction_id` as primary key, so a
  re-scan can never credit twice. Buyer is told "✅ downloads added".
- **Review**: a late payment (after expiry, within 24 h), an unmatched
  incoming C2C transfer, or an ambiguous match is stored and DM'd to the
  admins with its details; `/binanceok <transactionId> <user id>` credits
  it by hand. Nothing in review is auto-credited.
- **Ledger**: new tables `binance_orders`, `binance_payments`, `kv` in the
  same quota SQLite file. Binance charges sit in `charges` with
  `stars = 0` and the USDT amount recorded in `binance_payments`.
- **Refunds**: `/refund` on a Binance charge does not call Stars; it tells
  the admin to send the USDT back manually and then takes the downloads
  back (`mark_refunded`).
- **Texts**: `/premium` and `/paysupport` mention Binance Pay when it is
  enabled.

## Left to the builder

Module layout, the exact state machine names, how the poller task is
started/stopped with the application lifecycle, and test structure
(mocked Binance fetcher, temp SQLite).

## Before going live (owner)

1. Create a read-only, IP-whitelisted Binance API key; set
   `BINANCE_PAY_ID`, `BINANCE_API_KEY`, `BINANCE_API_SECRET` in the VPS
   `.env`.
2. Send one small real transfer from a second account to a test order and
   check the stored raw record (currency, amount, `payerInfo`).
3. Accept the risk: many small transfers into a personal account can
   trigger Binance AML review or a freeze.
