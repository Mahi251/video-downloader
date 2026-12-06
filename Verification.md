# Verification

All 26 tests passed on Debian with Python 3.12 and the pinned dependencies installed in a fresh virtual environment.

| Check | Result |
| --- | --- |
| Telegram webhooks | The local HTTP tests covered the secret header, request size limits, private-chat allowlist, duplicates, retryable Telegram failures, webhook registration without dropping pending updates, restart behavior and `/healthz`. |
| Startup and shutdown | A local process bound to the supplied `PORT`, answered the health endpoint, rejected an unauthenticated webhook, and exited cleanly on SIGTERM. Its idle RSS at the health check was about 29 MiB. A test Telegram API replaced live registration for this check. |
| Media | Actual yt-dlp and FFmpeg processed local media for 360p, 1080p, M4A and MP3. A 46 MB upload streamed to a local mock server. Tests covered direct link handling, 720p MP4 conversion, lower-quality fallback, queue order, retryable media failures, ambiguous upload handling, and cleanup. The upload test checks that finished videos can be forwarded and saved by leaving protection off. |
| Dependency security | `pip check` passed. `pip-audit` reported no known vulnerabilities in the 20 pinned Python runtime packages using both PyPI and OSV. The checks exclude the Docker base image, FFmpeg and Deno. |
| Render settings | Parsed the Blueprint and verified that it defines one Free Docker web service and the expected health and environment settings. The command blocks passed shell syntax checks. |
| Docker and live service | This workspace has no Docker daemon and could not reach the container registries. Deno 2.9.6 was checked locally with the heap setting. Render still needs to build the configured Dockerfile, register the real webhook, and confirm data-center access and memory behavior for authorized content from each platform. |

The smoke test in [README.md](README.md) covers the first live deploy.
