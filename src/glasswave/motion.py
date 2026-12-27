"""Know when the phone's screen moves, without looking at it.

iOS accepts touch only while the display is being streamed somewhere. The pictures are not decoded here, but their sizes say enough:
frames of a screen at rest are tiny, and anything that moves makes them many times larger. So the end of an animation is known within
about a tenth of a second, and one screenshot at the right moment replaces a row of them.
"""
from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import AsyncGenerator

from pymobiledevice3.remote.core_device.display_service import DisplayService
from pymobiledevice3.remote.core_device.hid_service import TOUCH_AUTH_SETTLE_SECONDS, UniversalHIDServiceService
from pymobiledevice3.remote.core_device.rtp import extend_sequence, rtcp_receiver_report, rtcp_sdes
from pymobiledevice3.remote.core_device.screen_stream import open_media_receiver

QUIET = 0.12


class Motion:
    """At rest the phone repeats one frame, 60 times a second, whose size depends on what is on screen but stays the same to the byte or
    two. So a frame unlike the one before means that something moved."""

    def __init__(self) -> None:
        self.last_packet = 0.0
        self.last_change = 0.0
        self._frame = self._previous = 0

    def feed(self, size: int, last_of_frame: bool = True, now: float | None = None) -> None:
        now = time.monotonic() if now is None else now
        self.last_packet = now
        self._frame += size
        if last_of_frame:
            if abs(self._frame - self._previous) > 60:
                self.last_change = now
            self._previous, self._frame = self._frame, 0

    def live(self) -> bool:
        """Whether the stream can be trusted right now. At rest it still sends about 60 small frames a second."""
        return time.monotonic() - self.last_packet < 0.3

    def quiet_since(self, t: float) -> bool:
        return self.live() and self.last_change < t

    async def rest(self, since: float, react: float, timeout: float, quiet: float = QUIET) -> bool | None:
        """Wait until the screen is at rest. It gets `react` seconds after `since` to start moving. Says whether it moved, or None when
        the stream went silent and somebody has to look instead."""
        end = time.monotonic() + timeout
        while (now := time.monotonic()) < end:
            if not self.live():
                return None
            started = self.last_change > since
            if now - self.last_change > quiet and (started or now - since > react):
                return started
            await asyncio.sleep(0.02)  # not less: the clock of Python 3.12 on Windows ticks every 16 ms, and shorter sleeps return at once
        return True  # a video or a game: it never rests


@contextlib.asynccontextmanager
async def touch_and_motion(rsd, motion: Motion) -> AsyncGenerator[UniversalHIDServiceService, None]:
    """pymobiledevice3's touch_session, with the stream measured instead of thrown away, and kept alive with receiver reports."""
    sender = rsd.service.address[0]
    async with DisplayService(rsd) as display:
        transport, receiver = open_media_receiver(display, (4 << 20, 1 << 20))
        highest = 0
        tasks: list[asyncio.Task] = []

        async def receive() -> None:
            nonlocal highest
            with contextlib.suppress(OSError):
                while True:
                    data = await transport.recv()
                    if len(data) > 12 and not 72 <= data[1] & 0x7F <= 79:  # not RTCP
                        highest = extend_sequence(highest, int.from_bytes(data[2:4], "big"))
                        motion.feed(len(data), bool(data[1] & 0x80))

        async def acknowledge(ours: int, theirs: int, port: int) -> None:
            while True:  # without these the phone stops streaming after about 25 seconds
                await asyncio.sleep(1)
                with contextlib.suppress(OSError):
                    await transport.sendto(rtcp_receiver_report(ours, theirs, highest) + rtcp_sdes(ours), sender, port)

        try:
            try:
                answer = await asyncio.wait_for(display.start_video_stream(receiver_ip=receiver, receiver_port=transport.port,
                                                                           sender_ip=sender, display_id=1), 10)
            except TimeoutError:
                raise RuntimeError("the iPhone did not start its display stream, which touch needs; if this repeats, restart the iPhone") from None
            tasks.append(asyncio.create_task(receive()))
            cfg = answer["connection"].get("streamConfig", {})
            ours, theirs, port = (int(cfg.get(k, 0)) for k in ("RemoteSSRC", "LocalSSRC", "SourcePort"))
            if ours and theirs and port:
                tasks.append(asyncio.create_task(acknowledge(ours, theirs, port)))
            await asyncio.sleep(TOUCH_AUTH_SETTLE_SECONDS)
            async with UniversalHIDServiceService(rsd) as hid:
                yield hid
        finally:
            motion.last_packet = 0.0
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            with contextlib.suppress(Exception):
                await asyncio.wait_for(display.stop_media_stream(stop_all=True), 5)
            transport.close()
