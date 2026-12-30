"""Abort provider streams that stop making progress.

OpenAI-compatible providers occasionally stall: the connection stays open but
bytes stop arriving, or arrive at a useless trickle (a fraction of a token per
second). Nothing errors on either side, so without a watchdog such a request
blocks its client indefinitely — an agent session then sits "busy" for hours
(anomalyco/opencode#53747, #62319; seen live on futro 2026-12-29: one request
trickled 4,623 tokens over 91 minutes, another never returned at all).

The watchdog wraps an async chunk iterator and raises `StreamStalled` when
progress stops. The relay (utils.misc.stream_chunks_handler) turns that into a
final SSE error event, so the client sees a proper failure and its own retry
machinery resends the request instead of waiting forever.

Two rules, both configured through env:
- idle: no bytes at all — enforced by aiohttp's `sock_read` timeout on the
  request itself (AIOHTTP_CLIENT_STREAM_IDLE_TIMEOUT); it surfaces here as
  asyncio.TimeoutError from the source iterator.
- rate: fewer than AIOHTTP_CLIENT_STREAM_MIN_BYTES bytes within each
  AIOHTTP_CLIENT_STREAM_RATE_WINDOW-second window,
  AIOHTTP_CLIENT_STREAM_RATE_CONSECUTIVE windows in a row. Catches slow
  trickles that keep the idle timer fed. 0 disables the rate rule.
"""

import time


class StreamStalled(Exception):
    """A provider stream stopped making progress; the request should be retried."""

    def __init__(self, kind: str, detail: str, seconds: float, bytes_seen: int):
        self.kind = kind
        self.detail = detail
        self.seconds = seconds
        self.bytes_seen = bytes_seen
        super().__init__(f'{kind} stall: {detail} after {seconds:.0f}s, {bytes_seen} bytes total')


def chunk_size(chunk) -> int:
    """Byte size of an iterator item; aiohttp's iter_chunks yields (bytes, bool)."""
    payload = chunk[0] if isinstance(chunk, tuple) else chunk
    return len(payload)


async def stream_watchdog(
    source,
    *,
    window: int,
    min_bytes: int,
    consecutive: int,
):
    """Yield items from `source`, raising StreamStalled when progress stops.

    The idle rule is not implemented here: aiohttp's sock_read timeout raises
    asyncio.TimeoutError from `source`, which propagates unchanged.
    """
    if min_bytes <= 0:
        async for chunk in source:
            yield chunk
        return

    started = time.monotonic()
    window_start = started
    window_bytes = 0
    total = 0
    bad_windows = 0

    async for chunk in source:
        now = time.monotonic()
        if now - window_start >= window:
            if window_bytes < min_bytes:
                bad_windows += 1
                if bad_windows >= consecutive:
                    raise StreamStalled(
                        'rate',
                        f'{window_bytes} bytes in the last {now - window_start:.0f}s'
                        f' (floor: {min_bytes} bytes per {window}s window,'
                        f' {consecutive} windows in a row)',
                        now - started,
                        total,
                    )
            else:
                bad_windows = 0
            window_start = now
            window_bytes = 0
        window_bytes += chunk_size(chunk)
        total += chunk_size(chunk)
        yield chunk
