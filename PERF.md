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

Before and after figures below came from the live server on futro at `https://futro.tail36379c.ts.net:8444`, first on upstream v0.14.0 and then on the deployed `ghcr.io/oreoleo4103/open-webui:opensha` image. The host had other active work during some samples, so cached timings vary considerably. Isolated pre-deployment tests also used the exact image with a consistent SQLite backup.

| Operation | Before | After |
| --- | --- | --- |
| Open 75,954,069-byte chat, default | 12.435 s; busier repeat 34.117 s | 6.941 s; identical byte count, six messages, and `currentId` |
| Open same chat with `?light=1` | Not available | 1,017 B in 0.150–0.408 s over five samples |
| `/api/models` | About 3.43 MB in 1.901–4.356 s | About 3.42 MB in 1.583 s first; 0.561–1.708 s in cached samples |
| `/api/models?light=1` | Not available | 633,865 B (81.5% smaller); 2.954 s first, 0.203–1.791 s in cached samples |
| Delete leaf from disposable 4 MiB history | 4,195,762 B in 1.479 s | 459 B in 0.447 s |
| Cancel disposable active opencode run | 90 B in 0.216 s | 84 B in 0.070 s |

## Verification

- OpenSHA interface: 46/46 tests and TypeScript typecheck passed. Headless Chromium against the live fork passed reply, saved-chat, and title checks (3/3).
- A live opencode Cowork file task completed end-to-end in Manual mode with approval resolution and readback. Duplicate polls received the expected 409. A separate isolated large-output turn completed with no `rawOutput` or `content` in `provider_data`; its largest tool-result text was 81,501 characters, below the 256 KiB cap. A live large-output turn hit its 240 s timeout.
- The live agent catalog was transiently empty under load during testing; the final query returned 537 agent entries, and direct live Cowork execution passed.
- Targeted deletion matched the old algorithm in 8,000 randomized graph comparisons. Middle-node branch assertions and large-output retention passed on SQLite.
- Default large-chat shape remained compatible. Python `compileall` and `git diff --check` passed. Ruff still reports existing project findings; the new model-route complexity warning was removed by refactoring.
- The GHCR image workflow completed successfully and published the tested image.

## Live deployment

The fork is deployed on futro as `ghcr.io/oreoleo4103/open-webui:opensha`; the container is healthy and the Tailscale Serve configuration is unchanged. The deployment command backed up the data volume and compose file and includes health-check rollback. Temporary isolated test containers and database copies were removed.
