import contextlib
import json
import os
import sqlite3
import time
from pathlib import Path


HOME = Path(os.environ.get("AGDEV_STORE") or Path(os.environ["LOCALAPPDATA"]) / "AntigravityDevController")
DB = HOME / "progress.sqlite3"
GROUP = "local-persistent-development"
DEFAULT_LIMITS = {"calls": 120, "minutes": 180, "stalls": 3, "retries": 2}


def encode(obj):
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


@contextlib.contextmanager
def connection(write=False):
    db = sqlite3.connect(DB, isolation_level=None, timeout=8)
    try:
        if write:
            db.execute("BEGIN IMMEDIATE")
        yield db
        if write:
            db.commit()
    finally:
        db.close()


def initialize():
    HOME.mkdir(parents=True, exist_ok=True)
    with connection() as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.executescript("""
            CREATE TABLE IF NOT EXISTS runs(
                id TEXT PRIMARY KEY, root TEXT NOT NULL, conv TEXT, status TEXT NOT NULL, data TEXT NOT NULL
            );
            CREATE UNIQUE INDEX IF NOT EXISTS active_root ON runs(root) WHERE status != 'stopped';
            CREATE UNIQUE INDEX IF NOT EXISTS owned_chat ON runs(conv) WHERE conv IS NOT NULL AND status != 'stopped';
            CREATE TABLE IF NOT EXISTS events(
                n INTEGER PRIMARY KEY, stamp REAL NOT NULL, run TEXT NOT NULL, kind TEXT NOT NULL, data TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS run_events ON events(run,n);
            CREATE TABLE IF NOT EXISTS retired(conv TEXT PRIMARY KEY,run TEXT NOT NULL,lastInput TEXT NOT NULL);
        """)


def load(db, rid):
    row = db.execute("SELECT data FROM runs WHERE id=?", (rid,)).fetchone()
    if not row:
        raise ValueError("找不到这次运行")
    return json.loads(row[0])


def save(db, r):
    db.execute("""INSERT INTO runs VALUES(?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET
        conv=excluded.conv,status=excluded.status,data=excluded.data""",
               (r["id"], os.path.normcase(r["root"]), r["conv"], r["status"], encode(r)))


def event(db, r, kind, data=None):
    db.execute("INSERT INTO events(stamp,run,kind,data) VALUES(?,?,?,?)",
               (time.time(), r["id"], kind, encode(data or {})))


def history(db, rid, count=35):
    return [dict(time=t, kind=k, data=json.loads(d)) for t,k,d in
            db.execute("SELECT stamp,kind,data FROM events WHERE run=? ORDER BY n DESC LIMIT ?", (rid,count))]


def elapsed(r):
    return r["seconds"] + (max(0, time.time()-r["since"]) if r["since"] else 0)


def set_status(db, r, status, reason):
    r.update(seconds=elapsed(r), since=0, status=status, reason=reason, lease=None, due=None,
             epoch=r["epoch"]+1, inject=True)
    event(db, r, status, {"reason": reason})
    save(db, r)


def budget(r):
    if r["calls"] >= r["limits"]["calls"]:
        return "本次模型调用预算已用完"
    if elapsed(r) >= r["limits"]["minutes"] * 60:
        return "本次运行时间预算已用完"
    return ""


def rundir(r):
    return HOME / "runs" / r["id"]


def binding(r):
    return ("AGDEV START " + r["id"] + " " + r.get("bindToken","")).strip()


def summary(r):
    passed = {x["id"] for x in r["last"] if x["ok"]}
    tasks = ["[%s] %s" % ("通过" if set(t["checks"]) <= passed else "待验", t["title"])
             for t in r["plan"]["tasks"]]
    for finding in r.get("findings",[]):
        tasks.append("[通过] 回归："+", ".join(finding["files"]))
    if r["red"]:
        tasks.append("[待验] 回归："+", ".join(r["red"]["files"]))
    return {"id": r["id"], "root": r["root"], "status": r["status"], "reason": r["reason"],
            "goal": r["plan"]["goal"], "tasks": tasks, "calls": r["calls"], "limits": r["limits"],
            "minutes": round(elapsed(r)/60, 1), "stalls": r["stalls"], "rounds": r["rounds"],
            "checkpoint": r["accepted"], "partialCheckpoint": r.get("partial"),
            "pendingFinding": r["red"], "conversation": r["conv"],
            "binding": binding(r), "checks": r["last"], "delivery": (r["due"] or {}).get("state")}
