# ClipFetch

Paste an Instagram Reel, TikTok video, or YouTube video or Shorts link and select **Download**. The website shows the queue and download progress. The file starts downloading automatically when ready, and **Save video** is available if the browser blocks that action. Use it only for videos you own or have permission to download.

## Deploy

The existing Render web service builds the Dockerfile from `main`. Keep that service on the **Free** instance and leave its health check at `/healthz`. The app listens on Render’s `PORT` and uses no application secrets. The old Telegram webhook and credentials are unnecessary for the website. The previous implementation is available in the `telegram-backup` branch.

The app uses Python, aiohttp, yt-dlp, Deno and FFmpeg. It prefers a video with sound up to 1080p, prioritizes MP4 at equal resolution, and merges separate streams without transcoding. It accepts files up to 150 MB and clips up to 20 minutes when the platform reports duration. One download runs at a time, with up to five waiting, and jobs time out after 150 seconds. Download links expire within ten minutes and can expire sooner when the temporary storage limit is reached. The queue and temporary files disappear on restart.

The downloader accepts only supported platform video URLs. It restricts media connections to known platform/CDN domains on HTTPS port 443, filters resolved addresses, disables proxies, and keeps FFmpeg post-processing local. Private, gated, DRM-protected, and live content is unsupported. When a platform blocks the hosting IP, requires authentication or presents an unsupported stream, the site gives an error. It does not use account cookies, external proxies or paid services.

## Local checks

With Python 3.12, FFmpeg, ffprobe, and OpenSSL installed:

```sh
python -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -m unittest discover -s tests -v
.venv/bin/python server.py
```

Open `http://localhost:10000`. Actual YouTube downloads also need Deno. Local tests use generated clips over HTTPS for Reel-style progressive MP4, TikTok-style progressive MP4 and Shorts-style separate video/audio. Live platform access depends on the platform and the egress IP. The free Render service may sleep when idle.
