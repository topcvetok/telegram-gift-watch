"""Watch newly upgraded Telegram gifts using per-user alert rules."""

import argparse
import concurrent.futures
import html
import io
import json
import re
import sqlite3
import sys
import threading
import time
from pathlib import Path

from curl_cffi import requests
from PIL import Image

from bot import ROOT, telegram
from history_store import record_upgrade
from runtime_settings import (
    DEFAULT_UPGRADE_BACKDROPS,
    activate_settings,
    active_profiles,
    feature_enabled,
    item_allowed,
    normalize_filter_value,
)
from tonnel_watch import decimal, eligible


CATALOG_URL = "https://api.changes.tg/gifts"
FRAGMENT_IMAGE = "https://nft.fragment.com/gift/{slug}-{number}.small.jpg"
TELEGRAM_GIFT = "https://t.me/nft/{slug}-{number}"
SEED_PATH = ROOT / "gift_upgrade_heads.json"
TARGET_EDGES = {
    "Black": (14, 15, 15),
    "Onyx Black": (49, 54, 56),
}
_THREAD_LOCAL = threading.local()


def cdn_slug(name):
    return re.sub(r"[^a-z0-9]", "", str(name).casefold())


def telegram_slug(name):
    return re.sub(r"[^A-Za-z0-9]", "", str(name))


def session():
    current = getattr(_THREAD_LOCAL, "session", None)
    if current is None:
        current = requests.Session(impersonate="chrome")
        _THREAD_LOCAL.session = current
    return current


def request(method, url, *, attempts=3):
    last_error = None
    for attempt in range(max(1, int(attempts))):
        try:
            response = session().request(
                method,
                url,
                headers={"accept": "*/*", "user-agent": "GiftWatch/1.0"},
                timeout=20,
            )
            if response.status_code in (200, 404):
                return response
            last_error = RuntimeError(f"HTTP {response.status_code}: {url}")
        except requests.RequestsError as exc:
            last_error = exc
        if attempt + 1 < attempts:
            time.sleep(1 + attempt)
    raise RuntimeError(f"Telegram upgrade source unavailable: {last_error}")


def gift_exists(name, number):
    url = FRAGMENT_IMAGE.format(slug=cdn_slug(name), number=int(number))
    for attempt in range(3):
        try:
            response = session().head(
                url,
                headers={"accept": "*/*", "user-agent": "GiftWatch/1.0"},
                timeout=20,
            )
            # Fragment returns HTTP 500 for a few existing images while later
            # collectible numbers remain available.
            if response.status_code in (200, 500):
                return True
            if response.status_code == 404:
                return False
        except requests.RequestsError:
            pass
        if attempt < 2:
            time.sleep(1 + attempt)
    raise RuntimeError(f"Telegram upgrade source unavailable: {url}")


def gift_image(name, number):
    url = FRAGMENT_IMAGE.format(slug=cdn_slug(name), number=int(number))
    try:
        response = request("GET", url)
    except RuntimeError:
        return None
    return response.content if response.status_code == 200 else None


def find_latest_number(name):
    """Find the last contiguous collectible number without marketplace data."""
    if not gift_exists(name, 1):
        return 0
    low, high = 1, 2
    while gift_exists(name, high):
        low, high = high, high * 2
        if high > 4_194_304:
            raise RuntimeError(f"Unexpected Telegram gift supply for {name}")
    while low + 1 < high:
        middle = (low + high) // 2
        if gift_exists(name, middle):
            low = middle
        else:
            high = middle
    return low


def classify_backdrop(image_bytes):
    if not image_bytes:
        return None
    with Image.open(io.BytesIO(image_bytes)) as source:
        image = source.convert("RGB")
        width, height = image.size
        pixels = []
        for left, top in ((0, 0), (width - 4, 0), (0, height - 4), (width - 4, height - 4)):
            for x in range(max(0, left), min(width, left + 4)):
                for y in range(max(0, top), min(height, top + 4)):
                    pixels.append(image.getpixel((x, y)))
    average = tuple(sum(pixel[i] for pixel in pixels) / len(pixels) for i in range(3))
    matches = sorted(
        (
            sum((average[i] - target[i]) ** 2 for i in range(3)) ** 0.5,
            name,
        )
        for name, target in TARGET_EDGES.items()
    )
    distance, name = matches[0]
    return name if distance <= 10 else None


def parse_telegram_details(page):
    page = str(page or "")
    result = {}
    match = re.search(
        r'<meta\s+name="twitter:description"\s+content="([^"]*)"',
        page,
        re.IGNORECASE,
    )
    if match:
        for line in html.unescape(match.group(1)).splitlines():
            key, separator, value = line.partition(":")
            if separator and key.strip() in {"Model", "Backdrop", "Symbol"}:
                result[key.strip().casefold()] = value.strip()

    owner_match = re.search(
        r"<tr\b[^>]*>\s*<th\b[^>]*>\s*Owner\s*</th>\s*<td\b[^>]*>(.*?)</td>\s*</tr>",
        page,
        re.IGNORECASE | re.DOTALL,
    )
    if not owner_match:
        return result
    owner_html = owner_match.group(1)
    owner = re.sub(r"<[^>]+>", "", owner_html)
    owner = " ".join(html.unescape(owner).split())
    if owner:
        result["owner"] = owner
    username_match = re.search(
        r'href\s*=\s*["\'](?:https?://(?:t\.me|telegram\.me)/|tg://resolve\?domain=)'
        r'([A-Za-z0-9_]{4,32})/?(?:[?#][^"\']*)?["\']',
        owner_html,
        re.IGNORECASE,
    )
    username = username_match.group(1) if username_match else None
    if not username_match and owner:
        owner_username_match = re.fullmatch(
            r"(?:(?:@|(?:https?://)?t\.me/)([A-Za-z0-9_]{4,32})/?|([A-Za-z0-9_]{4,32})\.t\.me)",
            owner,
            re.IGNORECASE,
        )
        if owner_username_match:
            username = owner_username_match.group(1) or owner_username_match.group(2)
    if username and username.casefold() not in {"joinchat", "share", "proxy", "addstickers", "boost"}:
        result["owner_username"] = username
    return result


def telegram_details(name, number):
    slug = telegram_slug(name)
    response = request("GET", TELEGRAM_GIFT.format(slug=slug, number=int(number)))
    return parse_telegram_details(response.text) if response.status_code == 200 else {}


def ensure_tables(db):
    db.execute(
        "CREATE TABLE IF NOT EXISTS upgrade_retries ("
        "collection TEXT, number INTEGER, first_seen REAL, due REAL, tries INTEGER, "
        "PRIMARY KEY(collection, number))"
    )
    db.execute(
        "CREATE TABLE IF NOT EXISTS telegram_upgrade_heads ("
        "collection TEXT PRIMARY KEY, last_number INTEGER NOT NULL, checked REAL NOT NULL)"
    )
    db.execute(
        "CREATE TABLE IF NOT EXISTS telegram_upgrade_alerts ("
        "gift_slug TEXT NOT NULL, chat_id TEXT NOT NULL, message_id INTEGER, sent REAL NOT NULL, "
        "PRIMARY KEY (gift_slug, chat_id))"
    )
    db.commit()


def seed_heads(db):
    ensure_tables(db)
    if not SEED_PATH.exists():
        return 0
    seeds = json.loads(SEED_PATH.read_text())
    rows = [
        (str(name), int(number), time.time())
        for name, number in seeds.items()
        if int(number) >= 0
    ]
    db.executemany(
        "INSERT OR IGNORE INTO telegram_upgrade_heads VALUES (?, ?, ?)", rows
    )
    db.commit()
    return len(rows)


def catalog_names():
    response = request("GET", CATALOG_URL)
    if response.status_code != 200:
        raise RuntimeError("Telegram gift catalog is unavailable")
    payload = response.json()
    if not isinstance(payload, list) or not all(isinstance(name, str) for name in payload):
        raise RuntimeError("Telegram gift catalog changed its response")
    return payload


def sync_catalog(db):
    seed_heads(db)
    try:
        names = catalog_names()
    except RuntimeError as exc:
        print(f"Каталог улучшений: {exc}", file=sys.stderr, flush=True)
        return
    known = {
        row[0] for row in db.execute("SELECT collection FROM telegram_upgrade_heads")
    }
    missing = [name for name in names if name not in known]
    for name in missing:
        head = find_latest_number(name)
        db.execute(
            "INSERT OR IGNORE INTO telegram_upgrade_heads VALUES (?, ?, ?)",
            (name, head, time.time()),
        )
        db.commit()


def scan_collection(name, start, max_batch):
    candidates = []
    current = int(start)
    for number in range(current + 1, current + max(1, int(max_batch)) + 1):
        if not gift_exists(name, number):
            break
        details = telegram_details(name, number)
        backdrop = str(details.get("backdrop") or "").strip()
        # Do not advance the head until Telegram exposes the attributes. This
        # lets the next cycle retry a gift whose public page is still updating.
        if not details or not backdrop:
            break
        current = number
        candidates.append({
            "collection": name,
            "number": number,
            "backdrop": backdrop,
            "model": details.get("model"),
            "symbol": details.get("symbol"),
            "owner": details.get("owner"),
            "owner_username": details.get("owner_username"),
        })
    return name, current, candidates


def gift_link(candidate):
    return TELEGRAM_GIFT.format(
        slug=telegram_slug(candidate["collection"]),
        number=int(candidate["number"]),
    )


def contact_username(candidate):
    username = str(candidate.get("owner_username") or "").strip().lstrip("@")
    if re.fullmatch(r"[A-Za-z0-9_]{4,32}", username):
        return username
    return None


def format_owner(candidate):
    username = contact_username(candidate)
    if username:
        escaped = html.escape(username)
        return f'<a href="https://t.me/{escaped}">@{escaped}</a>'
    owner = str(candidate.get("owner") or "").strip()
    if owner and not re.fullmatch(r"[UE]Q[A-Za-z0-9_-]{40,60}", owner):
        return f"<b>{html.escape(owner)}</b>"
    return "<b>ник скрыт</b>"


def ton_text(value):
    text = format(decimal(value), "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def format_alert(candidate, reasons=None):
    lines = [
        "🎨 <b>НОВОЕ УЛУЧШЕНИЕ В TELEGRAM</b>",
        "",
        f"🎁 <b>{html.escape(candidate['collection'])} #{int(candidate['number'])}</b>",
        f"👤 Владелец: {format_owner(candidate)}",
        f"🎨 Фон: <b>{html.escape(candidate['backdrop'])}</b>",
    ]
    if candidate.get("model"):
        lines.append(f"🧩 Модель: {html.escape(candidate['model'])}")
    if candidate.get("symbol"):
        lines.append(f"🔹 Символ: {html.escape(candidate['symbol'])}")
    if reasons:
        lines.extend(("", "<b>Основание:</b>", *reasons))
    lines.extend(("", "Подарок только что улучшен внутри Telegram."))
    return "\n".join(lines)


def lowest_book_floor(book):
    prices = []
    for item in book:
        try:
            if eligible(item):
                prices.append(decimal(item.get("price"), "цена"))
        except (TypeError, ValueError):
            continue
    return min(prices) if prices else None


def collection_floor_ton(db, collection, config, secrets=None):
    """Use Portals unless MRKT floor access is explicitly enabled."""
    token = str((secrets or {}).get("swift_api_key") or "").strip()
    if token and config.get("mrkt_floor_enabled", False):
        try:
            from mrkt_watch import cached_book as mrkt_cached_book

            floor = lowest_book_floor(mrkt_cached_book(
                db, session(), token, collection=collection, config=config,
            ))
            if floor is not None:
                return floor, "MRKT"
        except (RuntimeError, ValueError) as exc:
            print(
                f"Floor коллекции улучшения {collection} в MRKT: {exc}; "
                "использую Portals",
                file=sys.stderr,
                flush=True,
            )

    from portals_watch import cached_book

    book = cached_book(
        db, session(), (secrets or {}).get("portals_token", ""),
        collection=collection, config=config,
    )
    floor = lowest_book_floor([row for row in book if row.get("name", "").casefold() == collection.casefold()])
    return floor, "Portals" if floor is not None else None


def allowed_upgrade(candidate, config, *, include_backdrop):
    if include_backdrop:
        filtered_config = config
    else:
        filtered_config = dict(config)
        filters = {
            scope: dict(groups)
            for scope, groups in (config.get("filter_lists") or {}).items()
        }
        filters["backdrops"] = {"allow": [], "deny": []}
        filtered_config["filter_lists"] = filters
    return item_allowed({
        "name": candidate.get("collection"),
        "model": candidate.get("model"),
        "backdrop": candidate.get("backdrop"),
    }, filtered_config)


def candidate_reasons(candidate, user_config):
    reasons = []
    selected = user_config.get("upgrade_backdrops", DEFAULT_UPGRADE_BACKDROPS)
    selected = {normalize_filter_value(value) for value in selected}
    backdrop = normalize_filter_value(candidate.get("backdrop"))
    if (
        feature_enabled(user_config, "dark_upgrades")
        and backdrop in selected
        and allowed_upgrade(candidate, user_config, include_backdrop=True)
    ):
        reasons.append(f"🎨 Выбранный фон: <b>{html.escape(candidate['backdrop'])}</b>")

    floor = candidate.get("collection_floor_ton")
    threshold = decimal(user_config.get("upgrade_min_floor_ton", 10))
    if (
        floor is not None
        and feature_enabled(user_config, "valuable_upgrades")
        and decimal(floor) >= threshold
        and allowed_upgrade(candidate, user_config, include_backdrop=False)
    ):
        floor_market = html.escape(str(
            candidate.get("collection_floor_market") or "Portals"
        ))
        reasons.append(
            f"💎 Floor коллекции в {floor_market}: <b>{ton_text(floor)} TON</b> "
            f"≥ {ton_text(threshold)} TON"
        )
    return reasons


def send_candidate(candidate, config, secrets, db, send=True, stats=None):
    if stats is not None:
        stats["candidates"] = stats.get("candidates", 0) + 1
    if contact_username(candidate) is None:
        if stats is not None:
            stats["no_username"] = stats.get("no_username", 0) + 1
        return 0
    delivered = 0
    link = gift_link(candidate)
    gift_id = f"{telegram_slug(candidate['collection'])}-{int(candidate['number'])}"
    for chat_id, user_config in active_profiles(config):
        if stats is not None:
            stats["profile_checks"] = stats.get("profile_checks", 0) + 1
        reasons = candidate_reasons(candidate, user_config)
        if not reasons:
            if stats is not None:
                stats["no_reason"] = stats.get("no_reason", 0) + 1
            continue
        recipient = str(chat_id if chat_id is not None else secrets["chat_id"])
        old = db.execute(
            "SELECT 1 FROM telegram_upgrade_alerts WHERE gift_slug=? AND chat_id=?",
            (gift_id, recipient),
        ).fetchone()
        if old:
            if stats is not None:
                stats["duplicate"] = stats.get("duplicate", 0) + 1
            continue
        if not send:
            print(format_alert(candidate, reasons) + "\n" + link + "\n", flush=True)
            continue
        message_id = telegram(
            dict(secrets, chat_id=recipient),
            format_alert(candidate, reasons),
            preview_url=link,
            button_url=link,
            button_text="Открыть подарок",
            callback_text="Скрыть",
            callback_data="hide:message",
        )
        db.execute(
            "INSERT OR REPLACE INTO telegram_upgrade_alerts VALUES (?, ?, ?, ?)",
            (gift_id, recipient, message_id, time.time()),
        )
        db.commit()
        record_upgrade(db, secrets, recipient, candidate, reasons, link)
        if stats is not None:
            stats["sent"] = stats.get("sent", 0) + 1
        delivered += 1
    return delivered


def run_cycle(config, secrets, db, send=True):
    ensure_tables(db)
    rows = db.execute(
        "SELECT collection, last_number FROM telegram_upgrade_heads ORDER BY collection"
    ).fetchall()
    if not rows:
        sync_catalog(db)
        rows = db.execute(
            "SELECT collection, last_number FROM telegram_upgrade_heads ORDER BY collection"
        ).fetchall()
    workers = max(1, int(config.get("dark_upgrade_workers", 12)))
    max_batch = max(1, int(config.get("dark_upgrade_max_batch", 250)))
    delivered = 0
    stats = {}
    now = time.time()
    db.execute("DELETE FROM upgrade_retries WHERE first_seen < ?", (now - 900,))
    due = db.execute(
        "SELECT collection, number, tries FROM upgrade_retries WHERE due<=? ORDER BY due LIMIT 12",
        (now,),
    ).fetchall()
    db.commit()

    def handle(name, candidates, attempts=0):
        nonlocal delivered
        check_floor = any(
            feature_enabled(profile, "valuable_upgrades") for _, profile in active_profiles(config)
        )
        floor = market = None
        if check_floor and any(contact_username(c) for c in candidates):
            try:
                floor, market = collection_floor_ton(db, name, config, secrets)
            except (RuntimeError, ValueError, requests.RequestsError) as exc:
                print(f"Floor коллекции {name} недоступен ({type(exc).__name__})",
                      file=sys.stderr, flush=True)
        for candidate in candidates:
            number = candidate["number"]
            missing = not contact_username(candidate) or (check_floor and floor is None)
            candidate.update(collection_floor_ton=floor, collection_floor_market=market)
            try:
                delivered += send_candidate(candidate, config, secrets, db, send, stats=stats)
            except (RuntimeError, requests.RequestsError) as exc:
                print(f"Уведомление об улучшении: {type(exc).__name__}", file=sys.stderr, flush=True)
                missing = True
            if missing and attempts < 2:
                delay = (120, 300)[attempts]
                db.execute(
                    "INSERT INTO upgrade_retries VALUES (?, ?, ?, ?, ?) "
                    "ON CONFLICT(collection, number) DO UPDATE SET due=excluded.due, tries=excluded.tries",
                    (name, number, time.time(), time.time() + delay, attempts + 1),
                )
            else:
                db.execute("DELETE FROM upgrade_retries WHERE collection=? AND number=?", (name, number))
            db.commit()

    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [
            pool.submit(scan_collection, name, number, max_batch)
            for name, number in rows
        ]
        for future in concurrent.futures.as_completed(futures):
            try:
                name, current, candidates = future.result()
            except RuntimeError as exc:
                print(f"Проверка улучшений: {exc}", file=sys.stderr, flush=True)
                continue
            if candidates:
                handle(name, candidates)
            db.execute(
                "UPDATE telegram_upgrade_heads SET last_number=?, checked=? WHERE collection=?",
                (current, time.time(), name),
            )
            db.commit()
    for name, number, attempts in due:
        try:
            details = telegram_details(name, number)
        except RuntimeError:
            details = {}
        if not details.get("backdrop"):
            details = {}
        handle(name, [dict(details, collection=name, number=number)], attempts)
    if due:
        print(f"Повторных проверок улучшений: {len(due)}", flush=True)
    if stats.get("candidates"):
        profiles = []
        for index, (_, user_config) in enumerate(active_profiles(config), 1):
            selected = user_config.get("upgrade_backdrops", DEFAULT_UPGRADE_BACKDROPS)
            profiles.append(
                f"профиль {index}: цвета="
                f"{'вкл' if feature_enabled(user_config, 'dark_upgrades') else 'выкл'}"
                f" ({len(selected)}), floor="
                f"{'вкл' if feature_enabled(user_config, 'valuable_upgrades') else 'выкл'}"
                f" от {ton_text(decimal(user_config.get('upgrade_min_floor_ton', 10)))} TON"
            )
        print("Настройки улучшений: " + "; ".join(profiles), flush=True)
        print(
            "Разбор улучшений: "
            f"найдено {stats.get('candidates', 0)}; "
            f"без публичного ника {stats.get('no_username', 0)}; "
            f"без подходящего основания {stats.get('no_reason', 0)} из "
            f"{stats.get('profile_checks', 0)} проверок профиля; "
            f"повторов {stats.get('duplicate', 0)}; отправлено {stats.get('sent', 0)}.",
            flush=True,
        )
    print(
        f"Проверено {len(rows)} коллекций Telegram; отправлено {delivered} уведомлений.",
        flush=True,
    )
    return delivered


def run(config, secrets, db, *, send=True, duration=None):
    sync_catalog(db)
    deadline = None if duration is None else time.monotonic() + max(1, int(duration))
    while deadline is None or time.monotonic() < deadline:
        started = time.monotonic()
        run_cycle(config, secrets, db, send)
        if deadline is None:
            return
        interval = max(10, int(config.get("dark_upgrade_poll_seconds", 60)))
        wait = min(interval - (time.monotonic() - started), deadline - time.monotonic())
        if wait > 0:
            time.sleep(wait)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--send", action="store_true")
    parser.add_argument("--duration", type=int, default=3300)
    args = parser.parse_args()
    config = json.loads((ROOT / "config.json").read_text())
    secrets = json.loads((ROOT / "secrets.json").read_text())
    with sqlite3.connect(ROOT / "settings.sqlite3", timeout=5) as settings_db:
        settings_db.execute("PRAGMA journal_mode=WAL")
        settings_db.execute("PRAGMA busy_timeout=5000")
        activate_settings(settings_db, secrets["chat_id"], secrets)
        with sqlite3.connect(ROOT / "state.sqlite3", timeout=30) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("PRAGMA busy_timeout=30000")
            run(
                config,
                secrets,
                db,
                send=args.send,
                duration=None if args.once else args.duration,
            )


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, KeyError, json.JSONDecodeError, RuntimeError) as exc:
        print(f"Не удалось запустить монитор улучшений: {exc}", file=sys.stderr)
        raise SystemExit(1)
    except KeyboardInterrupt:
        print("Монитор улучшений остановлен.")
