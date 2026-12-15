"""Estimate model/backdrop colour similarity without sending a gift ID to a scorer."""

import colorsys
import gzip
import io
import json
import math
import time
from collections import Counter
from functools import lru_cache
from pathlib import Path
from urllib.parse import quote

from curl_cffi import requests
from PIL import Image, ImageColor


PALETTES = {
    name.casefold(): tuple(ImageColor.getrgb(color) for color in colors)
    for name, colors in json.loads(Path(__file__).with_name("backdrops.json").read_text()).items()
}


def model_colors(collection, model):
    # Transparent artwork, independent of the owner, serial number and background.
    path = "/".join(quote(part, safe="") for part in (collection, model))
    response = requests.get(f"https://api.changes.tg/model/{path}.png?size=128", timeout=5)
    if response.status_code != 200 or len(response.content) > 1024 * 1024:
        raise ValueError(f"model HTTP {response.status_code}")
    return image_colors(response.content)


def image_colors(data):
    with Image.open(io.BytesIO(data), formats=["PNG"]) as source:
        if max(source.size) > 512:
            raise ValueError("unexpected image size")
        frame = source.convert("RGBA")
        if frame.getextrema()[3][0] == 255:
            raise ValueError("opaque artwork")
        frame.thumbnail((64, 64))
        histogram = Counter()
        for r, g, b, alpha in frame.getdata():
            if alpha >= 32:
                histogram[(r // 16 * 16 + 8, g // 16 * 16 + 8, b // 16 * 16 + 8)] += alpha
    if not histogram:
        raise ValueError("empty artwork")
    return histogram.most_common(48)


def _coordinates(rgb):
    # Put hue on a circle. Near black and grey, hue is poorly defined.
    h, s, v = colorsys.rgb_to_hsv(*(c / 255 for c in rgb))
    chroma = s * min(1, v / 0.4)
    return (chroma * math.cos(math.tau * h), chroma * math.sin(math.tau * h), v * 0.8)


def similarity(colors, background):
    """Weighted colour distance to the closer end of the backdrop gradient."""
    targets = [_coordinates(rgb) for rgb in background]
    total = matched = 0
    for rgb, weight in colors:
        color = _coordinates(rgb)
        distance = min(math.dist(color, target) for target in targets)
        matched += weight * max(0, 1 - distance ** 2)
        total += weight
    return round(100 * matched / total, 1)


@lru_cache(maxsize=1)
def _catalog():
    with gzip.open(Path(__file__).with_name("color_scores.json.gz"), "rt") as source:
        data = json.load(source)
    return {name: i for i, name in enumerate(data["backgrounds"])}, data["models"]


def catalog_score(item):
    collection, model, backdrop = (
        str(item.get(k) or "").strip().casefold() for k in ("name", "model", "backdrop")
    )
    columns, rows = _catalog()
    row = rows.get(collection + "/" + model)
    index = columns.get(backdrop)
    if row is not None and index is not None and row[index] is not None:
        return row[index] / 10
    return None


def estimate(item, db, config):
    if config.get("use_color_catalog"):
        known = catalog_score(item)
        if known is not None:
            return known
    collection, model, backdrop = (str(item.get(k) or "").strip() for k in ("name", "model", "backdrop"))
    background = PALETTES.get(backdrop.casefold())
    if not collection or not model or not background:
        return None
    db.execute(
        "CREATE TABLE IF NOT EXISTS model_colors (collection TEXT, model TEXT, "
        "colors TEXT, checked REAL, PRIMARY KEY (collection, model))"
    )
    row = db.execute(
        "SELECT colors, checked FROM model_colors WHERE collection=? AND model=?",
        (collection, model),
    ).fetchone()
    now = time.time()
    if row:
        ttl = config.get("monochrome_cache_seconds", 2592000) if row[0] else config.get("monochrome_retry_seconds", 120)
        if now - row[1] < ttl:
            return similarity(json.loads(row[0]), background) if row[0] else None
    try:
        colors = model_colors(collection, model)
    except (OSError, ValueError, requests.exceptions.RequestException, Image.DecompressionBombError):
        # A temporary outage must not suppress a model with a known palette.
        if row and row[0]:
            return similarity(json.loads(row[0]), background)
        colors = None
    db.execute(
        "INSERT OR REPLACE INTO model_colors VALUES (?, ?, ?, ?)",
        (collection, model, json.dumps(colors) if colors else None, now),
    )
    db.commit()
    return similarity(colors, background) if colors else None
