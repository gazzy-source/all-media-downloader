# Security Policy

## Supported versions

| Version | Supported |
|---------|-----------|
| `main` (latest) | ✅ |
| Older tags | Best-effort only |

## Reporting a vulnerability

**Do not open a public GitHub issue for security problems.**

Please report privately:

1. Open a **GitHub Security Advisory** on this repository, or  
2. Email the maintainer listed in the repo profile / `Gazzy Labs` contact

Include:

- Affected version / commit
- Steps to reproduce
- Impact (token leak, path traversal, RCE, DoS, etc.)
- Any suggested fix

You should receive an acknowledgement within a few days when possible.

## Hard rules for operators

| Never commit | Why |
|--------------|-----|
| `.env` | Contains `BOT_TOKEN` |
| `cookies.txt` | Session hijacking risk |
| `data/history.sqlite3` | User privacy |
| Real tokens in issues/PRs | Instant bot takeover |

If a token leaks:

1. Revoke it in [@BotFather](https://t.me/BotFather) immediately  
2. Generate a new token  
3. Update `.env` and restart  

## Safe defaults

- Rate limiting per user  
- Single-instance lock (avoids split-brain polling)  
- Temp file cleanup  
- No token logging  

## Private-network access (SSRF): residual risk

Links are checked before download, and every yt-dlp connection made from Python (including HLS/DASH fragment threads and the SOCKS destination) must reach a public address. Two paths are only partly covered in-process:

- **libcurl** (impersonated requests for non-YouTube hosts) resolves, connects and follows redirects itself. The bot refuses a response whose connected address is private, but the request has already been sent by then. Behind the WARP proxy the connected address is the proxy itself.
- **ffmpeg** opens its own connections.

The host egress firewall (`deploy/mediabot-egress.sh`, see `docs/OPERATIONS.md`) is therefore a **required** control: without it, a crafted link can make the bot fetch from loopback, the Docker bridge, the cloud metadata address or private networks. Docker Compose deployments get no equivalent.

Other operator notes:

- The operator's cookie jar is a fallback for content that needs a login. Only `private`, `premium_only` and `subscriber_only` items are refused, so content the operator's account can see (for example accounts it follows) can be fetched by any user. Leave `COOKIES_FILE` unset if that is unacceptable.
- CI actions and the Docker base image are referenced by tag, not digest; CI has read-only permissions and no secrets.
- `scripts/update_ytdlp.sh` installs the newest yt-dlp weekly (tests must pass first). A compromised release would run as the bot user within a week.

## Scope notes

This bot downloads **public** (or cookie-authenticated) media via [yt-dlp](https://github.com/yt-dlp/yt-dlp). Operators are responsible for:

- Compliance with Telegram Bot API rules  
- Site Terms of Service and copyright law in their jurisdiction  
- Not using the bot for unauthorized access to private content  
