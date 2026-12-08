"""One-worker, dry-run-first Telegram Business reply timer; Python 3.11+."""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import sqlite3
import time
from dataclasses import dataclass, field
from pathlib import Path
from urllib.request import Request, urlopen

UPDATE_TYPES = ["business_connection", "business_message", "deleted_business_messages"]


@dataclass(frozen=True)
class Config:
    owner_id: int
    connection_id: str
    replies: dict[int, str]
    delay: int = 600
    max_incoming_age: int = 3600
    arm_from: int = 0
    notify_owner: bool = False
    labels: dict[int, str] = field(default_factory=dict)

    @classmethod
    def from_file(cls, path: str) -> Config:
        raw = json.loads(Path(path).read_text())
        if set(raw) - {"owner_id", "connection_id", "replies", "arm_from", "notify_owner", "labels"}:
            raise ValueError("Unknown configuration key")
        replies = {int(k): v.strip() for k, v in raw["replies"].items()}
        if not replies or any(k <= 0 or not v or len(v) > 400 for k, v in replies.items()):
            raise ValueError("Configure explicit positive private chat IDs and 1–400 character replies")
        owner = int(raw["owner_id"])
        cid = str(raw["connection_id"]).strip()
        if owner <= 0 or not cid or owner in replies:
            raise ValueError("Configure the business owner and a dedicated connection; exclude self")
        labels = {int(k): str(v).strip() for k, v in raw.get("labels", {}).items()}
        if set(labels) - set(replies) or any(not v or len(v) > 40 or "\n" in v for v in labels.values()):
            raise ValueError("Labels must be short, single-line aliases for explicitly allowed chats")
        notify = raw.get("notify_owner", False)
        if not isinstance(notify, bool):
            raise ValueError("notify_owner must be true or false")
        return cls(owner, cid, replies, arm_from=int(raw.get("arm_from", 0)),
                   notify_owner=notify, labels=labels)


class State:
    def __init__(self, path: str, cfg: Config):
        self.cfg = cfg
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS chats(
          id INTEGER PRIMARY KEY,
          last_at INTEGER NOT NULL DEFAULT 0,
          last_id INTEGER NOT NULL DEFAULT 0,
          due INTEGER,
          target INTEGER,
          generation INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS manual_replies(chat INTEGER PRIMARY KEY, at INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS decisions(
          chat INTEGER NOT NULL, generation INTEGER NOT NULL, status TEXT NOT NULL,
          at INTEGER NOT NULL, PRIMARY KEY(chat,generation)
        );
        """)
        key = f"{cfg.owner_id}:{cfg.connection_id}"
        with self.db:
            row = self.db.execute("SELECT v FROM meta WHERE k='identity'").fetchone()
            if row and row[0] != key:
                raise ValueError("Use a fresh state database for a different connection")
            self.db.execute("INSERT OR IGNORE INTO meta VALUES('identity',?)", (key,))


    @property
    def offset(self) -> int:
        row = self.db.execute("SELECT v FROM meta WHERE k='offset'").fetchone()
        return int(row[0]) if row else 0

    def ingest(self, updates: list[dict], now: int) -> None:
        with self.db:
            cursor = self.offset
            for u in sorted(updates, key=lambda a: a["update_id"]):
                uid = u["update_id"]
                if uid < cursor:
                    continue
                self._apply(u, now)
                cursor = uid + 1
            self.db.execute("INSERT INTO meta VALUES('offset',?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (str(cursor),))

    def _apply(self, update: dict, now: int) -> None:
        cfg = self.cfg
        bc = update.get("business_connection")
        if isinstance(bc, dict) and bc.get("id") == cfg.connection_id:
            if not bc.get("is_enabled", False) or not bc.get("rights", {}).get("can_reply"):
                self.db.execute("UPDATE chats SET due=NULL,target=NULL")
            return
        deletion = update.get("deleted_business_messages")
        if isinstance(deletion, dict) and deletion.get("business_connection_id") == cfg.connection_id:
            chat = deletion.get("chat", {}).get("id")
            if chat in cfg.replies:
                row = self.db.execute("SELECT target FROM chats WHERE id=?", (chat,)).fetchone()
                if row and row["target"] in deletion.get("message_ids", []):
                    self.db.execute("UPDATE chats SET due=NULL,target=NULL WHERE id=?", (chat,))
            return
        m = update.get("business_message")
        if not isinstance(m, dict) or m.get("business_connection_id") != cfg.connection_id:
            return
        chat = m.get("chat", {})
        cid, mid, when = chat.get("id"), m.get("message_id"), m.get("date")
        if chat.get("type") != "private" or cid not in cfg.replies:
            return
        if not isinstance(mid, int) or mid <= 0 or not isinstance(when, int):
            return
        sender = m.get("from", {})
        if sender.get("id") not in (cfg.owner_id, cid):
            return
        self.db.execute("INSERT OR IGNORE INTO chats(id) VALUES(?)", (cid,))
        old = self.db.execute("SELECT * FROM chats WHERE id=?", (cid,)).fetchone()
        if (when, mid) <= (old["last_at"], old["last_id"]):
            return
        self.db.execute("UPDATE chats SET last_at=?,last_id=? WHERE id=?", (when, mid, cid))
        if sender.get("id") == cfg.owner_id or m.get("sender_business_bot"):
            if sender.get("id") == cfg.owner_id and not m.get("sender_business_bot"):
                self.db.execute(
                    "INSERT INTO manual_replies VALUES(?,?) ON CONFLICT(chat) DO UPDATE SET at=max(at,excluded.at)",
                    (cid,when),
                )
            self.db.execute("UPDATE chats SET due=NULL,target=NULL WHERE id=?", (cid,))
            return
        # Treat history/backlogs conservatively; only nonempty text/caption is actionable.
        if when < cfg.arm_from or now - when > cfg.max_incoming_age or when > now + 30:
            return
        if not str(m.get("text") or m.get("caption") or "").strip():
            return
        if old["due"] is None:
            self.db.execute("UPDATE chats SET due=?,target=?,generation=generation+1 WHERE id=?", (when+cfg.delay,mid,cid))
        else:
            # One deadline per unanswered burst; reply to the latest eligible message.
            self.db.execute("UPDATE chats SET target=? WHERE id=?", (mid,cid))

    def due(self, now: int) -> list[sqlite3.Row]:
        return self.db.execute(
            "SELECT id,due,target,generation,last_at FROM chats WHERE due <= ? ORDER BY due", (now,)
        ).fetchall()

    def followups(self) -> list[dict]:
        rows=self.db.execute("""
            SELECT d.chat, max(d.at) AS at FROM decisions d
            LEFT JOIN manual_replies m ON m.chat=d.chat
            WHERE d.status='sent' AND (m.at IS NULL OR m.at < d.at)
            GROUP BY d.chat ORDER BY at DESC
        """).fetchall()
        return [{"chat": self.cfg.labels.get(r["chat"], str(r["chat"])), "sent_at": r["at"]}
                for r in rows if r["chat"] in self.cfg.replies]

    def claim(self, row: sqlite3.Row, now: int, status: str) -> bool:
        with self.db:
            cur = self.db.execute(
                "UPDATE chats SET due=NULL,target=NULL WHERE id=? AND generation=? AND target=? AND due=?",
                (row["id"],row["generation"],row["target"],row["due"]),
            )
            if cur.rowcount != 1:
                return False
            self.db.execute("INSERT INTO decisions VALUES(?,?,?,?)", (row["id"],row["generation"],status,now))
            return True

    def outcome(self, row: sqlite3.Row, status: str) -> None:
        with self.db:
            self.db.execute("UPDATE decisions SET status=? WHERE chat=? AND generation=?",
                            (status,row["id"],row["generation"]))


class ApiError(Exception):
    pass


class Telegram:
    def __init__(self, token: str):
        if not token or ":" not in token or any(x in token for x in "/?# "):
            raise ValueError("Set TELEGRAM_BOT_TOKEN in your environment")
        self.base = f"https://api.telegram.org/bot{token}/"

    def call(self, method: str, **payload):
        req = Request(self.base+method, data=json.dumps(payload).encode(),
                      headers={"Content-Type":"application/json"})
        try:
            with urlopen(req, timeout=22) as response:
                obj = json.load(response)
            if obj.get("ok"):
                return obj["result"]
        except Exception as exc:
            # Do not log request URL, response body, token, or message content.
            raise ApiError(f"{method} failed: {type(exc).__name__}") from None
        raise ApiError(f"{method} was rejected")


def is_right_connection(bc: dict, cfg: Config, need_reply: bool) -> bool:
    return (bc.get("id")==cfg.connection_id and bc.get("user",{}).get("id")==cfg.owner_id
            and bc.get("is_enabled") is True
            and (not need_reply or bc.get("rights",{}).get("can_reply") is True))


def poll(api, state: State, timeout: int) -> int:
    batch = api.call("getUpdates", offset=state.offset, timeout=timeout, limit=100,
                     allowed_updates=UPDATE_TYPES)
    state.ingest(batch, int(time.time()))
    return len(batch)


def drain(api, state: State) -> bool:
    # Bounded drain: if a busy feed won't become quiet, defer instead of sending.
    for _ in range(20):
        if not poll(api, state, 0):
            return True
    return False


def tick(api, state: State, live: bool) -> list[str]:
    results: list[str] = []
    if not drain(api,state):
        return results
    now = int(time.time())
    for slot in state.due(now):
        cid = slot["id"]
        cfg = state.cfg
        if cid not in cfg.replies or now-slot["due"] > cfg.max_incoming_age:
            if state.claim(slot,now,"expired_or_unlisted"): results.append("expired_or_unlisted")
            continue
        if not live:
            if state.claim(slot,now,"would_reply"): results.append("would_reply")
            continue
        bc=api.call("getBusinessConnection",business_connection_id=cfg.connection_id)
        if not is_right_connection(bc,cfg,True):
            if state.claim(slot,now,"permission_denied"): results.append("permission_denied")
            continue
        # Pull the newest updates again right before claiming, after checking privileges.
        if not drain(api,state):
            break
        now=int(time.time())
        if not state.claim(slot,now,"dispatching"):
            continue
        try:
            api.call("sendMessage",business_connection_id=cfg.connection_id,chat_id=cid,
                     text=cfg.replies[cid],reply_parameters={"message_id":slot["target"]},
                     link_preview_options={"is_disabled":True})
        except ApiError:
            # Ambiguous failures and crashes are never automatically retried.
            state.outcome(slot,"send_failed_or_uncertain")
            results.append("send_failed_or_uncertain")
        else:
            state.outcome(slot,"sent")
            results.append("sent")
            if cfg.notify_owner:
                alias=cfg.labels.get(cid,str(cid))
                try:
                    # An ordinary bot DM to the owner, not a business-account send.
                    # Never forward the other person's message or the reply text.
                    api.call("sendMessage",chat_id=cfg.owner_id,
                             text=f"پیگیری تلگرام: برای «{alias}» پاسخ خودکار فرستادم. چت اصلی هنوز نیاز به بررسی تو داره.")
                except ApiError:
                    # Keep the durable follow-up; don't retry ambiguous notices.
                    results.append("owner_notice_failed")
                else:
                    results.append("owner_notified")
    return results


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config",default="config.json")
    parser.add_argument("--state",default=None)
    parser.add_argument("--live",action="store_true",help="Send only explicitly approved preset replies")
    parser.add_argument("--followups",action="store_true",help="List durable follow-ups without connecting to Telegram")
    args=parser.parse_args()
    cfg=Config.from_file(args.config)
    if args.followups:
        path=args.state or "guard-live.sqlite"
        if not os.path.isfile(path):
            parser.exit(0,"[]\n")
        print(json.dumps(State(path,cfg).followups(),ensure_ascii=False))
        return
    if args.live and (os.getenv("TELEGRAM_ENABLE_LIVE")!="YES_I_APPROVED" or cfg.arm_from<=0):
        parser.error("Live needs explicit approval and an arm_from Unix timestamp")
    os.umask(0o077)
    path=args.state or ("guard-live.sqlite" if args.live else "guard-dry.sqlite")
    lock=open(path+".lock","a")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        parser.exit(2,"A worker already owns this state file\n")
    state=State(path,cfg)
    api=Telegram(os.environ.get("TELEGRAM_BOT_TOKEN",""))
    bc=api.call("getBusinessConnection",business_connection_id=cfg.connection_id)
    if not is_right_connection(bc,cfg,args.live):
        parser.exit(2,"Business connection/owner/rights were not verified\n")
    print("LIVE" if args.live else "DRY RUN — will not send",flush=True)
    while True:
        try:
            pending=state.db.execute("SELECT min(due) FROM chats").fetchone()[0]
            seconds=15 if pending is None else min(15,max(0,pending-int(time.time())))
            poll(api,state,seconds)
            if state.due(int(time.time())):
                for outcome in tick(api,state,args.live):
                    print(outcome,flush=True)
        except ApiError as e:
            print(e,flush=True)
            time.sleep(8)
        except KeyboardInterrupt:
            return


if __name__=="__main__":
    main()
