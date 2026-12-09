import io
from contextlib import nullcontext

from PIL import Image

from .metadata import is_youtube

YOUTUBE_ART_LABEL = "Обложка релиза · YouTube Music"


def load_art(y, track, cache=None, *, cancelled=None):
    if not is_youtube(track):
        return None, "Обложка недоступна"
    key = cache.key(track, "artwork-v2") if cache else None
    with cache.lock(key) if cache else nullcontext():
        if cache:
            cached = cache.get_art(key)
            if cached and cached[1] == YOUTUBE_ART_LABEL:
                try:
                    return Image.open(io.BytesIO(cached[0])).convert("RGB"), cached[1]
                except (OSError, ValueError):
                    pass
        if not track.get("thumbnail") or (cancelled and cancelled.is_set()):
            return None, "Обложка недоступна"
        try:
            with y.urlopen(track["thumbnail"]) as response:
                data = response.read()
            image = Image.open(io.BytesIO(data)).convert("RGB")
        except Exception:
            return None, "Обложка недоступна"
        if cache and not (cancelled and cancelled.is_set()):
            try:
                cache.store_art(key, data, YOUTUBE_ART_LABEL)
            except OSError:
                pass
        return image, YOUTUBE_ART_LABEL


def crop_black_borders(image):
    image = image.convert("RGB")
    gray = image.convert("L")
    w, h = gray.size
    left, right, top, bottom = 0, w, 0, h
    while left < right and gray.crop((left, 0, left + 1, h)).getextrema()[1] <= 18:
        left += 1
    while right > left and gray.crop((right - 1, 0, right, h)).getextrema()[1] <= 18:
        right -= 1
    while top < bottom and gray.crop((0, top, w, top + 1)).getextrema()[1] <= 18:
        top += 1
    while bottom > top and gray.crop((0, bottom - 1, w, bottom)).getextrema()[1] <= 18:
        bottom -= 1
    image = (
        image.crop((left, top, right, bottom))
        if left < right and top < bottom
        else image
    )
    w, h = image.size
    if w > h:
        edge = image.getpixel((0, h // 2))
        other = image.getpixel((w - 1, h // 2))

        def uniform_column(x, reference):
            return all(
                max(abs(a - b) for a, b in zip(image.getpixel((x, y)), reference)) <= 18
                for y in range(h)
            )

        left, right = 0, w
        if max(abs(a - b) for a, b in zip(edge, other)) <= 18:
            while left < w // 3 and uniform_column(left, edge):
                left += 1
            while right > w - w // 3 and uniform_column(right - 1, other):
                right -= 1
            if (
                left >= 2
                and w - right >= 2
                and not uniform_column(left, edge)
                and not uniform_column(right - 1, other)
                and abs(left - (w - right)) <= max(2, w // 50)
            ):
                image = image.crop((left, 0, right, h))
    return image
