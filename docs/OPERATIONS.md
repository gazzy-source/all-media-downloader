# Production operations

This is a concise runbook for the current v1 deployment. Production topology and resource values were verified on 2026-10-03 UTC; check the VM before relying on them later. Never put credentials, tokens, cookies, private addresses or keys in repository documentation.

## Topology

- Oracle Cloud free-tier VM; the bot runs directly under `all-media-downloader.service` as `mediabot` from `/opt/all-media-downloader`.
- Kuma and the bgutil token provider run as Docker side services. Kuma checks the host-side health endpoint on the Docker bridge.
- WARP runs as a host service when configured; only selected outbound requests use it.
- Persistent application state is under `data/`; active downloads use `temp/`. SQLite history is in WAL mode. Preserve these directories across code updates and rollbacks.
- systemd/cgroups constrain the bot: 480 MiB `MemoryHigh`, 600 MiB `MemoryMax`, 1.8 CPU quota, 128 tasks and a 60-second stop timeout in the verified snapshot.

- Dependencies and priority: `deploy/systemd/all-media-downloader.service.d/10-deps-priority.conf`. The bot wants and starts after Docker and WARP, starts the `bgutil-provider` container if it was stopped, and has `CPUWeight=200`, `IOWeight=200` and `MemoryLow=160M` over the default-weight units.
- Other tenants: the all-in-one-translator bot (Docker, its own bridge network) shares nothing with this bot except CPU, memory and dockerd. It does not use WARP, the PO-token provider or the health endpoint (verified 2026-11-30). Don't make the bot depend on it, or the reverse.
- Docker for the bot itself was rejected (2026-11-30). The egress firewall matches the bot's uid, WARP and the PO-token provider are host-local, and the VM has 952 MB of RAM. A container would add overhead and weaken the firewall without speeding anything up. The bottleneck is the hypervisor's CPU steal (about 80% measured during a busy spell), not packaging.
- Health: green (200) only when the bot is up, polling, its dependencies answer, YouTube warm-ups pass, and it runs the commit checked out on disk. After a `git pull` without a restart, the endpoint reports `restart_pending` (503) until the bot is restarted. That holds for **every** pull that moves HEAD, a docs-only one included, and for the pull → pytest → restart window of each deploy: expect Kuma to go red for that window (and to stay red if the tests fail and the bot is not restarted). `bot-health.service` is a separate long-running process, so it runs the health code it started with: restart it once whenever `scripts/bot_health_server.py` or `bot/utils/version.py` changes (the first time: the deploy that introduced `restart_pending`).

Useful service names: `all-media-downloader.service`, `bot-health.service`, `warp-svc`. Kuma and bgutil are Docker containers. Inspect actual unit/container names and configuration before operating; never infer them from an old shell session.

## Deploy/update

Use the repository's normal reviewed Git update process and deploy an exact known commit. The production service checkout is `/opt/all-media-downloader`.

1. Review the code/config diff and release notes. Run focused tests, then the full suite locally. Keep a known-good commit available for rollback.
2. On the VM, inspect current service health, recent logs, heartbeat age, active work/interruption markers and disk headroom before restarting. Do not discard active job data as part of an update.
3. Fetch and fast-forward the production checkout to the reviewed commit (`git pull --ff-only`, as the checkout's owner). Install dependencies only when the dependency files changed, following the existing virtual environment procedure. From here until step 4, health reports `restart_pending`.
4. Run the suite on the VM (`.venv/bin/python -m pytest -q -m "not canary"`; a failing `canary` test only means a site fix can be dropped). Then restart the bot, and `bot-health` too when the health server or `bot/utils/version.py` changed:

   ```bash
   sudo systemctl restart all-media-downloader.service
   sudo systemctl restart bot-health.service   # only when the health code changed
   ```

5. Verify the service is active, a fresh heartbeat is being written, polling/updates resume, the health endpoint returns 200, Kuma reports healthy, and the journal has no new startup errors. Exercise one representative safe request when the change affects request handling.

Do not restart Docker, WARP, Kuma, networking, or unrelated VM services to deploy a bot-only change. If a side service is the actual fault, inspect its dependents and current state before acting.

## Site status and fixes (checked 2026-11-30)

Checked from the VPS and, as a control, from a home connection with the same yt-dlp (2026.11.23; the 2026.11.24 pre-release behaves the same):

- **Work:** YouTube, Instagram, X/Twitter, Facebook, Pinterest, SoundCloud, Dailymotion, Twitch clips, Bilibili, Streamable, Imgur.
- **Vimeo:** the web client demands a login for anonymous requests, from home too. The embedded player (`player.vimeo.com/video/<id>`) still lists formats, but an actual download fails with "This format is DRM protected", from home too, with plain yt-dlp. Routing links there would only move the failure from reading the link to downloading it, so it's listed as unavailable, and users are told the video is DRM-protected. The bot does not circumvent DRM.
- **Tumblr:** two causes. yt-dlp fetches `<blog>.tumblr.com/post/<id>`, which now returns 403 for everyone, so `bot/utils/site_fixes.py` fetches `www.tumblr.com/<blog>/<id>` instead. Tumblr also blocks the VM's own IP (403 directly, 200 through WARP), so `tumblr.com` belongs in `PROXY_HOSTS`.
- **Snapchat:** Spotlight pages moved to Next.js's app router, so yt-dlp finds no `__NEXT_DATA__`. `site_fixes.install_snapchat_fix` falls back to the page's schema.org `VideoObject`, whose `contentUrl` is the public mp4. No login needed: 3/3 live posts, download 2.6 s from the VPS.
- **Reddit:** "Account authentication is required" from home and from the VPS, on every route. The post JSON and the official embed widget (`embed.reddit.com`) answer 403. oEmbed works but carries no media. The remaining legitimate routes are a logged-in cookie or Reddit's official Data API with a registered app (whose terms restrict commercial use). Getting past Reddit's JavaScript bot challenge by spoofing a browser is not one of them.
- **TikTok:** every page from India answers with India's 2020 ban notice (the VM, its WARP exit in Mumbai and the owner's home). On the owner's decision (2026-11-30), pages of `REGION_PROXY_HOSTS` (default `tiktok.com`) go through the proxies in `REGION_PROXIES_FILE` (default `data/region_proxies.txt`; Webshare `host:port:user:pass` lines or URLs; mode 600, owner `mediabot`, never in git). The media itself downloads **directly**, because TikTok's CDN serves India (measured 206 `video/mp4`), so a proxy only carries the page request, about 0.2 MB. That matters because Webshare's free plan is 10 shared datacenter proxies and 1 GB/month, and the proxies stop when it is used up. Proxies rotate. Only a proxy fault (proxy/407/tunnel/refused/reset/timeout/SOCKS errors, or a proxy exiting in India) benches a proxy, for 10 minutes. A post that TikTok blocks in one country ("Your IP address is blocked from accessing this post") is retried through the rest of the pool without benching any; a deleted, private or unsupported post fails at once; other failures try up to 4 proxies. The walk stops within the analysis time cap. The video file is never fetched through a region proxy: if the extraction's CDN URL can't be downloaded directly, the bot extracts once more and otherwise fails the job. Verified on the VPS: reading a link takes 4–9 s, a direct video download 3 s. Watch usage on the Webshare dashboard. Once these proxies are in place, set `PLATFORMS_UNAVAILABLE=Reddit,Rumble` so `/platforms` lists TikTok as available.
- **Threads:** yt-dlp has no extractor. Post pages are a JavaScript shell with no media for anonymous visitors, and Meta's oEmbed returns an embed snippet only.

Each fix in `site_fixes.py` has a canary test that fails once yt-dlp changes the code it works around, so the fix can be dropped.

## Egress firewall (required)

The bot's private-address guard (`bot/utils/deadline.py`) checks Python socket connects only, including yt-dlp's fragment workers. libcurl (impersonated requests for every non-YouTube host), ffmpeg and DNS rebinding go around it, so the host firewall is the control that actually keeps a crafted link away from loopback, the Docker bridge, the cloud metadata address and the tailnet. **Do not run the bot without it.** Docker Compose deployments get no equivalent.

- `deploy/mediabot-egress.sh` builds an owner-matched `MEDIABOT_EGRESS` chain for the bot user (`BOT_USER`, default `mediabot`).
  - It first returns `ESTABLISHED,RELATED` traffic, then allows DNS to `127.0.0.53`/`127.0.0.54` (UDP and TCP 53) and the host-local endpoints in `ALLOW_LOCAL`. The default is WARP SOCKS `127.0.0.1:40000` and the PO-token provider `127.0.0.1:4416`; IPv6 entries are written `[::1]:4416`. A malformed entry stops the script before any rule changes.
  - IPv4 rejects: `127/8`, `10/8`, `172.16/12`, `192.168/16`, `169.254/16`, `100.64/10`, `0/8`, `192.0.0/24`, `198.18/15`, `224/4`, `240/4`, broadcast and the host's own addresses. IPv6 rejects: `::1`, `fc00::/7`, `fe80::/10`, multicast, IPv4-mapped, `64:ff9b::/96`, `64:ff9b:1::/48` and the host's own addresses.
  - A re-run builds the rules in `MEDIABOT_EGRESS_NEW` and swaps it in, so the live chain is never empty. If building fails, the previous chain stays in force; on a first install the bot user is rejected outright until the script succeeds.
- `deploy/systemd/mediabot-egress.service` runs it at boot, before the bot. It has no `Requires=`: if it fails, the bot still starts (without the backstop). Check `systemctl status mediabot-egress` after a reboot.
- The SOCKS guard hands the proxy a checked IP literal, IPv6 first (`PROXY_IP_FAMILY=auto`). Through WARP that picks the exit family. On 2026-11-29 YouTube walled WARP's IPv4 exit for every cookieless client (0/3) while the IPv6 exit passed (4/4, 2.6–4.6 s). This VPS has no IPv6 of its own, so without the preference the OS chose IPv4 and every YouTube link failed. If WARP answers a connect to an IPv6 address with "unreachable" or a general failure (its IPv6 exit down; a refused or hung proxy port does not count), the bot uses IPv4 for 10 minutes by itself and logs one warning, `SOCKS connect over IPv6 failed (...)`; a SOCKS4 proxy always gets IPv4. If YouTube walls the IPv6 exit instead (connects work, extraction is refused), try `PROXY_IP_FAMILY=4` before anything else. Check which exit a family uses: `curl -s -6 --socks5-hostname 127.0.0.1:40000 https://www.cloudflare.com/cdn-cgi/trace` (and `-4 --socks5`).
- The bot logs one startup line, `network guards: socks=on curl=on fragments=on ffmpeg=on`. An `off` means a yt-dlp/curl_cffi update changed what that in-process guard patches; the firewall is then the only control for that path.
- The VM's live chain predates this copy. It has the same allow list and inward ranges (including `224/4`), but not the `ESTABLISHED,RELATED` return, the host-local, `192.0.0/24`, `198.18/15`, `240/4`, broadcast, IPv6 multicast, IPv4-mapped and NAT64 rejects, or the swap-in rebuild. The repository version has not been applied on the VM yet. To apply it:

  ```bash
  # 1. Compare what is live with what the script would build (dry-run on a copy first if unsure)
  sudo iptables -S MEDIABOT_EGRESS; sudo ip6tables -S MEDIABOT_EGRESS
  diff <(sudo cat /usr/local/sbin/mediabot-egress) deploy/mediabot-egress.sh
  # 2. Install and run
  sudo install -m 755 deploy/mediabot-egress.sh /usr/local/sbin/mediabot-egress
  sudo install -m 644 deploy/systemd/mediabot-egress.service /etc/systemd/system/
  sudo systemctl daemon-reload && sudo systemctl enable mediabot-egress && sudo systemctl restart mediabot-egress
  sudo iptables -S MEDIABOT_EGRESS; sudo ip6tables -S MEDIABOT_EGRESS
  ```

  Then check that the bot still reaches Telegram, WARP and the PO-token provider, and that `sudo -u mediabot curl -m 5 http://169.254.169.254/` is refused.
- To undo, for IPv4 and IPv6 alike: `sudo iptables -D OUTPUT -m owner --uid-owner $(id -u mediabot) -j MEDIABOT_EGRESS` (and `ip6tables`), then `-F` and `-X` the chain; reinstall the previous `/usr/local/sbin/mediabot-egress` if you want the old rules back.
- Residual risk: with `PROXY` set, libcurl connects only to the WARP SOCKS port, which the chain allows, so the chain never sees the real destination. Whether `warp-svc` will connect to private targets has not been verified. The in-process checks cover Python sockets (including the SOCKS destination) and refuse a curl response whose connected address is private. With a direct connection, though, the request has already been sent by the time that check runs.

## WARP memory guard

**[M] 2026-11-21:** `warp-svc` 2026.7.1377.0 grew to about 690 MB (260 MB RSS + 433 MB swap) after 8.5 days. On the 952 MB VM this caused swap thrash: swap-in of 5–8 MB/s, 54–70% CPU steal, a late heartbeat, and inline answers that expired ("Query is too old", with the picker spinning). Restarting WARP freed about 450 MB of swap and load fell from 9.5 to 1.0. **[E]** It grows about 70–80 MB/day; that figure comes from two data points only.

`scripts/warp_memory_guard.sh` runs every 10 minutes (`warp-memory-guard.timer`) and logs one line per run. Above 300 MB (RSS + swap) it restarts WARP when the bot's heartbeat `busy` count is 0 (no queued, running or uploading download, inline job or link being read; an older heartbeat without `busy` falls back to the queue numbers). Above 450 MB it waits up to 10 minutes for the bot to go idle, then restarts anyway. It restarts at most once an hour and checks the proxy afterwards. As a backstop, `deploy/warp-svc-memory.conf` caps the WARP cgroup at 450M RAM + 150M swap, so a sudden runaway kills only WARP, which `Restart=always` brings back.

```bash
# install / update (run from the checkout)
sudo install -m 0644 deploy/warp-memory-guard.service deploy/warp-memory-guard.timer /etc/systemd/system/
sudo install -D -m 0644 deploy/warp-svc-memory.conf /etc/systemd/system/warp-svc.service.d/memory.conf
sudo systemctl daemon-reload && sudo systemctl enable --now warp-memory-guard.timer
# observe growth and actions
journalctl -t warp-guard --since -2d --no-pager
sudo DRY_RUN=1 /opt/all-media-downloader/scripts/warp_memory_guard.sh
# remove
sudo systemctl disable --now warp-memory-guard.timer && sudo rm /etc/systemd/system/warp-svc.service.d/memory.conf && sudo systemctl daemon-reload
```

WARP also logs at DEBUG level, and the journal has no size cap; it was 3.9 GB on 2026-11-21. Capping it would delete old telemetry, so get explicit approval before changing journald retention.

## VM tuning (2026-11-21)

- **WARP log filter:** `deploy/warp-svc-logfilter.conf` → `/etc/systemd/system/warp-svc.service.d/loglevel.conf`. **[M]** WARP ignores `RUST_LOG`, so journald drops its DEBUG lines (`LogFilterPatterns`; the level tag is ANSI-coloured), plus routine tunnel-stats and netlink-neighbour lines. Warnings, errors and other INFO lines are kept. Takes effect on the next WARP restart.
- **needrestart:** `deploy/needrestart-mediabot.conf` → `/etc/needrestart/conf.d/50-mediabot.conf`. **[M]** Unattended upgrades restarted the bot on Oct 24 and Nov 13 without waiting for idle; on Nov 13 it overran the 60 s stop timeout and was killed. The bot is now excluded, because `ytdlp-update.timer` restarts it weekly once idle, which also picks up library updates.
- **zswap:** `deploy/zswap.service` (enabled) turns on zswap with lz4 and a 20% pool. **[M]** The boot volume is slow: the first PO-token mint after idle took 9.0 s versus 0.19 s warm, because the provider was swapped out. Check with `sudo grep -r . /sys/kernel/debug/zswap/`; remove with `sudo systemctl disable --now zswap.service`.
- **Journal cap:** `deploy/journald-size.conf` → `/etc/systemd/journald.conf.d/50-size.conf` (500M, keep 2G free). On 2026-11-21 the journal was trimmed from 3.8 GB to 0.5 GB after archiving the bot's own logs, including 1,920 YT_EVENT records from 2026-07-13 onwards, to `/var/log/mediabot-archive/bot-journal-until-20261121.txt.gz`.
- **Kernel:** rebooted into 7.0.0-1016-oracle on 2026-11-21. Everything came back unaided: the bot, WARP (with limits and filters), the egress chain, zswap, the guard timer, the Docker containers and the Funnel. Snapshots of what was running before the reboot are in `/var/log/mediabot-archive/pre-reboot-*.txt`.

## Download allowance and Stars packs

- Every user gets `FREE_DOWNLOADS` (100) lifetime downloads, counted together across DMs, inline and groups. After that they buy packs (`DOWNLOAD_PACKS`, default 100⭐ = 100 and 10000⭐ = 10000) through `/premium` or `/buy`.
- Channels are free, capped at `CHAT_DAILY_DOWNLOADS` (10) a day, which resets at 00:00 UTC. The same applies to a group's anonymous admins, who post as the group. Chats buy nothing. (A lifetime allowance per chat was a loophole, since making a new channel costs nothing.) Only the first `FREE_CHATS_PER_USER` (3) chats of the person who added the bot are free. A chat the bot was removed from keeps holding that person's slot for `FREE_CHAT_RELEASE_DAYS` (7) days after the removal, so removing the bot and creating the next channel does not give a fresh daily allowance.
- The allowance check counts the account's downloads already in progress, so pasting many links at once can't run past the limit.
- Owner commands (`ADMIN_IDS` only):
  - `/approvefree <id>` makes an account lifetime free and stops counting it; for a chat, it also lifts the daily cap. The id may be a user or a negative channel/group id, or you can reply to the person's message instead. With no argument, it lists the approved ids (in a private chat only).
  - `/revokefree <id>` puts the account back on its allowance.
  - `/refund <payer id>` refunds the payer's latest pack and takes those downloads back.
- The ledger is `data/quota.sqlite3`. It is never evicted, so back it up together with `data/`. To inspect it (read-only):
  `sudo -u mediabot python3 -c "import sqlite3; c=sqlite3.connect('file:/opt/all-media-downloader/data/quota.sqlite3?mode=ro', uri=True); print(c.execute('select * from accounts order by used desc limit 20').fetchall()); print(c.execute('select account_id,payer_id,stars,downloads,refunded,datetime(ts,\"unixepoch\") from charges').fetchall())"`
- `PAYWALL_ENABLED=0` keeps counting but blocks nobody, as an emergency switch.

## Binance Pay

An optional second way to buy packs: the buyer sends an exact USDT amount (a unique 0.0001-0.0499 suffix identifies the order; 499 amounts per pack, each held while its order is open plus the 24 h late grace) to the owner's personal Binance Pay ID; the bot polls the Pay history and credits the pack. Enabled only when all three required variables are set; otherwise there is no button, no job and no HTTP.

- Required env: `BINANCE_PAY_ID`, `BINANCE_API_KEY`, `BINANCE_API_SECRET`. Optional: `BINANCE_PACKS` (`downloads:usdt,...`, only packs also sold for Stars), `BINANCE_ORDER_TTL_MIN` (default 20), `BINANCE_POLL_SECONDS` (default 45, minimum 30).
- Create a **read-only** API key (no trading, no withdrawals) restricted to the VPS egress IP whitelist. Keep key and secret only in the service environment file, never in the repo.
- Before go-live, make one small real transfer from another Binance account and confirm the pack is credited and the admin DM arrives.
- Polling runs only while an order could still be paid and relies on a 5-minute re-scan overlap, so a restart or short outage does not lose payments (crediting is idempotent per transaction).
- Payments that cannot be matched safely (wrong amount, late, duplicate, non-USDT) are DMed to `ADMIN_IDS` with the transaction id and reason. Credit one with `/binanceok <transactionId> <user id> [downloads]`; without a count it credits the matched order's pack, else the pack whose price the amount covers (base to base + 0.0499 USDT), else it asks for the count.
- Refunds are manual: `/refund <payer id>` takes the downloads back but never calls Telegram; send the USDT back yourself in Binance.
- On first enable only transfers made after the first poll (plus the 5-minute overlap) are seen; the owner's unrelated past personal transfers are not replayed. After an idle spell polling resumes from the oldest still-payable order, not the old cursor. If every amount of a pack is reserved, buyers are told to try again and admins get one alert per hour per pack. Each user may hold 5 orders per 24 h (tapping the same pack again returns the same amount). `/binancepending` lists payments waiting for `/binanceok`.
- Telegram asks bots selling digital goods to use Stars; offering another payment method is the owner's risk.
- Risk: receiving personal C2C payments for goods can lead Binance to freeze or review the account. Keep volumes modest and be ready to answer compliance questions.

## Useful inspection commands

```bash
sudo systemctl status all-media-downloader.service --no-pager
sudo journalctl -u all-media-downloader.service --since "30 minutes ago" --no-pager
sudo systemctl show all-media-downloader.service -p MemoryHigh -p MemoryMax -p CPUQuotaPerSecUSec -p TasksMax
docker ps
```

The health server binds `127.0.0.1` unless `HEALTH_BIND` is set; production sets it to the Docker bridge address in the `bot-health` unit (`deploy/harden_server.sh`). The health service may bind only to the Docker bridge interface, so use its configured private endpoint from a permitted host/network context rather than assuming loopback access.

For a container, use `docker logs --since 30m <container>` after identifying it with `docker ps`. Avoid dumping environment variables or config files that may contain secrets. Useful local paths include `/opt/all-media-downloader/.env`, `data/`, and `temp/`; never copy secret values into tickets or docs.

## Rollback

Prefer a reviewed revert commit and deploy it through the same process. For an urgent code-only rollback, record the current deployed SHA, deploy the last known-good revision using the established checkout procedure, restart only the bot, and run the verification steps above. Preserve `data/`, `temp/`, SQLite WAL files, audit data and the failed SHA for diagnosis. Do not force-reset shared history or delete user state as a rollback shortcut.

## Production verification checklist

- Correct reviewed commit is checked out; local modifications are understood.
- `all-media-downloader.service` is active and its restart count/logs are understood.
- Heartbeat is fresh; health endpoint and Kuma's bot monitor are healthy.
- No unexpected rise in memory-limit events, CPU throttling, PSI, swap, disk use or queue wait.
- One representative download and upload succeeds if the change touches that path.
- SQLite/data and temporary files are present and cleanup behaves as expected.
- Previous known-good revision remains deployable.

Treat cumulative counters as deltas between timestamped snapshots, not as current rates. The historical 24-hour comparison showed lower average swap/PSI/disk activity in the post-change period, but CPU steal also changed and the experiment did not establish causality. Do not infer current health from that old measurement.

## YouTube reliability events

The bot emits compact `YT_EVENT` key/value records to the existing journal. A locally generated opaque `job` ID joins metadata strategy attempts, the selected metadata winner, fair-queue wait, actual download strategy/winner, size guard, upload/cache outcome and one terminal event. `warp_reconnect` records the triggering phase/reason, elapsed time, reconnect outcome and short egress fingerprints; raw IPs are never included. Strategy events record proxy route as `warp`/`off`, PO-token presence, cookie presence, outcome/class and elapsed milliseconds. They never record URLs, titles, user IDs, cookies, token values, file IDs, proxy credentials or signed media URLs.

Warm-up media-byte probes are recorded as `phase=media_probe`; ordinary jobs distinguish successful metadata from actual download strategy and byte-transfer outcomes. There is no extra per-request probe, so `media_probe` counts describe the warm-up canary only. This avoids adding a second network request to every user job.

Export and summarize an observation window with the standard library script:

```bash
journalctl -u all-media-downloader.service --since "24 hours ago" --no-pager \
  | python scripts/youtube_reliability_report.py
```

Or pass a saved journal export as the script's positional file argument. Input is bounded to 200,000 lines by default (`--max-lines` changes the cap). The report counts only terminal events for job success/failure, uses nearest-rank p50/p95, and labels latency samples below five as insufficient. WARP first-retry correlation is available when reconnect and later strategy events share a job ID. Events without a terminal record (for example, abrupt process termination) do not count as completed jobs.

Failure class values include `bot_wall`, `media_403`, `proxy_refused`, `timeout`, `members_only`, `private`, `age_restricted`, `geo_restricted`, `cancelled`, `transport`, and `metadata_error`; upload and size-limit terminal events are `upload_error` and `size_limit`. `unknown`/`other` is preferable to asserting a diagnosis without evidence. These are operational categories, not permanent descriptions of YouTube behavior. Every report describes only its selected observation window; do not extrapolate short or low-volume samples into a permanent reliability claim.
