"""Unauthenticated see.tg market events. No Telegram or MRKT session is passed to the reader."""
import argparse
from collections import Counter, OrderedDict
import json
import os
import queue
import re
import sqlite3
import threading
import time

from curl_cffi import CurlError, requests
from curl_cffi.const import CurlWsFlag

from bot import ROOT
from giftsniper import FreeLookup
from mrkt_watch import parse_time, process_event
from runtime_settings import activate_settings, active_config, source_enabled

URL = "wss://live.see.tg/v1/ws"
KINDS = {"listing": "Listing", "price": "ChangePrice", "sale": "Sale", "delisting": "Delisting"}
# The free search index refreshes once per minute. Ingest sales immediately
# and let new listings age in memory before spending a search on them.
INDEX_DELAY = 60
MAX_AGE = 90


def parse_event(msg):
    if not isinstance(msg, dict) or msg.get("type") != "event" or msg.get("market") != "mrkt":
        return None
    kind = KINDS.get(msg.get("event"))
    g, p = msg.get("gift"), msg.get("price")
    if not kind or not isinstance(g, dict):
        return None
    slug, num, name = g.get("slug"), g.get("num"), g.get("title")
    if (not isinstance(slug, str) or not re.fullmatch(r"[a-zA-Z0-9]{1,100}", slug)
            or not isinstance(name, str) or not name or type(num) is not int or num < 1):
        return None
    at = msg.get("at")
    if not isinstance(at, str) or not parse_time(at):
        return None
    amount = None
    if kind != "Delisting":
        if not isinstance(p, dict) or p.get("currency") not in ("gram", "ton"):
            return None
        amount = p.get("amount")
        if type(amount) is not int or not 0 < amount < 10**19:
            return None
    serial = f"{slug}-{num}"
    key = "see:" + serial.casefold()
    raw = {"id": key, "number": num, "collectionName": name,
           "salePrice": amount, "isOnSale": kind in ("Listing", "ChangePrice"),
           "telegramUrl": "https://t.me/nft/" + serial}
    for trait, dest in (("model", "modelName"), ("backdrop", "backdropName"), ("pattern", "symbolName")):
        val = g.get(trait)
        if val is not None and (not isinstance(val, str) or len(val) > 160):
            return None
        raw[dest] = val
    return {"id": f"{key}:{kind}:{at}:{amount}", "type": kind, "date": at,
            "amount": amount, "gift": raw}


class LiveFeed:
    def __init__(self):
        self.items = queue.Queue(maxsize=600)
        self.latest = OrderedDict()
        self.connected = False
        self.stop = threading.Event()
        self.counts = Counter()

    def ingest(self, event):
        key = event["gift"]["id"]
        stamp = parse_time(event["date"])
        previous = self.latest.get(key)
        if previous and (previous[0] > stamp or previous[1] == event["id"]):
            return
        self.latest[key] = (stamp, event["id"])
        self.latest.move_to_end(key)
        if len(self.latest) > 5000:
            self.latest.popitem(last=False)
        self.counts[event["type"]] += 1
        if self.items.full():
            try:
                self.items.get_nowait()
                self.counts["overflow"] += 1
            except queue.Empty:
                pass
        self.items.put_nowait(event)

    def fresh(self, event):
        last = self.latest.get(event["gift"]["id"])
        return bool(self.connected and last and last[1] == event["id"]
                    and -15 <= time.time() - last[0] <= MAX_AGE)

    def listen(self):
        delay = 5
        while not self.stop.is_set():
            ws = requests.WebSocket()
            try:
                ws.connect(URL, timeout=12, allow_redirects=False)
                hello = json.loads(ws.recv()[0])
                if hello.get("type") != "hello" or hello.get("auth", {}).get("via") != "guest":
                    print("see.tg: гостевой доступ не подтверждён", flush=True)
                    return
                events = [k for k in KINDS if k in hello.get("events", [])]
                if "listing" not in events:
                    raise RuntimeError("listing disabled")
                ws.send_str(json.dumps({"type": "subscribe", "markets": ["mrkt"], "events": events}))
                while not self.stop.is_set():
                    data, flags = ws.recv()
                    if flags & CurlWsFlag.CLOSE:
                        if ws.close_code in (4401, 4403, 4429):
                            print(f"see.tg: подключение остановлено ({ws.close_code})", flush=True)
                            return
                        break
                    if not flags & CurlWsFlag.TEXT:
                        continue
                    msg = json.loads(data)
                    if msg.get("type") == "subscribed":
                        if msg.get("markets") != ["mrkt"] or "listing" not in msg.get("events", []):
                            return
                        self.connected = True
                        print("MRKT через see.tg: гостевая подписка подтверждена", flush=True)
                    elif msg.get("type") in ("error", "kind_disabled", "kind_enabled"):
                        raise RuntimeError("subscription changed")
                    elif self.connected and (event := parse_event(msg)):
                        delay = 5
                        self.ingest(event)
            except (CurlError, RuntimeError, OSError, TypeError, ValueError, AttributeError) as exc:
                print(f"see.tg: перерыв в потоке ({type(exc).__name__})", flush=True)
            finally:
                self.connected = False
                self.latest.clear()
                if not ws.closed:
                    ws.terminate()
            self.stop.wait(delay)
            delay = min(delay * 2, 300)


def run(config, secrets, db, *, duration, send, free_key=""):
    if send and not free_key.strip():
        print("MRKT: нет бесплатного ключа GiftSniper, поиск выключен", flush=True)
        return Counter()
    lookup = FreeLookup(db, free_key) if send else None
    feed = LiveFeed()
    pending = OrderedDict()
    deadline = time.monotonic() + duration
    report = time.monotonic() + 30
    owner = str(secrets["chat_id"])
    def profiles(base):
        return [(owner, active_config(base))]

    def current(event, chat_id):
        return (chat_id == owner and feed.fresh(event)
                and source_enabled(active_config(config), "mrkt"))

    thread = None
    try:
        while time.monotonic() < deadline:
            if not source_enabled(active_config(config), "mrkt"):
                if thread:
                    feed.stop.set()
                    thread = None
                    feed = LiveFeed()
                    pending.clear()
                time.sleep(min(5, max(0, deadline - time.monotonic())))
                continue
            if thread is None:
                thread = threading.Thread(target=feed.listen, daemon=True)
                thread.start()
            if not thread.is_alive():
                break
            if time.monotonic() >= report:
                print(f"MRKT через see.tg: {dict(feed.counts)}, очередь={feed.items.qsize()}", flush=True)
                report = time.monotonic() + 60
            due = next(iter(pending.values()), None)
            if due and due[0] <= time.monotonic():
                _, (_, event) = pending.popitem(last=False)
            else:
                try:
                    event = feed.items.get(timeout=1)
                except queue.Empty:
                    continue
                key = event["gift"]["id"]
                pending.pop(key, None)
                if (lookup and event["type"] in ("Listing", "ChangePrice")
                        and lookup.available() and feed.fresh(event)):
                    wait = max(0, INDEX_DELAY - (time.time() - parse_time(event["date"])))
                    pending[key] = (time.monotonic() + wait, event)
                    if len(pending) > 5000:
                        pending.popitem(last=False)
                    continue
            stale = event["type"] in ("Listing", "ChangePrice") and (
                not current(event, owner) or (lookup and not lookup.available()))
            try:
                delivered = process_event(event, config, secrets, db, None, "", send,
                                          is_current=current,
                                          resolve_link=lookup.resolve if lookup else None,
                                          profiles_for_event=(lambda _: []) if stale else profiles)
                feed.counts["sent"] += int(delivered)
            except (RuntimeError, ValueError, TypeError, KeyError, OSError, sqlite3.Error, CurlError) as exc:
                db.rollback()
                feed.counts["failed"] += 1
                print(f"MRKT: событие пропущено ({type(exc).__name__})", flush=True)
    finally:
        feed.stop.set()
        print(f"MRKT через see.tg: {dict(feed.counts)}", flush=True)
    return feed.counts


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--send", action="store_true")
    parser.add_argument("--duration", type=int, default=3300)
    args = parser.parse_args()
    base = json.loads((ROOT / "config.json").read_text())
    base.update(mrkt_enabled=False, mrkt_floor_enabled=False)
    secrets = json.loads((ROOT / "secrets.json").read_text())
    secrets.pop("swift_api_key", None)
    with sqlite3.connect(ROOT / "settings.sqlite3", timeout=10) as settings, \
            sqlite3.connect(ROOT / "state.sqlite3" if args.send else ":memory:", timeout=30) as db:
        settings.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA journal_mode=WAL")
        activate_settings(settings, secrets["chat_id"], secrets)
        run(base, secrets, db, duration=args.duration, send=args.send,
            free_key=os.environ.pop("GIFTSNIPER_FREE_KEY", ""))


if __name__ == "__main__":
    main()
