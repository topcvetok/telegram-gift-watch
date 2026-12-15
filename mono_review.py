"""On-demand review of catalogue colour combinations in one Telegram photo card."""

import hashlib
import html
import io
import json
import re
import sqlite3
from functools import lru_cache
from urllib.parse import quote

from curl_cffi import requests
from PIL import Image, ImageOps

import mono_store
from monochrome import image_colors, similarity

CATALOG = "https://api.changes.tg"
FIRST = "Spring Basket", "Nocturne", "Moonstone"


@lru_cache(maxsize=32)
def catalog(path):
    response = requests.get(CATALOG + path, timeout=6)
    if response.status_code != 200:
        raise RuntimeError("Каталог недоступен")
    data = response.json()
    if not isinstance(data, list) or not data:
        raise ValueError("Пустой каталог")
    return data


@lru_cache(maxsize=8)
def artwork(name, model, document):
    path = (f"/document/{document}" if document and str(document).isdigit() else
            f"/model/{quote(name, safe='')}/{quote(model, safe='')}")
    response = requests.get(CATALOG + path + ".png?size=256", timeout=6)
    if response.status_code != 200 or len(response.content) > 1024 * 1024:
        raise RuntimeError("Модель недоступна")
    # Use a small palette for ranking and retain larger artwork for the card.
    with Image.open(io.BytesIO(response.content), formats=["PNG"]) as source:
        if max(source.size) > 512:
            raise ValueError("unexpected image size")
        thumb = source.convert("RGBA")
        thumb.thumbnail((128, 128))
        buf = io.BytesIO()
        thumb.save(buf, "PNG")
    return response.content, image_colors(buf.getvalue())


def rgb(value):
    return tuple((int(value) >> shift) & 255 for shift in (16, 8, 0))


def card_image(data, colors):
    # Telegram's backdrop is a radial gradient. The symbol varies by serial number.
    canvas = ImageOps.colorize(Image.radial_gradient("L").resize((640, 640)), *colors)
    with Image.open(io.BytesIO(data), formats=["PNG"]) as source:
        sprite = source.convert("RGBA")
        scale = 492 / max(sprite.size)
        sprite = sprite.resize(tuple(round(x * scale) for x in sprite.size), Image.Resampling.LANCZOS)
        canvas.paste(sprite, ((640 - sprite.width) // 2, (640 - sprite.height) // 2), sprite)
    output = io.BytesIO()
    canvas.save(output, "JPEG", quality=94)
    return output.getvalue()


def ranked(gift, entry):
    name = entry["name"]
    data, palette = artwork(gift, name, entry.get("documentId"))
    backgrounds = catalog("/backdrops/" + quote(gift, safe=""))
    options = []
    for bg in backgrounds:
        colors = (rgb(bg["centerColor"]), rgb(bg["edgeColor"]))
        score = similarity(palette, colors)
        item = {"name": gift, "model": entry.get("telegramName") or name, "backdrop": bg["name"]}
        options.append((item, score, colors))
    options.sort(key=lambda x: -x[1])
    return data, options


def initial():
    gifts = catalog("/gifts")
    g = gifts.index(FIRST[0]) if FIRST[0] in gifts else 0
    models = catalog("/models/" + quote(gifts[g], safe=""))
    m = next((i for i, row in enumerate(models) if row["name"] == FIRST[1]), 0)
    return g, m


def cursor_for(item, pos):
    digest = hashlib.sha256(json.dumps(mono_store.key(item)).encode()).hexdigest()[:16]
    return ".".join(map(str, (*pos, digest)))


def unpack(cursor):
    g, m, b, digest = cursor.split(".")
    return int(g), int(m), int(b)


def at(pos):
    g, m, b = pos
    gift = catalog("/gifts")[g]
    models = catalog("/models/" + quote(gift, safe=""))
    data, options = ranked(gift, models[m])
    item, score, colors = options[b]
    return item, score, card_image(data, colors), cursor_for(item, pos)


def next_card(db, chat, cursor=None, *, more=False, next_model=False):
    """Cover every model, offering its three nearest backdrops first."""
    mono_store.setup(db)
    gifts = catalog("/gifts")
    if cursor:
        g, m, b = unpack(cursor)
        if not more and b >= 3 and (g, m) == initial() and at((g, m, b))[0]["backdrop"] == FIRST[2]:
            b = -1
        b += 1
        if next_model or (not more and b >= 3):
            m, b = m + 1, 0
    else:
        g, m = initial()
        b = 0
    for _ in range(20):
        gift = gifts[g % len(gifts)]
        models = catalog("/models/" + quote(gift, safe=""))
        if m >= len(models):
            g, m, b = (g + 1) % len(gifts), 0, 0
            continue
        try:
            data, options = ranked(gift, models[m])
        except (OSError, ValueError, RuntimeError, requests.exceptions.RequestException):
            # Skip an unavailable model but do not hammer a failed image service.
            if _ >= 2:
                raise
            m, b, more = m + 1, 0, False
            continue
        if not cursor and (gift, models[m]["name"]) == FIRST[:2]:
            b = next((i for i, x in enumerate(options) if x[0]["backdrop"] == FIRST[2]), 0)
        limit = len(options) if more or not cursor else min(3, len(options))
        for index in range(b, limit):
            item, score, colors = options[index]
            seen = db.execute(
                "SELECT 1 FROM mono_choices WHERE chat=? AND collection=? AND model=? AND backdrop=?",
                (str(chat), *mono_store.key(item)),
            ).fetchone()
            if not seen:
                return item, score, card_image(data, colors), cursor_for(item, (g, m, index))
        m, b, more, cursor = m + 1, 0, False, "continue"
    raise RuntimeError("Не нашлось новых вариантов")


def display(secrets, card, *, message_id=None, note="", count=0):
    item, score, image, cursor = card
    def button(label, action):
        return {"text": label, "callback_data": f"mono:{action}:{cursor}"}

    caption = (
        "<b>Считать монохромом?</b>\n\n"
        f"{html.escape(item['name'])} · <b>{html.escape(item['model'])}</b>\n"
        f"Фон <b>{html.escape(item['backdrop'])}</b> · сходство ≈ {score:.0f}%\n\n"
        "«Да» разрешает эту пару для всех номеров. «Нет» исключает её. "
        "Ценовые фильтры остаются в силе.\n\n"
        f"Одобрено {count} · /mono для продолжения"
    )
    if note:
        caption += "\n" + html.escape(note)
    keys = [[button("✅ Да", "yes"), button("❌ Нет", "no"), button("Пропустить", "skip")],
            [button("Ещё фон", "more"), button("Другая модель", "next"), button("Пауза", "pause")]]
    if note:
        keys.append([button("↶ Изменить прошлый ответ", "undo")])
    form = {"chat_id": str(secrets["chat_id"]),
            "reply_markup": json.dumps({"inline_keyboard": keys}, ensure_ascii=False)}
    if message_id:
        method = "editMessageMedia"
        form["message_id"] = str(message_id)
        form["media"] = json.dumps({"type": "photo", "media": "attach://photo",
                                    "caption": caption, "parse_mode": "HTML"}, ensure_ascii=False)
    else:
        method = "sendPhoto"
        form.update(caption=caption, parse_mode="HTML")
    from curl_cffi import CurlMime
    mime = CurlMime()
    try:
        for name, value in form.items():
            mime.addpart(name=name, data=value.encode())
        mime.addpart(name="photo", filename="gift.jpg", content_type="image/jpeg", data=image)
        result = requests.post(
            f"https://api.telegram.org/bot{secrets['bot_token']}/{method}",
            multipart=mime, timeout=15,
        ).json()
    finally:
        mime.close()
    if result.get("ok") is not True:
        raise RuntimeError("Telegram не принял карточку")
    return result["result"]["message_id"]


def state(db, chat):
    mono_store.setup(db)
    db.execute(
        "CREATE TABLE IF NOT EXISTS mono_panel (chat TEXT PRIMARY KEY, message INTEGER, "
        "cursor TEXT, previous TEXT)"
    )
    row = db.execute("SELECT message,cursor,previous FROM mono_panel WHERE chat=?", (chat,)).fetchone()
    return row or (None, None, None)


def remember(db, chat, message, cursor, previous):
    with db:
        db.execute("INSERT OR REPLACE INTO mono_panel VALUES (?,?,?,?)", (chat, message, cursor, previous))


def count_yes(db, chat):
    return db.execute(
        "SELECT count(*) FROM mono_choices WHERE chat=? AND decision='yes'", (chat,)
    ).fetchone()[0]


def start(db, secrets):
    chat = str(secrets["chat_id"])
    _, cursor, previous = state(db, chat)
    if not mono_store.restore(db, secrets):
        raise RuntimeError("Ответы недоступны")
    if cursor:
        try:
            card = at(unpack(cursor))
            if card[3] != cursor:
                cursor = None
        except IndexError:
            cursor = None
    if not cursor:
        row = db.execute(
            "SELECT cursor FROM mono_choices WHERE chat=? ORDER BY updated DESC LIMIT 1", (chat,)
        ).fetchone()
        previous = row[0] if row else None
        card = next_card(db, chat, previous)
    mid = display(secrets, card, count=count_yes(db, chat),
                  note="Продолжаем разбор" if previous else "")
    remember(db, chat, mid, card[3], previous)


def callback(db, secrets, query, api):
    chat = str(secrets["chat_id"])
    message = query["message"]
    mid = message["message_id"]
    active, current, previous = state(db, chat)
    parsed = re.fullmatch(r"mono:(yes|no|skip|more|next|pause|undo|resume):(\d{1,4}\.\d{1,4}\.\d{1,4}\.[0-9a-f]{16})",
                          query.get("data", ""))
    def answer(text):
        api(secrets, "answerCallbackQuery", {"callback_query_id": query["id"], "text": text})

    if not parsed or (active and (mid != active or parsed[2] != current)):
        answer("Карточка устарела. Для продолжения напиши /mono")
        return
    action, cursor = parsed.groups()
    if action == "pause":
        answer("Разбор на паузе")
        api(secrets, "editMessageReplyMarkup", {
            "chat_id": chat, "message_id": mid,
            "reply_markup": {"inline_keyboard": [[{"text": "Продолжить разбор",
                                                  "callback_data": "mono:resume:" + cursor}]]},
        })
        remember(db, chat, mid, cursor, previous)
        return
    answer("Открываю карточку…" if action in ("resume", "undo", "more", "next") else "Сохраняю ответ…")
    card = at(unpack(cursor))
    if card[3] != cursor:
        remember(db, chat, None, None, None)
        raise ValueError("Каталог изменился")
    note = ""
    if action == "undo":
        if not previous:
            raise ValueError("Нет предыдущего ответа")
        card = at(unpack(previous))
        if card[3] != previous:
            raise ValueError("Каталог изменился")
        previous = None
    elif action != "resume":
        if action in ("yes", "no", "skip"):
            mono_store.vote(db, secrets, card[0], action, cursor)
            previous = cursor
            label = {"yes": "Одобрено", "no": "Отклонено", "skip": "Пропущено"}[action]
            note = f"{label} · {card[0]['model']} / {card[0]['backdrop']}"
        card = next_card(db, chat, cursor, more=action == "more", next_model=action == "next")
    if previous and not note:
        note = "Можно изменить прошлый ответ"
    display(secrets, card, message_id=mid, note=note, count=count_yes(db, chat))
    remember(db, chat, mid, card[3], previous)


def handle(db, secrets, api, query=None):
    try:
        if query:
            callback(db, secrets, query, api)
        else:
            start(db, secrets)
    except (RuntimeError, ValueError, KeyError, TypeError, IndexError, OSError,
            sqlite3.Error, requests.exceptions.RequestException):
        api(secrets, "sendMessage", {
            "chat_id": secrets["chat_id"],
            "text": "Не удалось обновить разбор. Повтори действие или напиши /mono для продолжения.",
        })
