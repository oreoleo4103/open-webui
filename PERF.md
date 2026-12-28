# OpenSHA performance patches

Base: upstream `f8e9e6c` (v0.14.0), branch `opensha`. Measurements taken 2026-12-28.

## API additions

- `GET /api/v1/chats/{id}?light=1` returns the normal chat/access metadata without `chat.history` or legacy `chat.messages`. It does not load message rows, response streams, or context usage. The default full response is unchanged.
- `GET /api/models?light=1` preserves the fields OpenSHA uses, including `openai.architecture`, `capabilities`, and `supported_parameters`, while omitting bulky provider catalog data. The default response is unchanged.
- With `WEBUI_AUTH=False`, identical non-agent `/api/models` responses are cached in process for 30 seconds. `refresh=true` bypasses and clears the cache; provider configuration changes also clear it. Agent-specific queries are not cached.

## Patches

| Commit | Location | Change |
| --- | --- | --- |
| `be06e39c1` | `backend/open_webui/models/chats.py:1978`, `:2061`, `:2138`; `backend/open_webui/routers/chats.py:200`, `:1586` | Add metadata-only chat reads, light run filtering, and strip mutation history before response validation. |
| `538de82c1` | `backend/open_webui/models/chat_messages.py:550`; `backend/open_webui/models/chats.py:1409`, `:1486` | Delete through a structure-only branch graph and targeted writes; retain a legacy full-history fallback. |
| `3da84321f`, `3614ed624` | `backend/open_webui/main.py:847`, `:870`, `:886`, `:964` | Add the login-off model response cache and light projection; keep assembly separate from cache handling. |
| `e3378052b` | `backend/open_webui/utils/machines/__init__.py:469`, `:527` | Use metadata-only chat reads for terminal machine checks. |
| `01dccf27c` | `backend/open_webui/models/chats.py:1990`; `backend/open_webui/routers/chats.py:1633`, `:1779`, `:1853` | Read only `user_id` for message-mutation authorization and avoid full reads for metadata-only chat updates. |
| `1eb53eca0`, `ca98b6f3c` | `.github/workflows/build-image.yml:10`, `:27` | Authenticate to GHCR and serialize builds so older pushes cannot overwrite the newest image. |

The earlier `80278dc5b` ACP payload slimming, no-Redis cancel, and mutation-response patches were retained and tested, not reapplied.

## Measurements

Before figures came from the live upstream v0.14.0 server on futro. After figures came from the exact green `ghcr.io/oreoleo4103/open-webui:opensha` image on an isolated loopback container with a consistent SQLite backup. The live host had other active work during some baseline samples, so the isolated timings are not a controlled A/B benchmark.

| Operation | Before | After |
| --- | --- | --- |
| Open 75,954,069-byte chat, default | 12.435 s; busier repeat 34.117 s | 3.701 s; identical byte count, six messages, and `currentId` |
| Open same chat with `?light=1` | Not available | 1,017 B in 0.052 s; repeat 0.045 s |
| `/api/models` | About 3.43 MB in 1.901–4.356 s | About 3.42 MB; 0.045 s cached |
| `/api/models?light=1` | Not available | 633,865 B (81.5% smaller); 0.031 s cached |
| Delete leaf from disposable 4 MiB history | 4,195,762 B in 1.479 s | 461 B in 0.100 s |
| Cancel disposable active opencode run | 90 B in 0.216 s | 84 B in 0.131 s |
| Update message on patched server | Not measured before | 449 B in 0.121 s, no history |

## Verification

- OpenSHA interface: 46/46 tests and TypeScript typecheck passed. Headless Chromium against the green image passed reply, saved-chat, and title checks (3/3).
- Real opencode Cowork turn completed in Manual mode. Approval resolution returned 200; duplicate polls received the expected 409. Stored calls had no `rawOutput` or `content` in `provider_data`; the largest observed tool-result text was 81,501 characters, below the 256 KiB cap.
- Targeted deletion matched the old algorithm in 8,000 randomized graph comparisons. Middle-node branch assertions and large-output retention passed on SQLite.
- Default large-chat shape remained compatible. Python `compileall` and `git diff --check` passed. Ruff still reports existing project findings; the new model-route complexity warning was removed by refactoring.
- Image workflow run `52340944859` completed successfully and published the tested image.

## Live deployment note

Production futro was not restarted while this chat still had an active run; its upstream container and Tailscale configuration remain unchanged. The green image was pulled and the isolated container was documented in `~/System-Docs`. Switch the live compose image during a maintenance window, then repeat these measurements against `https://futro.tail36379c.ts.net:8444`.
