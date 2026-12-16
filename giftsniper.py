"""Resolve at most two qualifying MRKT offers per UTC day on GiftSniper's free tier."""
import json
import re
import time
from decimal import Decimal

from curl_cffi import requests

API = "https://giftsniper.com/api/v1/"
DIRECT = re.compile(
    r"https://t\.me/mrkt/app\?startapp=(?:gift|feed)?"
    r"(?:[a-fA-F0-9]{32}|[a-fA-F0-9]{8}(?:-[a-fA-F0-9]{4}){3}-[a-fA-F0-9]{12})"
)


def direct_link(value):
    return value if isinstance(value, str) and DIRECT.fullmatch(value) else None


def free_plan(info):
    return (info.get("plan") in ("free", "basic") and info.get("units") == 25
            and type(info.get("units_left")) is int and 0 <= info["units_left"] <= 25)


def matching_link(data, coll, item):
    if (data.get("coll") != coll or data.get("currency") != "TON"
            or not isinstance(data.get("lots"), list)):
        return None
    matches = [
        lot for lot in data["lots"] if isinstance(lot, dict)
        and lot.get("market") == "mrkt" and type(lot.get("n")) is int
        and lot["n"] == item["gift_num"]
    ]
    if len(matches) != 1:
        return None
    lot = matches[0]
    if (type(lot.get("price")) not in (int, Decimal) or lot["price"] != item["price"]
            or lot.get("locked_until") or lot.get("premarket")
            or any(lot.get(k) != item[k] for k in ("model", "backdrop", "symbol") if item.get(k))):
        return None
    return direct_link(lot.get("url"))


class FreeLookup:
    def __init__(self, db, key):
        self.db = db
        self.key = key.strip()
        self.blocked_until = 0
        self.next_call = 0
        self.collections = {}
        db.execute(
            "CREATE TABLE IF NOT EXISTS free_mrkt_lookups ("
            "day INTEGER, gift TEXT, price TEXT, PRIMARY KEY(day, gift, price))"
        )

    def available(self):
        if not self.key or time.time() < self.blocked_until:
            return False
        return self.db.execute(
            "SELECT count(*) FROM free_mrkt_lookups WHERE day=?", (int(time.time() // 86400),)
        ).fetchone()[0] < 2

    def _get(self, endpoint, **params):
        time.sleep(max(0, self.next_call - time.monotonic()))
        try:
            response = requests.get(API + endpoint, params=params, headers={"x-api-key": self.key},
                                    allow_redirects=False, timeout=6)
            if response.status_code != 200:
                status = response.status_code
                if status in (401, 402, 403):
                    self.key = ""
                delay = response.headers.get("Retry-After", "")
                self.blocked_until = time.time() + max(300, int(delay) if delay.isdigit() else 0)
                print(f"GiftSniper: HTTP {status}, поиск приостановлен", flush=True)
                return {}
            result = json.loads(response.content, parse_float=Decimal)
            if isinstance(result, dict) and result.get("ok") is True:
                return result
        except (requests.RequestsError, ValueError, OSError):
            pass
        finally:
            self.next_call = time.monotonic() + 1.05
        self.blocked_until = time.time() + 300
        print("GiftSniper: нет ответа или неверный формат", flush=True)
        return {}

    def resolve(self, item, current):
        if (not self.available() or not current() or not item.get("model")
                or not item.get("backdrop") or not item.get("gift_num")):
            return None
        day = int(time.time() // 86400)
        args = (day, item["gift_id"], str(item["price"].normalize()))
        if self.db.execute(
            "SELECT 1 FROM free_mrkt_lookups WHERE day=? AND gift=? AND price=?", args
        ).fetchone():
            return None
        # The zero-cost endpoint guards against an accidental paid key or a used-up quota.
        info = self._get("me")
        if not info:
            return None
        if not free_plan(info):
            self.key = ""
            print("GiftSniper: бесплатный тариф не подтверждён, поиск отключён", flush=True)
            return None
        if info["units_left"] < (10 if self.collections else 11):
            self.blocked_until = (day + 1) * 86400
            print("GiftSniper: недостаточно бесплатных единиц до следующих суток UTC", flush=True)
            return None
        if not self.collections:
            rows = self._get("collections").get("collections")
            if not isinstance(rows, list):
                return None
            for row in rows:
                if isinstance(row, dict) and isinstance(row.get("name"), str) and isinstance(row.get("coll"), str):
                    name = row["name"].casefold()
                    self.collections[name] = row["coll"] if name not in self.collections else None
        coll = self.collections.get(item["name"].casefold())
        if not coll or not current() or day != int(time.time() // 86400):
            return None
        # Commit before the HTTP request. Timeouts and restarts must not cause retries.
        reserved = self.db.execute(
            "INSERT OR IGNORE INTO free_mrkt_lookups SELECT ?,?,? "
            "WHERE (SELECT count(*) FROM free_mrkt_lookups WHERE day=?) < 2", (*args, day)
        ).rowcount
        self.db.commit()
        if not reserved:
            return None
        result = self._get("search", coll=coll, markets="mrkt", models=item["model"],
                           backdrops=item["backdrop"], sort="newest", limit=500)
        url = matching_link(result, coll, item)
        print("GiftSniper: " + ("ссылка найдена" if url else "точное совпадение не найдено"), flush=True)
        return url


if __name__ == "__main__":
    import getpass
    import sqlite3
    import subprocess
    import sys

    if not sys.stdin.isatty():
        raise SystemExit("Для скрытого ввода открой файл connect_giftsniper.command в Терминале.")
    repo = subprocess.check_output(
        ["gh", "repo", "view", "--json", "nameWithOwner", "--jq", ".nameWithOwner"], text=True
    ).strip()
    if repo.casefold() != "topcvetok/telegram-gift-watch":
        raise SystemExit("Не удалось подтвердить репозиторий бота.")
    print(f"Бесплатный ключ будет проверен в GiftSniper и сохранён как секрет GitHub в {repo}.")
    key = getpass.getpass("Вставь бесплатный ключ GiftSniper и нажми Enter. Символы скрыты. ").strip()
    if not key or not key.isascii() or not key.isprintable():
        raise SystemExit("Ключ не введён или содержит недопустимые символы.")
    with sqlite3.connect(":memory:") as db:
        info = FreeLookup(db, key)._get("me")
    if not free_plan(info):
        raise SystemExit("Бесплатный тариф на 25 единиц не подтверждён. Ключ не сохранён.")
    subprocess.run(["gh", "secret", "set", "GIFTSNIPER_FREE_KEY", "--repo", repo],
                   input=key, text=True, check=True)
    print("Ключ сохранён. После включения MRKT в Mini App поиск начнётся со следующего запуска бота.")
