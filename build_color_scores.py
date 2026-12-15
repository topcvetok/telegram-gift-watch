"""Compile the offline catalogue from scored art, omitting all personal annotations."""
import gzip
import json
import sys
from pathlib import Path


def build(rows):
    scores = {}
    for _, collection, _, model, _, pairs in rows:
        key = collection.casefold() + "/" + model.casefold()
        row = scores.setdefault(key, {})
        for name, value, _ in pairs:
            name = name.casefold()
            row[name] = max(row.get(name, 0), round(value * 10))
    backgrounds = sorted({bg for row in scores.values() for bg in row})
    return {"backgrounds": backgrounds,
            "models": {k: [row.get(bg) for bg in backgrounds] for k, row in scores.items()}}


if __name__ == "__main__":
    data = build(json.loads(Path(sys.argv[1]).read_text()))
    out = Path(__file__).with_name("color_scores.json.gz")
    out.write_bytes(gzip.compress(json.dumps(data, separators=(",", ":")).encode(), mtime=0))
