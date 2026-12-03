"""Seedance output sizes per series, resolution and ratio (ModelArk create-video-generation-task API, read 2026-12-03:
https://ai.byteplus.com/ark/region:ap-southeast-1/docs/create-video-generation-task-api.md).

ModelArk bills a video by tokens, (input video seconds + output seconds) x width x height x 24 / 1024, so these sizes
are what an estimate prices (apps.generation.provider_cost). The 2.0 series differs from 2.5 only at 480p 16:9 and 9:16.
Video-input minimum token floors are not published in the accessible docs; the estimate reserves the most input seconds
the model accepts and the reconciliation uses the provider's own token count.
"""

SIZES_4K = {'16:9': (3840, 2160), '4:3': (3326, 2494), '1:1': (2880, 2880),
            '3:4': (2494, 3326), '9:16': (2160, 3840), '21:9': (4398, 1886)}
SIZES_25 = {'480p': {'16:9': (854, 480), '4:3': (752, 560), '1:1': (640, 640), '3:4': (560, 752), '9:16': (480, 854), '21:9': (992, 432)},
            '720p': {'16:9': (1280, 720), '4:3': (1112, 834), '1:1': (960, 960), '3:4': (834, 1112), '9:16': (720, 1280), '21:9': (1470, 630)},
            '1080p': {'16:9': (1920, 1080), '4:3': (1664, 1248), '1:1': (1440, 1440), '3:4': (1248, 1664), '9:16': (1080, 1920), '21:9': (2206, 946)},
            '4k': SIZES_4K}
SIZES_20 = {**SIZES_25, '480p': {**SIZES_25['480p'], '16:9': (864, 496), '9:16': (496, 864)}}


def output_size(series_25, resolution, ratio):
    """The output (width, height); a ratio the provider picks ('adaptive', frames, Edit, Extend, a draft's final) or
    does not document reserves the largest pixel count at that resolution instead of assuming landscape."""
    sizes = (SIZES_25 if series_25 else SIZES_20).get(resolution)
    if sizes is None:
        raise ValueError(f'Seedance has no documented output size at {resolution}.')
    return sizes.get(ratio) or max(sizes.values(), key=lambda size: size[0] * size[1])
