"""Seedance 2.5 4K output and estimate contract (ModelArk docs, 2026-11-29).

Video-input minimum token floors are not published in the accessible API docs.
Reserve thirty input seconds and at least the no-input output price; reconcile
the actual bill from provider usage. This is an estimate, not a verified floor.
"""
import math

SIZES_4K = {'16:9': (3840, 2160), '4:3': (3326, 2494), '1:1': (2880, 2880),
            '3:4': (2494, 3326), '9:16': (2160, 3840), '21:9': (4398, 1886)}
RATE_4K = 470
VIDEO_RATE_4K = 290


def estimate_4k(duration, video_input=False, ratio=None, rates=(RATE_4K, VIDEO_RATE_4K)):
    duration = duration if isinstance(duration, (int, float)) and duration > 0 else 30
    # Frames, Edit and Extend inherit an input's ratio; unknown ratios reserve
    # the largest documented pixel count instead of assuming landscape.
    width, height = SIZES_4K.get(ratio, max(SIZES_4K.values(), key=lambda size: size[0] * size[1]))
    tokens_per_second = width * height * 24 / 1024
    output = tokens_per_second * duration * rates[0] / 1_000_000
    with_input = tokens_per_second * (duration + 30) * rates[1] / 1_000_000
    return math.ceil(max(output, with_input) if video_input else output)
