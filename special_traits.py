"""Beautiful-number and monochrome purchase signals."""

from mono_store import approved
from monochrome import estimate as cached_monochrome_score


def beautiful_number(item, config):
    """Return (number, distinct digit count) when the configured rule matches."""
    if not bool(config.get("beautiful_number_enabled", False)):
        return None
    try:
        number = int(item.get("gift_num"))
        maximum = int(config.get("beautiful_number_max_distinct_digits", 3))
    except (TypeError, ValueError):
        return None
    if number <= 0 or not 1 <= maximum <= 10:
        return None
    distinct = len(set(str(number)))
    return (number, distinct) if distinct <= maximum else None


def apply_special_bases(item, result, config, db, *, diagnostics=None):
    """Attach enabled aesthetic reasons to an already profitable floor signal."""
    if result is None:
        return None
    labels = []
    enriched = dict(result)
    requires_special = bool(enriched.pop("_requires_special_basis", False))
    requires_monochrome = bool(enriched.pop("_requires_monochrome_basis", False))
    monochrome_match = False
    number_match = beautiful_number(item, config)
    if number_match:
        number, distinct = number_match
        enriched["serial_distinct_digits"] = distinct
        labels.append(f"красивый номер #{number} ({distinct} разных цифр)")

    enabled = bool(config.get("monochrome_enabled", False))
    if enabled and config.get("_mono_owner"):
        from runtime_settings import review_database

        monochrome_match = approved(review_database(), config["_mono_owner"], item)
        if monochrome_match:
            labels.append("монохром · одобрено вручную")
        if diagnostics is not None:
            key = "mono_match" if monochrome_match else "mono_unapproved"
            diagnostics[key] = diagnostics.get(key, 0) + 1
    elif enabled:
        score = item.get("monochrome_score")
        if score is None:
            score = cached_monochrome_score(item, db, config)
        try:
            score = float(score)
            minimum = float(config.get("monochrome_min_score", 80))
        except (TypeError, ValueError):
            score = None
        if score is not None and 0 <= score <= 100:
            enriched["monochrome_score"] = score
            if score >= minimum:
                prefix = "≈" if item.get("monochrome_score") is None else ""
                labels.append(f"монохром {prefix}{score:g}%")
                monochrome_match = True
        if diagnostics is not None:
            key = "mono_match" if monochrome_match else "mono_low" if score is not None else "mono_missing"
            diagnostics[key] = diagnostics.get(key, 0) + 1

    if labels and (not requires_monochrome or monochrome_match):
        floor_basis = str(result.get("basis") or "стабильный floor")
        enriched["basis"] = f"{', '.join(labels)}; floor: {floor_basis}"
        enriched["special_basis"] = labels
    elif requires_special or requires_monochrome:
        return None
    return enriched
