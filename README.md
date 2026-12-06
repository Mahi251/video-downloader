# ClipFetch on Render Free

ClipFetch is a private Telegram downloader for public, authorized YouTube videos and Shorts, Instagram Reels and TikTok videos. It uses Python, yt-dlp, FFmpeg and Deno in one Docker web service. It processes one download at a time and queues waiting requests.

## Use the bot

Send one YouTube, Instagram Reel, or TikTok link in a private chat. ClipFetch sends a 720p MP4 when it can and tries smaller versions when needed. You can save or forward the finished file with Telegram’s normal controls. Only send videos you own or have permission to download.

For optional settings, send `/quality`. You can also prefix a link with `/360`, `/1080`, or `/audio`.

## Deploy

1. Use the `main` branch of this repository. The Blueprint and Dockerfile are at the repository root.

2. In your [Render dashboard](https://dashboard.render.com/), use **New → Blueprint**, connect GitHub if needed, and select the `Mahi251/video-downloader` repository on `main`. Grant Render access to this repository. Keep the Blueprint path `render.yaml`. Review that the Blueprint proposes a single **Free** **Docker web service**, with no databases, disks, workers or scheduled jobs. Use a Hobby workspace without a payment method to prevent usage overages from being billed. [Render Free policy and limits](https://render.com/docs/free)
3. Enter your BotFather token in **TELEGRAM_BOT_TOKEN** and your approved numeric Telegram IDs, separated by commas, in **TELEGRAM_ALLOWED_IDS**. Render generates **TELEGRAM_WEBHOOK_SECRET_SEED** and supplies **PORT** and **RENDER_EXTERNAL_URL**. Deploy the Blueprint. If reusing a bot, stop any prior bot instance that manages its webhook before deployment. Use a single active deployment for this token.
4. Open the service URL with `/healthz` appended. It should return `ok` after startup. In Render logs, check for `Telegram webhook registered.` The app connects to Telegram’s hosted Bot API and sets the authenticated webhook automatically. Registration leaves pending updates intact.
5. In a private chat, send `/start` to your bot. Submit one short clip you have permission to download from each platform, and verify it arrives without extra steps. Try saving or forwarding the result. Check audio-only and higher resolutions where available. To test a cold start, wait until the service sleeps, send `/start` again and check for a reply. If the first request never arrives, open `/healthz`, wait for `ok`, then resend. Test the same link after a Render restart to verify the retry instructions.

If using **New → Web Service** instead, select the **Free** instance explicitly, choose **Docker**, set the health check path to `/healthz`, set `TELEGRAM_ALLOWED_IDS` to your approved numeric Telegram IDs, and add the token and a separate random secret of at least 32 characters as `TELEGRAM_WEBHOOK_SECRET_SEED`. For example, generate the seed on your own machine with `python -c "import secrets; print(secrets.token_urlsafe(32))"`. Enter the token and seed only in Render’s environment settings. Use one deployment method.

Set `TELEGRAM_ALLOWED_IDS=*` in Render if you want anyone who can message the bot to use it. Telegram webhooks still require the secret header, and the bot responds only in private chats. Use comma-separated IDs to limit access to a group of people.

## Free-tier behavior

- Render provides 512 MB RAM and can sleep after 15 minutes without inbound traffic. Waking takes about a minute. Telegram retries failed deliveries, but Render’s cold-start proxy behavior and Telegram’s retry window can delay or lose the first action. The health URL gives you a way to wake the bot before sending a request. [Render Free behavior](https://render.com/docs/free) · [Render free instance specs](https://render.com/pricing)
- The bot verifies Telegram’s secret header, suppresses duplicate delivery IDs in bounded process memory, and launches media work outside the webhook response. The in-memory queue and duplicate history reset on a hard restart. A graceful shutdown cancels the worker, cleans files, and tries to inform you. After a hard restart, check whether the file arrived, then resend the link if needed. One request per person can be active or waiting, with up to eight people waiting. Partially downloaded files are discarded.
- Downloads stream to temporary files. FFmpeg uses one thread per input and output, Deno’s V8 old heap is limited, and oversized files fall back to smaller versions. The app’s upload cap is 47,000,000 bytes, below Telegram’s documented 50 MB ceiling. A short clip can be converted locally when a suitable MP4 is unavailable. Recoverable failures get a limited retry. If Telegram does not confirm whether an upload arrived, check the chat before sending the link again. [Telegram Bot API](https://core.telegram.org/bots/api#sendvideo)
- Uploads to Telegram count toward Render’s outbound allowance. Render can suspend free services that generate unusually high outbound traffic. With no payment method, crossing the included bandwidth suspends the service for the rest of the month. Review the Billing and Metrics views after the first few test downloads. [Render billing FAQ](https://render.com/docs/faq) · [Render outbound policy](https://render.com/docs/free#service-initiated-traffic-threshold)
- Some platforms block data-center IPs or require sign-in. Use short authorized public samples for the first tests. The bot does not use account cookies or private content.

## Diagnose a silent bot

After the service wakes, `/healthz` returns `ok` and includes the deployed revision and the result of the app's latest startup webhook check in its response headers. `X-ClipFetch-Webhook: verified` means Telegram reported the expected URL, update types and connection limit. `X-ClipFetch-Delivery` reports whether the last check found a recent delivery error. An empty error history cannot confirm that a message reached Telegram.

Send `/start` in a private chat and check Render Logs. The logs show the bot username, whether the webhook URL and subscriptions match, the pending update count, and a sanitized delivery error code. For each update, look for `telegram_webhook_received`, followed by `telegram_authorization` and any `telegram_api_error`. A `sender_not_allowlisted` entry means the sending account is different from the configured account. A `bot_blocked` entry means Telegram rejected the outbound reply because that account blocked the bot. Logs exclude chat IDs, messages, tokens, and webhook secrets.

## Run the tests

Requires Python 3.12, FFmpeg, ffprobe and OpenSSL. Media and Telegram fixtures are local and use no production token.

```sh
python -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -m unittest discover -s tests -v
.venv/bin/python -m pip check
```

See [Verification.md](Verification.md) for test results and checks that still require a live deployment.
