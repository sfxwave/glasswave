import asyncio
import time

from glasswave.motion import Motion


def run(sizes, react=.3, timeout=1.5):
    """Play a stream of frames, 10 ms apart, against rest()."""
    async def go():
        m = Motion()
        m.feed(200)
        start = time.monotonic()

        async def play():
            for i, s in enumerate(sizes):
                m.feed(s + (i % 2) * 500 * (s > 1000))
                await asyncio.sleep(.01)
            n = 0
            while sizes and sizes[-1]:
                n += 1
                m.feed(sizes[-1] + (n % 2) * 500 * (sizes[-1] > 1000))
                await asyncio.sleep(.01)
        t = asyncio.create_task(play())
        moved = await m.rest(start, react, timeout)
        t.cancel()
        return moved, time.monotonic() - start
    return asyncio.run(go())


def test_returns_soon_after_an_animation_ends():
    moved, took = run([200] * 5 + [3000] * 20 + [300], react=3, timeout=6)
    assert moved is True and .3 < took < 3


def test_gives_a_still_screen_its_time_to_react():
    moved, took = run([200])
    assert moved is False and took >= .3


def test_a_video_never_rests():
    moved, took = run([3000], timeout=.5)
    assert moved is True and took >= .5


def test_rest_is_a_repeated_frame_whatever_its_size():
    m = Motion()
    for i in range(20):
        m.feed(1200, False, i / 60)
        m.feed(300, True, i / 60)
    settled = m.last_change
    assert settled == 0
    m.feed(450, True, 1)
    assert m.last_change == 1


def test_says_when_the_stream_is_silent():
    assert run([], react=1)[0] is None
