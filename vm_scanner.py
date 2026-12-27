#!/usr/bin/env python3
"""Scanner pour une petite machine (VM a 1 Go de RAM) : memes regles d'alerte que scanner.py, mais l'historique reste
sur le disque (SQLite) et les articles sont traites par petits lots.

Un passage lit les boutiques les moins recemment lues, une requete a la fois, jusqu'a la fin du budget de temps.
  python vm_scanner.py [--budget-min 100] [--only domaine,...] [--dry-run]
"""
import argparse
import itertools
import json
import os
import sqlite3
import sys
import time
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import scanner as sc  # noqa: E402

DB_FILE = os.path.join(HERE, "state.sqlite")
BATCH = 1000            # articles traites a la fois
STOP_429 = 3            # boutiques de suite refusees (429) avant d'arreter le passage
MARKET_DAYS = 3         # age maximal d'un prix utilise pour comparer les boutiques

SCHEMA = """
CREATE TABLE IF NOT EXISTS items(key TEXT PRIMARY KEY, day TEXT, v TEXT) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS alerts(key TEXT PRIMARY KEY, v TEXT) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS shops(domain TEXT PRIMARY KEY, id INTEGER UNIQUE, tried REAL DEFAULT 0, ok TEXT, n INTEGER DEFAULT 0, err TEXT);
CREATE TABLE IF NOT EXISTS market(k INTEGER PRIMARY KEY, p INTEGER, t REAL);
CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT);
"""


class Market:
    """Prix du meme modele dans les autres boutiques, lus sur le disque a la demande."""
    def __init__(self, db):
        self.db = db

    def get(self, k, default=None):
        r = self.db.execute("SELECT p FROM market WHERE k=? AND t>?", (k, time.time() - MARKET_DAYS * 86400)).fetchone()
        return r[0] if r else default


def open_db(path=DB_FILE):
    db = sqlite3.connect(path)
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA synchronous=NORMAL")
    db.execute("PRAGMA cache_size=-4000")  # 4 Mo
    db.executescript(SCHEMA)
    return db


def load_items(db, keys):
    out = {}
    for i in range(0, len(keys), 500):
        part = keys[i:i + 500]
        for k, v in db.execute("SELECT key, v FROM items WHERE key IN (%s)" % ",".join("?" * len(part)), part):
            out[k] = json.loads(v)
    return out


def save_items(db, states):
    db.executemany("INSERT OR REPLACE INTO items VALUES(?,?,?)",
                   ((k, st.get("day", ""), json.dumps(st, separators=(",", ":"))) for k, st in states.items()))


def scan_shop(db, niche, shop, dom_id, n_doms, cfg, alerts, today, dry):
    reader = sc.READERS[shop.get("platform", "shopify")]
    ratio = niche.get("resale_ratio", 0.5)
    floor = sc.min_baseline(cfg, ratio) * 0.9
    info, market, prev = {}, {}, Market(db)
    n = strong = watch = 0
    gen = reader(shop, cfg, info)
    while True:
        batch = list(itertools.islice(gen, BATCH))
        if not batch:
            break
        states = load_items(db, [it["key"] for it in batch])
        sc.reset_if_currency_shift(batch, shop, cfg, states)
        a, b, c = sc.process_shop(batch, shop, niche, ratio, floor, cfg, states, alerts, dom_id, n_doms,
                                  market, prev, today, cfg["watch_drop"], dry)
        n, strong, watch = n + a, strong + b, watch + c
        save_items(db, states)
        db.executemany("INSERT OR REPLACE INTO alerts VALUES(?,?)",
                       ((it["key"], json.dumps(alerts[it["key"]])) for it in batch if it["key"] in alerts))
        db.commit()
    t = time.time()
    db.executemany("INSERT OR REPLACE INTO market VALUES(?,?,?)", ((k, p, t) for k, p in market.items()))
    db.commit()
    return n, strong, watch


def heartbeat(db, cfg, today, total, dry):
    if datetime.now(timezone.utc).hour < cfg["heartbeat_hour_utc"]:
        return
    last = db.execute("SELECT v FROM meta WHERE k='heartbeat'").fetchone()
    if last and last[0] == today:
        return
    day_ago = time.time() - 86400
    ok, read = db.execute("SELECT count(*), coalesce(sum(n),0) FROM shops WHERE tried>? AND err IS NULL", (day_ago,)).fetchone()
    items = db.execute("SELECT count(*) FROM items").fetchone()[0]
    sent = db.execute("SELECT count(*) FROM alerts").fetchone()[0]
    bad = [r[0] for r in db.execute("SELECT domain FROM shops WHERE err IS NOT NULL ORDER BY domain")]
    desc = ("**%d boutiques sur %d** lues ces dernières 24 h (%d articles).\n**%d articles** suivis en tout.\n"
            "Articles signalés depuis le début : %d.\n"
            "🔥 Forte : baisse ≥ %d %%, bénéfice ≥ %s. 👀 À surveiller : baisse ≥ %d %%, bénéfice ≥ %s. Prix ≤ %s."
            % (ok, total, read, items, sent, round(cfg["min_drop"] * 100), sc.fmt(cfg["min_profit"]),
               round(cfg["watch_drop"] * 100), sc.fmt(cfg["watch_profit"]), sc.fmt(cfg["max_price"])))
    if bad:
        desc += "\nBoutiques en erreur : " + ", ".join(bad[:10]) + (" et %d autres" % (len(bad) - 10) if len(bad) > 10 else "")
    if sc.post_discord({"username": "Scanner bons plans",
                        "embeds": [{"title": "📡 Scanner actif", "color": 3901635, "description": desc}]}, dry):
        db.execute("INSERT OR REPLACE INTO meta VALUES('heartbeat',?)", (today,))
        db.commit()


def main():
    if sys.stdout is not None and hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")  # la console Windows ne sait pas ecrire les emojis
    ap = argparse.ArgumentParser()
    ap.add_argument("--budget-min", type=float, default=100)
    ap.add_argument("--only")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    cfg = dict(sc.DEFAULTS)
    cfg.update(sc.load_json(sc.SETTINGS_FILE, {}))
    cfg["shopify_pause"] = cfg["request_pause"] = pause = cfg.get("vm_pause", 5)
    db = open_db()
    shops = {}
    for niche in sc.load_json(sc.SHOPS_FILE, {"niches": []})["niches"]:
        for s in niche["shops"]:
            shops.setdefault(s["domain"], (niche, s))
    next_id = (db.execute("SELECT max(id) FROM shops").fetchone()[0] or 0) + 1
    known = dict(db.execute("SELECT domain, id FROM shops"))
    for d in shops:
        if d not in known:
            db.execute("INSERT INTO shops(domain,id) VALUES(?,?)", (d, next_id))
            known[d] = next_id
            next_id += 1
    db.commit()
    if next_id > sc.DOM_MASK:
        sc.log("ATTENTION : trop de boutiques pour l'index croise (%d)" % next_id)
    alerts = {k: json.loads(v) for k, v in db.execute("SELECT key, v FROM alerts")}
    tried = dict(db.execute("SELECT domain, tried FROM shops"))
    todo = sorted(shops, key=lambda d: tried.get(d) or 0)
    if args.only:
        todo = [d for d in todo if d in set(args.only.split(","))]
    t0, ok, err, refused = time.time(), 0, 0, 0
    items = strong = watch = 0
    for d in todo:
        if time.time() - t0 > args.budget_min * 60:
            break
        niche, shop = shops[d]
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        t1 = time.time()
        try:
            n, s, w = scan_shop(db, niche, shop, known[d], next_id, cfg, alerts, today, args.dry_run)
            db.execute("UPDATE shops SET tried=?, ok=?, n=?, err=NULL WHERE domain=?", (time.time(), today, n, d))
            ok, items, strong, watch, refused = ok + 1, items + n, strong + s, watch + w, 0
            sc.log("ok %s : %d articles en %ds" % (d, n, time.time() - t1))
        except sqlite3.Error:
            raise
        except Exception as e:  # noqa
            db.rollback()
            db.execute("UPDATE shops SET tried=?, err=? WHERE domain=?", (time.time(), str(e)[:120], d))
            err += 1
            refused = refused + 1 if "429" in str(e) else 0
            sc.log("ERREUR %s : %s" % (d, e))
        db.commit()
        if refused >= STOP_429:
            sc.log("trop de refus (429) : passage arrete, reprise au prochain")
            break
        time.sleep(pause)
    now_day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    last = db.execute("SELECT v FROM meta WHERE k='nettoyage'").fetchone()
    if not last or last[0] != now_day:  # parcourt toute la base (plusieurs minutes sur la VM) : une fois par jour
        db.execute("DELETE FROM items WHERE day<?", (sc._days_ago(45),))
        db.execute("DELETE FROM market WHERE t<?", (time.time() - 7 * 86400,))
        db.execute("INSERT OR REPLACE INTO meta VALUES('nettoyage',?)", (now_day,))
        db.commit()
    heartbeat(db, cfg, now_day, len(shops), args.dry_run)
    sc.log("passage termine : %d boutiques lues, %d en erreur, %d articles lus, %d alertes (%d fortes, %d a surveiller), %d min"
           % (ok, err, items, strong + watch, strong, watch, (time.time() - t0) / 60))
    db.close()


if __name__ == "__main__":
    main()
