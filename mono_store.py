"""Private owner decisions. Supabase is durable, SQLite serves indexed listing checks."""

import time

from history_store import _request


def key(item):
    return tuple(" ".join(str(item.get(k) or "").casefold().split())
                 for k in ("name", "model", "backdrop"))


def setup(db):
    db.execute(
        "CREATE TABLE IF NOT EXISTS mono_choices (chat TEXT, collection TEXT, model TEXT, "
        "backdrop TEXT, decision TEXT, cursor TEXT, updated REAL, "
        "PRIMARY KEY(chat,collection,model,backdrop))"
    )


def approved(db, chat, item):
    if db is None or not all(key(item)):
        return False
    setup(db)
    return db.execute(
        "SELECT 1 FROM mono_choices WHERE chat=? AND collection=? AND model=? "
        "AND backdrop=? AND decision='yes'", (str(chat), *key(item)),
    ).fetchone() is not None


def restore(db, secrets):
    from datetime import datetime

    setup(db)
    chat = str(secrets["chat_id"])
    after = 0
    while True:
        reply = _request(secrets, {
            "action": "mono_read", "chat_id": chat, "after": after,
        }, writer=True)
        if not isinstance(reply, dict) or not isinstance(reply.get("rows"), list):
            return False
        rows = reply["rows"]
        with db:
            for row in rows:
                updated = datetime.fromisoformat(row["updated_at"].replace("Z", "+00:00")).timestamp()
                db.execute(
                    "INSERT OR REPLACE INTO mono_choices VALUES (?,?,?,?,?,?,?)",
                    (chat, row["collection"], row["model"], row["backdrop"],
                     row["decision"], row["cursor"], updated),
                )
        if len(rows) < 500:
            return True
        if rows[-1]["id"] <= after:
            return False
        after = rows[-1]["id"]


def vote(db, secrets, item, decision, cursor):
    chat = str(secrets["chat_id"])
    collection, model, backdrop = key(item)
    if decision not in ("yes", "no", "skip") or not all((collection, model, backdrop)):
        raise ValueError("Invalid choice")
    reply = _request(secrets, {
        "action": "mono_vote", "chat_id": chat, "collection": collection,
        "model": model, "backdrop": backdrop, "decision": decision, "cursor": cursor,
    }, writer=True)
    if not isinstance(reply, dict) or reply.get("ok") is not True:
        raise RuntimeError("Решение не подтверждено")
    with db:
        setup(db)
        db.execute(
            "INSERT OR REPLACE INTO mono_choices VALUES (?,?,?,?,?,?,?)",
            (chat, collection, model, backdrop, decision, cursor, time.time()),
        )
