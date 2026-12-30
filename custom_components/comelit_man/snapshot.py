"""Pick a usable ring picture from the first seconds of video.

The first decoded frame of a ring's video is often black, and the camera needs
a moment to settle its exposure.  Idea and scoring from
superkekko/Comelit-intercom-HomeAssistant 1.5.2 (Apache-2.0), where the first
frame was measured black on a 6741W.
"""

from __future__ import annotations

import asyncio
import io
from typing import TYPE_CHECKING

from PIL import Image, ImageStat

if TYPE_CHECKING:
    from collections.abc import Callable

# How long to keep looking for a better frame, and how often (s).
SNAPSHOT_WINDOW = 2.5
SNAPSHOT_POLL = 0.15
# Scores below this are a black or blank frame.
BLACK_THRESHOLD = 6.0
# A later frame replaces a usable one only if it is clearly better.
IMPROVEMENT_FACTOR = 1.1


def score_jpeg(jpeg: bytes) -> float:
    """Score a JPEG by contrast and brightness; about 0 is black, -1 is unreadable."""
    try:
        with Image.open(io.BytesIO(jpeg)) as image:
            stat = ImageStat.Stat(image.convert("L"))
    except (OSError, ValueError):
        return -1.0
    return float(stat.stddev[0] + 0.25 * stat.mean[0])


async def capture_best_frame(
    get_frame: Callable[[], bytes | None],
    is_active: Callable[[], bool],
    on_best: Callable[[bytes], None],
) -> None:
    """Sample frames for SNAPSHOT_WINDOW seconds, reporting each clear improvement.

    Black frames are held back.  If nothing better came (a really dark scene, or
    a call that ended at once) the best of them is reported at the end, so the
    picture still belongs to this ring.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + SNAPSHOT_WINDOW
    best: bytes | None = None
    best_score = -1.0
    reported = False
    last: bytes | None = None
    while is_active():
        frame = get_frame()
        if frame is not None and frame is not last:
            last = frame
            score = await loop.run_in_executor(None, score_jpeg, frame)
            if score > best_score * (IMPROVEMENT_FACTOR if reported else 1.0):
                best, best_score = frame, score
                if score >= BLACK_THRESHOLD:
                    on_best(frame)
                    reported = True
        if loop.time() >= deadline:
            break
        await asyncio.sleep(SNAPSHOT_POLL)
    if best is not None and not reported:
        on_best(best)
