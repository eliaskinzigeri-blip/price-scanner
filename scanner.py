#!/usr/bin/env python3
"""Scanner de chutes de prix sur des boutiques de niche (Shopify / WooCommerce).

Alerte Discord quand un article :
  - baisse d'au moins MIN_DROP (70 %) par rapport a son prix habituel,
  - coute au plus MAX_PRICE (100 EUR) apres la baisse,
  - laisse un benefice estime d'au moins MIN_PROFIT (50 EUR) a la revente d'occasion.

Bibliotheque standard uniquement (tourne avec le Python "embeddable" de Windows).
Usage :
  python scanner.py                                    -> un passage complet (mode historique)
  python scanner.py --dry-run                          -> un passage, alertes affichees seulement
  python scanner.py --only dom1,dom2                   -> ne scanner que ces boutiques
  python scanner.py --fetch --shard I/N --out DIR      -> lecture seule d'un shard vers DIR
  python scanner.py --process DIR [--dry-run]          -> traitement des fichiers lus dans DIR
  python scanner.py --test-discord                     -> envoie un message de test
"""
import argparse
import concurrent.futures
import contextlib
import email.utils
import gzip
import inspect
import json
import os
import random
import re
import socket
import statistics
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
SHOPS_FILE = os.path.join(HERE, "shops.json")
SETTINGS_FILE = os.path.join(HERE, "settings.json")
STATE_FILE = os.path.join(HERE, "state.json")
WEBHOOK_FILE = os.path.join(HERE, "webhook.txt")
LOG_FILE = os.path.join(HERE, "scanner.log")

import ssl
_CA = os.path.join(HERE, "cacert.pem")
SSL_CTX = ssl.create_default_context(cafile=_CA) if os.path.exists(_CA) else ssl.create_default_context()
# Un contexte cree a la main n'annonce pas HTTP/1.1 (ALPN), contrairement au client standard de Python :
# Cloudflare repondait alors 429 a toutes les requetes, quelle que soit l'adresse IP.
SSL_CTX.set_alpn_protocols(["http/1.1"])

UA = "price-scanner/1.0 (+https://github.com/eliaskinzigeri-blip/price-scanner)"

DOM_BITS = 10  # place reservee au numero de boutique dans l'index croise : 1024 boutiques maximum
DOM_MASK = (1 << DOM_BITS) - 1

DEFAULTS = {
    "min_drop": 0.70,          # baisse minimale vs prix habituel
    "max_price": 100.0,        # prix d'achat max (EUR, hors port)
    "min_profit": 50.0,        # benefice net minimum (EUR)
    "watch_drop": 0.50,        # baisse minimale pour le niveau "a surveiller"
    "watch_profit": 30.0,      # benefice net minimum (EUR) pour le niveau "a surveiller"
    "resale_fee": 0.13,        # frais de la plateforme de revente (eBay ~13 %)
    "ship_in": 8.0,            # port a l'achat (estimation, EUR)
    "ship_out": 8.0,           # port a la revente (EUR)
    "min_history_days": 7,     # jours d'historique avant de faire confiance au prix habituel
    "require_promo": False,    # True = n'alerter que sur les promos affichees (pas sur les erreurs de prix)
    "stable_days": 14,         # erreur sans prix barre ni autre boutique pour comparer : prix stable depuis 14 j
    "market_ratio": 0.7,       # erreur confirmee si les autres boutiques le vendent >= 1/(1-0.7) fois plus cher
    "promo_match": 0.8,        # le prix barre affiche doit valoir au moins 80 % du prix habituel
    "history_days": 21,        # jours gardes en memoire
    "max_pages": 80,           # pages max par boutique
    "request_pause": 2,        # pause entre pages WooCommerce (s)
    "shopify_pause": 12,       # Shopify bloque (429) les lectures trop rapides
    "fetch_pause": 3.0,        # pause entre pages en mode --fetch (Shopify et WooCommerce)
    "workers": 6,              # nombre de boutiques lues en parallele
    "import_tax": 0.25,        # TVA + frais de douane hors UE (Royaume-Uni, US, Japon...)
    "fx": {
        "EUR": 1.0, "GBP": 1.17, "USD": 0.93, "JPY": 0.0061,
        "CHF": 1.06, "SEK": 0.087, "DKK": 0.134, "PLN": 0.23,
        "AUD": 0.61, "NZD": 0.56, "NOK": 0.085, "HKD": 0.12, "SGD": 0.69,
    },
    "heartbeat_hour_utc": 7,   # resume quotidien sur Discord
}


def log(msg):
    line = "%s %s" % (datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), msg)
    print(line)
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")
        if os.path.getsize(LOG_FILE) > 2_000_000:
            os.replace(LOG_FILE, LOG_FILE + ".old")
    except OSError:
        pass


def load_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def save_json(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, path)


def _retry_after(headers, default=20, cap=45):
    val = headers.get("Retry-After") if headers else None
    if val is not None:
        val = str(val).strip()
        try:
            s = float(val)
            if s >= 0:
                return min(s, cap)
        except ValueError:
            try:
                dt = email.utils.parsedate_to_datetime(val)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                s = (dt - datetime.now(timezone.utc)).total_seconds()
                if s >= 0:
                    return min(s, cap)
            except (TypeError, ValueError):
                pass
    return default


def http_get_json(url, timeout=25, retries_429=1, retry_429_default=20, retry_429_cap=45):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
    n_429 = 0
    n_other = 0
    while True:
        try:
            with urllib.request.urlopen(req, timeout=timeout, context=SSL_CTX) as r:
                return json.loads(r.read().decode("utf-8", "replace"))
        except urllib.error.HTTPError as e:
            if e.code == 429 and n_429 < retries_429:
                n_429 += 1
                time.sleep(_retry_after(e.headers, default=retry_429_default, cap=retry_429_cap))
                continue
            if 500 <= e.code < 600 and n_other < 1:
                n_other += 1
                time.sleep(5)
                continue
            raise
        except urllib.error.URLError as e:
            if isinstance(e.reason, (TimeoutError, socket.timeout)) and n_other < 1:
                n_other += 1
                time.sleep(5)
                continue
            raise
        except (TimeoutError, socket.timeout):
            if n_other < 1:
                n_other += 1
                time.sleep(5)
                continue
            raise


def _get_json(url, cfg, page=1):
    """Appelle http_get_json avec les regles de reessai adaptees au mode courant."""
    if cfg.get("_fetch_mode"):
        sig = inspect.signature(http_get_json)
        if "retries_429" in sig.parameters:
            if page == 1:
                return http_get_json(url, retries_429=1, retry_429_default=20, retry_429_cap=20)
            return http_get_json(url, retries_429=3, retry_429_default=60, retry_429_cap=90)
    return http_get_json(url)


def num(v):
    try:
        return float(v) if v not in (None, "") else None
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------- lecture des catalogues

class PageError(Exception):
    """Erreur survenue en cours de pagination (page > 1)."""
    def __init__(self, err, page):
        self.err = err
        self.page = page
        super().__init__("%s (page %d)" % (err, page))


def items_shopify(shop, cfg, info=None):
    """Une ligne par variante : (cle, titre, prix, prix_barre, dispo, url, image)."""
    base = shop["endpoint"].split("?")[0]
    domain = urllib.parse.urlsplit(base).netloc
    max_p = shop.get("max_pages", cfg["max_pages"])
    pause = cfg.get("fetch_pause", DEFAULTS["fetch_pause"]) if cfg.get("_fetch_mode") else cfg["shopify_pause"]
    for page in range(1, max_p + 1):
        try:
            # pays force : sinon Shopify affiche les prix dans la devise du pays de la machine qui lit
            country = "&country=%s" % shop["country"] if shop.get("country") else ""
            data = _get_json("%s?limit=250&page=%d%s" % (base, page, country), cfg, page=page)
            if info is not None:
                info["pages"] = page
            products = data.get("products") or []
            if not products:
                return
            for p in products:
                img = (p.get("images") or [{}])[0].get("src") if p.get("images") else None
                for v in p.get("variants") or []:
                    title = p.get("title", "?")
                    vt = v.get("title") or ""
                    if vt and vt.lower() not in ("default title", "default"):
                        title = "%s (%s)" % (title, vt)
                    yield {
                        "key": "%s:%s" % (domain, v.get("id")),
                        "title": title,
                        "brand": p.get("vendor") or "",
                        "price": num(v.get("price")),
                        "compare": num(v.get("compare_at_price")),
                        "available": bool(v.get("available", True)),
                        "url": "https://%s/products/%s?variant=%s" % (domain, p.get("handle"), v.get("id")),
                        "image": img,
                    }
        except Exception as e:
            if page > 1:
                raise PageError(e, page) from e
            raise
        if len(products) < 250:
            return
        if page == max_p:
            if info is not None:
                info["truncated"] = max_p
            return
        time.sleep(pause)


def items_woo(shop, cfg, info=None):
    base = shop["endpoint"].split("?")[0]
    domain = urllib.parse.urlsplit(base).netloc
    max_p = shop.get("max_pages", cfg["max_pages"])
    pause = cfg.get("fetch_pause", DEFAULTS["fetch_pause"]) if cfg.get("_fetch_mode") else cfg["request_pause"]
    for page in range(1, max_p + 1):
        try:
            products = _get_json("%s?per_page=100&page=%d" % (base, page), cfg, page=page)
            if info is not None:
                info["pages"] = page
            if not products:
                return
            for p in products:
                pr = p.get("prices") or {}
                div = 10 ** int(pr.get("currency_minor_unit", 2) or 0)
                price = num(pr.get("price"))
                reg = num(pr.get("regular_price"))
                if price is None:
                    continue
                price /= div
                reg = reg / div if reg else None
                yield {
                    "key": "%s:%s" % (domain, p.get("id")),
                    "title": p.get("name", "?"),
                    "brand": "",
                    "price": price,
                    "compare": reg if reg and reg > price else None,
                    "available": bool(p.get("is_in_stock", True)),
                    "url": p.get("permalink"),
                    "image": ((p.get("images") or [{}])[0] or {}).get("src"),
                    "currency": pr.get("currency_code"),
                }
        except Exception as e:
            if page > 1:
                raise PageError(e, page) from e
            raise
        if len(products) < 100:
            return
        if page == max_p:
            if info is not None:
                info["truncated"] = max_p
            return
        time.sleep(pause)


READERS = {"shopify": items_shopify, "woocommerce": items_woo}


def fetch_shop(shop, cfg):
    """Lit integralement une boutique dans un worker (sans toucher a state)."""
    reader = READERS[shop.get("platform", "shopify")]
    info = {}
    t0 = time.time()
    if reader in (items_shopify, items_woo):
        items = list(reader(shop, cfg, info))
    else:
        items = list(reader(shop, cfg))
    return items, info.get("truncated"), time.time() - t0


def _is_http_429(exc):
    """Indique si une exception (eventuellement encapsulee dans PageError) est un HTTP 429."""
    if isinstance(exc, PageError):
        exc = exc.err
    return isinstance(exc, urllib.error.HTTPError) and exc.code == 429


def _is_page1_429(exc, info=None, items_read=0):
    """Indique si une exception est un HTTP 429 survenu des la page 1 (aucune donnee lue)."""
    if isinstance(exc, PageError):
        return False
    if info and info.get("pages", 0) > 0:
        return False
    if items_read > 0:
        return False
    return isinstance(exc, urllib.error.HTTPError) and exc.code == 429


def parse_shard(spec):
    """Analyse une specification de shard I/N et renvoie (I, N)."""
    parts = str(spec).split("/")
    if len(parts) != 2:
        raise ValueError("format de shard invalide : %s (attendu I/N)" % spec)
    idx, total = int(parts[0]), int(parts[1])
    if total <= 0 or idx < 0 or idx >= total:
        raise ValueError("shard hors bornes : %s" % spec)
    return idx, total


def shop_in_shard(domain, shard_idx, shard_total):
    """Indique si une boutique appartient au shard I/N."""
    return (zlib.crc32(domain.encode()) % shard_total) == shard_idx


def write_fetched_shop(out_dir, domain, items, pages, truncated):
    """Ecrit DIR/<domain>.jsonl.gz de maniere atomique (.tmp puis os.replace)."""
    gz_path = os.path.join(out_dir, "%s.jsonl.gz" % domain)
    tmp_path = gz_path + ".tmp"
    header = {
        "domain": domain,
        "n": len(items),
        "pages": pages,
        "trunc": bool(truncated),
    }
    try:
        with gzip.open(tmp_path, "wt", encoding="utf-8") as f:
            f.write(json.dumps(header, ensure_ascii=False, separators=(",", ":")) + "\n")
            for it in items:
                row = [
                    it["key"],
                    it["title"],
                    it.get("brand", ""),
                    it["price"],
                    it["compare"],
                    1 if it["available"] else 0,
                    it["url"],
                    it["image"],
                    it.get("currency"),
                ]
                f.write(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n")
        os.replace(tmp_path, gz_path)
    except Exception:
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except OSError:
            pass
        raise


def write_fetch_error(out_dir, domain, msg):
    """Ecrit DIR/<domain>.err (une ligne) de maniere atomique."""
    err_path = os.path.join(out_dir, "%s.err" % domain)
    tmp_path = err_path + ".tmp"
    line = " ".join(str(msg).splitlines()).strip() or "erreur inconnue"
    try:
        with open(tmp_path, "w", encoding="utf-8") as f:
            f.write(line + "\n")
        os.replace(tmp_path, err_path)
    except Exception:
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except OSError:
            pass
        raise


@contextlib.contextmanager
def open_fetched_shop(gz_path):
    """Ouvre un .jsonl.gz et fournit (en-tete, generateur d'articles en flux)."""
    with gzip.open(gz_path, "rt", encoding="utf-8") as f:
        first = f.readline()
        if not first:
            raise ValueError("fichier vide")
        header = json.loads(first)
        if not isinstance(header, dict):
            raise ValueError("en-tete invalide")

        def _iter_items():
            for line in f:
                line = line.strip()
                if not line:
                    continue
                row = json.loads(line)
                yield {
                    "key": row[0],
                    "title": row[1],
                    "brand": row[2],
                    "price": row[3],
                    "compare": row[4],
                    "available": bool(row[5]),
                    "url": row[6],
                    "image": row[7],
                    "currency": row[8] if len(row) > 8 else None,
                }

        yield header, _iter_items()


def in_rotation(domain, group, groups):
    """Groupe de rotation d'une boutique. Prefixe different du shard : les deux repartitions sont independantes."""
    return zlib.crc32(("rotation:" + domain).encode()) % groups == group


def run_fetch(shard, out_dir, budget_min=40, only=None, skip_existing=None, abort_burned=3, start_delay_max=0, rotate=None):
    """Mode lecture : lit un shard de boutiques sequentiellement vers DIR (sans state ni Discord).
    rotate="I/K" : ne lire que le groupe I des K groupes de boutiques (moins de requetes par passage)."""
    shard_idx, shard_total = parse_shard(shard)
    cfg = dict(DEFAULTS)
    cfg.update(load_json(SETTINGS_FILE, {}))
    cfg["_fetch_mode"] = True
    shops_cfg = load_json(SHOPS_FILE, {"niches": []})
    os.makedirs(out_dir, exist_ok=True)

    if isinstance(only, str):
        only = {d.strip() for d in only.split(",") if d.strip()}
    elif only is not None:
        only = set(only)

    candidates = []
    seen_doms = set()
    for niche in shops_cfg.get("niches", []):
        for shop in niche.get("shops", []):
            domain = shop["domain"]
            if domain in seen_doms:
                continue
            if only is not None and domain not in only:
                continue
            if not READERS.get(shop.get("platform", "shopify")):
                continue
            seen_doms.add(domain)
            candidates.append(shop)

    if rotate:
        grp, groups = (int(x) for x in rotate.split("/"))
        candidates = [s for s in candidates if in_rotation(s["domain"], grp % groups, groups)]
        log("rotation : groupe %d/%d, %d boutiques" % (grp % groups, groups, len(candidates)))

    if skip_existing is not None:
        missing = [
            s for s in candidates
            if not (skip_existing and os.path.exists(os.path.join(skip_existing, "%s.jsonl.gz" % s["domain"])))
        ]
        missing.sort(key=lambda s: s["domain"])
        shops = [s for i, s in enumerate(missing) if i % shard_total == shard_idx]
    else:
        shops = [s for s in candidates if shop_in_shard(s["domain"], shard_idx, shard_total)]
    random.shuffle(shops)

    if start_delay_max and start_delay_max > 0:
        time.sleep(random.uniform(0, start_delay_max))

    t_start = time.time()
    budget_sec = float(budget_min) * 60.0
    ok_count = 0
    err_count = 0
    unread_count = 0
    total_items = 0
    consecutive_p1_429 = 0

    for idx, shop in enumerate(shops):
        domain = shop["domain"]
        if time.time() - t_start >= budget_sec:
            unread_count += 1
            log("non lue : budget (%s)" % domain)
            continue
        if idx > 0:
            time.sleep(1)
        reader = READERS[shop.get("platform", "shopify")]
        info = {}
        items = []
        t0 = time.time()
        try:
            gen = reader(shop, cfg, info) if reader in (items_shopify, items_woo) else reader(shop, cfg)
            for it in gen:
                items.append(it)
            elapsed = time.time() - t0
            write_fetched_shop(out_dir, domain, items, info.get("pages", 0), info.get("truncated"))
            n = len(items)
            ok_count += 1
            total_items += n
            consecutive_p1_429 = 0
            log("ok %s : %d articles en %ds" % (domain, n, elapsed))
        except Exception as e:  # noqa
            err_msg = " ".join(str(e).splitlines()).strip() or type(e).__name__
            write_fetch_error(out_dir, domain, err_msg)
            err_count += 1
            log("ERREUR %s : %s" % (domain, err_msg))
            if _is_page1_429(e, info, len(items)):
                consecutive_p1_429 += 1
                if abort_burned and abort_burned > 0 and consecutive_p1_429 >= abort_burned:
                    remaining = len(shops) - idx - 1
                    unread_count += remaining
                    log("IP bloquee : arret de la lecture (%d boutiques de suite en 429 des la page 1) ; %d boutiques non lues"
                        % (consecutive_p1_429, remaining))
                    break
            else:
                consecutive_p1_429 = 0

    log("lecture terminee : %d boutiques lues, %d en erreur, %d non lues, %d articles"
        % (ok_count, err_count, unread_count, total_items))


# ---------------------------------------------------------------- meme modele dans d'autres boutiques

_UNIT = re.compile(r"^\d+([.,]\d+)?(mm|cm|m|ml|cl|l|g|gr|kg|w|v|mah|ah|in|inch|hz|khz|db|ohm|ohms|k|x|pcs|pc|cc)$")
_MOD = {"pro", "plus", "max", "mini", "lite", "ii", "iii", "iv", "mk2", "mkii", "mk3", "se", "xl", "ultra", "deluxe", "v2", "v3"}


# fiches de test laissees en ligne par les boutiques (les vinyles "test pressing" sont de vrais articles)
_TEST = re.compile(r"\btest\b(?!\s*press)|\bdo not (buy|order)\b", re.I)


def model_key(title):
    """Cle du modele : references alphanumeriques (ex. 'bsc200', 'rl18') + mots du type 'pro', 'mini'.
    Renvoie None si le titre n'a pas de reference melangeant lettres et chiffres (trop ambigu)."""
    toks = re.findall(r"[a-z0-9]+(?:[-.][a-z0-9]+)*", title.lower().split("(")[0])
    refs, mods = set(), set()
    for t in toks:
        t2 = t.replace("-", "").replace(".", "")
        if t2 in _MOD:
            mods.add(t2)
        elif any(ch.isdigit() for ch in t2) and any(ch.isalpha() for ch in t2) and len(t2) >= 3 and not _UNIT.match(t2):
            refs.add(t2)
    if not refs:
        return None
    return zlib.crc32(" ".join(sorted(refs | mods)).encode())


def market_prices(h, dom_id, n_doms, cur_market, prev_market):
    """Prix du meme modele dans les AUTRES boutiques (le plus bas par boutique).
    Index plat (cle << DOM_BITS | numero de boutique) -> prix, pour tenir dans la petite RAM de la VM."""
    by_dom = {}
    for d in range(n_doms):
        if d == dom_id:
            continue
        k = (h << DOM_BITS) | d
        p = cur_market.get(k, prev_market.get(k))
        if p is not None:
            by_dom[d] = p
    return by_dom


# ---------------------------------------------------------------- calcul

def min_baseline(cfg, ratio):
    """Prix habituel minimal pour qu'une alerte (fort ou a surveiller) soit possible."""
    k = ratio * (1 - cfg["resale_fee"])
    if k <= 0:
        return float("inf")
    target_profit = min(cfg["min_profit"], cfg.get("watch_profit", cfg["min_profit"]))
    return (target_profit + cfg["ship_in"] + cfg["ship_out"]) / k


def evaluate(price, usual, ratio, cfg):
    drop = 1 - price / usual if usual else 0
    resale = usual * ratio
    profit = resale * (1 - cfg["resale_fee"]) - cfg["ship_out"] - price - cfg["ship_in"]
    return drop, resale, profit


def resale_links(title, brand):
    q = title if brand.lower() in title.lower() else ("%s %s" % (brand, title)).strip()
    q = q.split("(")[0].strip()[:80]
    e = urllib.parse.quote_plus(q)
    return ("[eBay vendus](https://www.ebay.fr/sch/i.html?_nkw=%s&LH_Sold=1&LH_Complete=1) · "
            "[Vinted](https://www.vinted.fr/catalog?search_text=%s) · "
            "[Leboncoin](https://www.leboncoin.fr/recherche?text=%s)" % (e, e, e))


def fmt(v):
    if abs(v - round(v)) < 0.005:
        return "%d €" % round(v)
    return ("%.0f" % v).replace(".", ",") + " €" if v >= 100 else ("%.2f" % v).replace(".", ",") + " €"


def make_embed(it, niche, shop, usual, source, drop, resale, profit, cur, cfg, level="fort"):
    lines = [
        "**Prix** : %s ~~%s~~ (**-%d %%**)" % (fmt(it["price_eur"]), fmt(usual), round(drop * 100)),
        "**Revente d'occasion estimée** : %s (≈ %d %% du neuf)" % (fmt(resale), round(niche["resale_ratio"] * 100)),
        "**Bénéfice estimé** : **%s** (frais %d %% et ports inclus)" % (fmt(profit), round(cfg["resale_fee"] * 100)),
        "**Boutique** : %s" % shop["name"],
        "**Prix de référence** : %s" % source,
    ]
    if it.get("compare_eur"):
        lines.append("**Prix barré affiché par la boutique** : %s" % fmt(it["compare_eur"]))
    if cur != "EUR":
        lines.append("Prix d'origine en %s, converti en euros." % cur)
    if shop.get("non_eu"):
        lines.append("⚠️ Boutique hors UE : TVA et douane (≈ %d %%) déjà retirées du bénéfice." % round(cfg["import_tax"] * 100))
    lines.append("Vérifier la revente : " + resale_links(it["title"], it.get("brand", "")))
    if level == "surveiller":
        head = "👀 À surveiller (baisse moins forte, vérifier avant d'acheter)"
        prefix = "👀 "
        color = 3447003
    else:
        kind = it.get("kind", "promo")
        head = {"promo": "🔥 Promo affichée par la boutique",
                "erreur_confirmee": "🚨 Erreur de prix probable : les autres boutiques le vendent bien plus cher",
                "erreur_possible": "⚠️ Erreur de prix possible : pas de prix barré, aucune autre boutique pour comparer, à vérifier"}[kind]
        prefix = "🔥 "
        color = {"promo": 16729344, "erreur_confirmee": 15158332, "erreur_possible": 16753920}[kind]
    lines.insert(0, "**%s**" % head)
    em = {
        "title": (prefix + it["title"])[:250],
        "url": it["url"],
        "color": color,
        "description": "\n".join(lines),
        "footer": {"text": "Niche : %s · scanner de chutes de prix" % niche["label"]},
    }
    if it.get("image"):
        em["thumbnail"] = {"url": it["image"]}
    return em


def _load_webhooks():
    env = os.environ.get("DISCORD_WEBHOOK", "").strip()
    if env:
        return [l.strip() for l in env.splitlines() if l.strip().startswith("https://")]
    if os.path.exists(WEBHOOK_FILE):
        with open(WEBHOOK_FILE, encoding="utf-8") as f:
            return [l.strip() for l in f if l.strip().startswith("https://")]
    return []


def post_discord(payload, dry):
    """Renvoie True si le message est parti (ou en --dry-run), False sinon."""
    if dry:
        print(json.dumps(payload, ensure_ascii=False, indent=1))
        return True
    hooks = _load_webhooks()
    if not hooks:
        log("pas de webhook configure (DISCORD_WEBHOOK / webhook.txt), alerte non envoyee")
        return False
    body = json.dumps(payload).encode("utf-8")
    delivered = False
    for h in hooks:
        req = urllib.request.Request(h, data=body, method="POST",
                                     headers={"Content-Type": "application/json", "User-Agent": "price-scanner"})
        for attempt in range(3):
            try:
                urllib.request.urlopen(req, timeout=20, context=SSL_CTX).read()
                delivered = True
                break
            except urllib.error.HTTPError as e:
                if e.code == 429:
                    time.sleep(3)
                    continue
                log("discord HTTP %s" % e.code)
                break
            except Exception as e:  # noqa
                log("discord erreur %s" % str(e).replace(h, "<webhook>"))
                time.sleep(2)
        time.sleep(1)
    return delivered


# ---------------------------------------------------------------- passage principal

def reset_if_currency_shift(items, shop, cfg, items_state):
    """Si presque tous les prix d'une boutique bougent du meme facteur, c'est la devise affichee qui a change,
    pas les prix : on efface l'historique de ces articles. Une promo generale affichee (prix barres) est conservee."""
    seen, promos = [], 0
    for it in items:
        st = items_state.get(it["key"])
        fx = cfg["fx"].get(it.get("currency") or shop.get("currency", "EUR"))
        if not st or not st.get("d") or not it["price"] or it["price"] <= 0 or fx is None:
            continue
        old = statistics.median(st["d"])
        if old <= 0:
            continue
        seen.append((it["key"], it["price"] * fx / old))
        promos += bool(it["compare"] and it["compare"] * fx >= old * cfg["promo_match"] and it["compare"] > it["price"])
    if len(seen) < 10:
        return 0
    mid = statistics.median(r for _, r in seen)
    same = sum(1 for _, r in seen if abs(r / mid - 1) <= 0.05)
    if abs(mid - 1) <= 0.06 or same < 0.6 * len(seen) or promos > 0.5 * len(seen):
        return 0
    for key, _ in seen:
        items_state[key]["d"] = []
        items_state[key]["day"] = ""
    log("DEVISE %s : tous les prix multiplies par %.3f, historique de %d articles remis a zero" % (shop["domain"], mid, len(seen)))
    return len(seen)


def process_shop(items, shop, niche, ratio, floor, cfg, items_state, alerts,
                 dom_id, n_doms, cur_market, prev_market, today, watch_drop, dry):
    """Traite les articles d'une boutique (historique, marche croise, alertes)."""
    cur = shop.get("currency", "EUR")
    n = 0
    sent_strong = 0
    sent_watch = 0
    for it in items:
        n += 1
        if it["price"] is None or it["price"] <= 0 or _TEST.search(it["title"] or ""):
            continue
        c = it.get("currency") or cur
        fx = cfg["fx"].get(c)
        if fx is None:
            continue
        price = it["price"] * fx
        compare = it["compare"] * fx if it["compare"] else None
        it["price_eur"] = price
        it["compare_eur"] = compare
        h = model_key(it["title"]) if price >= 15 else None
        if h is not None:
            k = (h << DOM_BITS) | dom_id
            if k not in cur_market or price < cur_market[k]:
                cur_market[k] = round(price)
        st = items_state.get(it["key"])
        big = max(price, compare or 0) >= floor
        if st is None and not big:
            continue  # article trop bon marche pour jamais donner une alerte
        if st is None:
            st = items_state[it["key"]] = {"d": [], "day": "", "seen": today}
        # historique : un prix par jour (le plus haut de la journee)
        if st["day"] != today:
            st["d"].append(round(price, 2))
            st["d"] = st["d"][-cfg["history_days"]:]
            st["day"] = today
        else:
            st["d"][-1] = max(st["d"][-1], round(price, 2))
        past = st["d"][:-1]
        st["last"] = round(price, 2)
        usual, source = None, None
        if len(past) >= cfg["min_history_days"]:
            usual = statistics.median(past)
            source = "historique de la boutique (%d jours)" % len(past)
        cost = price * (1 + cfg["import_tax"]) if shop.get("non_eu") else price
        if not usual or not it["available"] or cost > cfg["max_price"]:
            continue
        if 1 - price / usual < watch_drop:
            continue
        # --- est-ce une vraie aubaine ou la correction d'un prix gonfle ?
        promo = bool(compare and compare > price and compare >= usual * cfg["promo_match"])
        others = market_prices(h, dom_id, n_doms, cur_market, prev_market) if h is not None else {}
        ref = statistics.median(others.values()) if others else None
        why = None
        if ref is not None and price > ref * (1 - cfg["market_ratio"]):
            why = "les autres boutiques le vendent environ %.0f EUR" % ref
        elif ref is None and not promo:
            stable = len(past) >= cfg["stable_days"] and max(past) <= min(past) * 1.1
            if cfg["require_promo"] or not stable:
                why = "baisse sans prix barre, prix habituel connu depuis %d j seulement" % len(past)
        if why:
            if st.get("skip") != round(price, 2):
                st["skip"] = round(price, 2)
                log("ignore %s %.2f (habituel %.2f) : %s" % (it["key"], price, usual, why))
            continue
        if ref is not None:
            usual = min(usual, ref)  # la revente se base sur le prix du marche
            source = "%s ; %d autre(s) boutique(s) le vendent ~%s" % (source, len(others), fmt(ref))
        if promo:
            it["kind"] = "promo"
        elif ref is not None:
            it["kind"] = "erreur_confirmee"
        else:
            it["kind"] = "erreur_possible"
        drop, resale, profit = evaluate(price, usual, ratio, cfg)
        profit -= cost - price
        if drop >= cfg["min_drop"] and profit >= cfg["min_profit"]:
            level = "fort"
        elif drop >= cfg["watch_drop"] and profit >= cfg["watch_profit"]:
            level = "surveiller"
        else:
            continue
        prev = alerts.get(it["key"])
        if prev is not None:
            prev_price, prev_level = (prev[0], prev[1]) if (isinstance(prev, (list, tuple)) and len(prev) >= 2) else (prev, "fort")
            upgrade = (prev_level == "surveiller" and level == "fort")
            if price >= prev_price * 0.9 and not upgrade:
                continue  # deja signale a ce prix
        alerts[it["key"]] = [round(price, 2), level]
        it["level"] = level
        em = make_embed(it, niche, shop, usual, source, drop, resale, profit, c, cfg, level=level)
        if not post_discord({"username": "Scanner bons plans", "embeds": [em]}, dry):
            # message non parti : on n'enregistre pas l'alerte, elle sera retentee au prochain passage
            log("NON ENVOYEE (%s) %s %.2f (habituel %.2f, -%d%%, benef %.0f)"
                % (level, it["key"], price, usual, round(drop * 100), profit))
            if prev is None:
                alerts.pop(it["key"], None)
            else:
                alerts[it["key"]] = prev
            continue
        if level == "fort":
            sent_strong += 1
        else:
            sent_watch += 1
        log("ALERTE (%s) %s %.2f (habituel %.2f, -%d%%, benef %.0f)"
            % (level, it["key"], price, usual, round(drop * 100), profit))
    return n, sent_strong, sent_watch


def run(dry=False, only=None, process_dir=None):
    if process_dir is not None and not os.path.isdir(process_dir):
        log("dossier introuvable : %s (aucun traitement effectue)" % process_dir)
        return
    cfg = dict(DEFAULTS)
    cfg.update(load_json(SETTINGS_FILE, {}))
    shops_cfg = load_json(SHOPS_FILE, {"niches": []})
    state = load_json(STATE_FILE, {"items": {}, "alerts": {}, "shops": {}, "last_heartbeat": ""})
    items_state = state.setdefault("items", {})
    alerts = state.setdefault("alerts", {})
    shop_stats = state.setdefault("shops", {})
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    first_run = not items_state
    doms = sorted({s["domain"] for n in shops_cfg.get("niches", []) for s in n.get("shops", [])})
    dom_ids = {d: i for i, d in enumerate(doms)}
    old_doms = state.get("market_doms10", [])
    prev_market = {}
    for k, p in (state.get("market") or {}).items():  # renumeroter si la liste des boutiques a change
        k = int(k)
        i = k & DOM_MASK
        if i < len(old_doms) and old_doms[i] in dom_ids:
            prev_market[((k >> DOM_BITS) << DOM_BITS) | dom_ids[old_doms[i]]] = p
    cur_market = {}
    sent_strong = 0
    sent_watch = 0
    scanned = 0
    ok_count = 0
    err_count = 0
    unread_count = 0
    items_read = 0

    if isinstance(only, str):
        only = {d.strip() for d in only.split(",") if d.strip()}
    elif only is not None:
        only = set(only)

    watch_drop = min(cfg["min_drop"], cfg["watch_drop"])

    tasks = []
    for niche in shops_cfg.get("niches", []):
        ratio = niche.get("resale_ratio", 0.5)
        floor = min_baseline(cfg, ratio) * 0.9
        for shop in niche.get("shops", []):
            if only is not None and shop["domain"] not in only:
                continue
            if not READERS.get(shop.get("platform", "shopify")):
                continue
            tasks.append((niche, ratio, floor, shop))

    if process_dir is not None:
        # mode traitement : lecture en flux depuis les fichiers .jsonl.gz, sans reseau ni threads
        last_save = time.time()
        for niche, ratio, floor, shop in tasks:
            domain = shop["domain"]
            gz_path = os.path.join(process_dir, "%s.jsonl.gz" % domain)
            err_path = os.path.join(process_dir, "%s.err" % domain)
            if os.path.exists(gz_path):
                t0 = time.time()
                try:
                    with open_fetched_shop(gz_path) as (_, items):
                        reset_if_currency_shift(items, shop, cfg, items_state)
                    with open_fetched_shop(gz_path) as (header, items):
                        if header.get("trunc"):
                            log("ATTENTION %s : catalogue tronque" % domain)
                        n, s_strong, s_watch = process_shop(
                            items, shop, niche, ratio, floor, cfg, items_state, alerts,
                            dom_ids[domain], len(doms), cur_market, prev_market,
                            today, watch_drop, dry,
                        )
                    sent_strong += s_strong
                    sent_watch += s_watch
                    items_read += n
                    shop_stats[domain] = {"ok": today, "n": n}
                    ok_count += 1
                    log("ok %s : %d articles en %ds" % (domain, n, time.time() - t0))
                except Exception as e:  # noqa
                    shop_stats.setdefault(domain, {})["err"] = "%s %s" % (today, str(e)[:120])
                    err_count += 1
                    log("ERREUR %s : %s" % (domain, e))
                scanned += 1
                if time.time() - last_save >= 300:
                    save_json(STATE_FILE, state)
                    last_save = time.time()
            elif os.path.exists(err_path):
                try:
                    with open(err_path, encoding="utf-8") as ef:
                        err_msg = ef.read().strip()
                except OSError as e:
                    err_msg = str(e)
                shop_stats.setdefault(domain, {})["err"] = "%s %s" % (today, err_msg[:120])
                err_count += 1
                scanned += 1
                log("ERREUR %s : %s" % (domain, err_msg))
            else:
                unread_count += 1
                log("non lue : %s" % domain)
    else:
        random.shuffle(tasks)
        max_workers = max(1, int(cfg.get("workers", 6)))
        with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
            futs = {pool.submit(fetch_shop, shop, cfg): (niche, ratio, floor, shop) for niche, ratio, floor, shop in tasks}
            for fut in concurrent.futures.as_completed(futs):
                niche, ratio, floor, shop = futs[fut]
                domain = shop["domain"]
                try:
                    items, truncated, elapsed = fut.result()
                    if truncated:
                        log("ATTENTION %s : catalogue tronque a %d pages" % (domain, truncated))
                    n, s_strong, s_watch = process_shop(
                        items, shop, niche, ratio, floor, cfg, items_state, alerts,
                        dom_ids[domain], len(doms), cur_market, prev_market,
                        today, watch_drop, dry,
                    )
                    sent_strong += s_strong
                    sent_watch += s_watch
                    items_read += n
                    shop_stats[domain] = {"ok": today, "n": n}
                    ok_count += 1
                    log("ok %s : %d articles en %ds" % (domain, n, elapsed))
                except Exception as e:  # noqa
                    shop_stats.setdefault(domain, {})["err"] = "%s %s" % (today, str(e)[:120])
                    err_count += 1
                    log("ERREUR %s : %s" % (domain, e))
                scanned += 1
                save_json(STATE_FILE, state)  # sauvegarde apres chaque boutique

    # oublier les articles disparus depuis 45 jours
    cutoff = _days_ago(45)
    stale = [k for k, v in items_state.items() if v.get("day", "") < cutoff]
    for k in stale:
        items_state.pop(k, None)
        alerts.pop(k, None)
    del stale

    hour = datetime.now(timezone.utc).hour
    if (first_run or (state.get("last_heartbeat") != today and hour >= cfg["heartbeat_hour_utc"])):
        ok = sum(1 for v in shop_stats.values() if v.get("ok") == today)
        articles_today = sum(v.get("n", 0) for v in shop_stats.values() if v.get("ok") == today)
        bad = [d for d, v in shop_stats.items() if v.get("ok") != today]
        total_shops = len(doms) or len(shop_stats)
        desc = ("Boutiques lues : %d sur %d.\n"
                "Articles lus aujourd'hui : %d.\n"
                "**%d articles** suivis (ceux qui valent assez cher pour donner une alerte).\n"
                "Alertes envoyées depuis le début : %d.\n"
                "Critères : baisse ≥ %d %%, prix ≤ %s, bénéfice estimé ≥ %s.\n"
                "Niveau à surveiller : baisse ≥ %d %%, bénéfice ≥ %s."
                % (ok, total_shops, articles_today, len(items_state), len(alerts),
                   round(cfg["min_drop"] * 100), fmt(cfg["max_price"]), fmt(cfg["min_profit"]),
                   round(cfg["watch_drop"] * 100), fmt(cfg["watch_profit"])))
        if bad:
            bad_txt = ", ".join(bad[:10])
            if len(bad) > 10:
                bad_txt += " et %d autres" % (len(bad) - 10)
            desc += "\nBoutiques en erreur : " + bad_txt
        if first_run:
            desc += ("\nPremier passage : le scanner apprend le prix habituel de chaque article pendant %d jours "
                     "avant de pouvoir alerter (les prix barrés des sites sont ignorés, beaucoup sont de fausses promos)."
                     % cfg["min_history_days"])
        if post_discord({"username": "Scanner bons plans",
                         "embeds": [{"title": "📡 Scanner actif", "color": 3901635, "description": desc}]}, dry):
            state["last_heartbeat"] = today

    # garder pour le prochain passage les modeles vendus par au moins 2 boutiques
    if scanned:
        seen_h = {}
        for k in cur_market:
            seen_h[k >> DOM_BITS] = seen_h.get(k >> DOM_BITS, 0) + 1
        state["market"] = {str(k): v for k, v in cur_market.items() if seen_h[k >> DOM_BITS] >= 2}
        state["market_doms10"] = doms
        del seen_h
    save_json(STATE_FILE, state)
    sent = sent_strong + sent_watch
    log("passage termine : %d boutiques, %d articles suivis, %d alertes (%d fortes, %d à surveiller)"
        % (scanned, len(items_state), sent, sent_strong, sent_watch))

    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        try:
            with open(summary_path, "a", encoding="utf-8") as f:
                f.write(
                    "### Résumé du scan\n\n"
                    "| Indicateur | Valeur |\n"
                    "| --- | ---: |\n"
                    "| Boutiques lues | %d |\n"
                    "| Boutiques en erreur | %d |\n"
                    "| Boutiques non lues | %d |\n"
                    "| Articles lus | %d |\n"
                    "| Articles suivis | %d |\n"
                    "| Alertes | %d (%d fortes, %d à surveiller) |\n\n"
                    % (ok_count, err_count, unread_count, items_read, len(items_state), sent, sent_strong, sent_watch)
                )
        except OSError:
            pass


def _days_ago(n):
    return datetime.fromtimestamp(time.time() - n * 86400, timezone.utc).strftime("%Y-%m-%d")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Scanner de chutes de prix")
    parser.add_argument("--dry-run", action="store_true", help="affiche les alertes sans envoyer sur Discord")
    parser.add_argument("--test-discord", action="store_true", help="envoie un message de test sur Discord")
    parser.add_argument("--only", help="ne scanner que ces domaines (separes par des virgules)")
    parser.add_argument("--fetch", action="store_true", help="mode lecture seule d'un shard vers un dossier")
    parser.add_argument("--shard", help="shard au format I/N (requis avec --fetch)")
    parser.add_argument("--out", help="dossier de sortie des fichiers lus (requis avec --fetch)")
    parser.add_argument("--budget-min", type=float, default=40, help="budget de temps en minutes pour --fetch (defaut : 40)")
    parser.add_argument("--skip-existing", metavar="DIR", help="ignorer les boutiques deja presentes dans DIR (*.jsonl.gz) en mode --fetch")
    parser.add_argument("--abort-burned", type=int, default=3, metavar="N", help="arreter --fetch apres N erreurs 429 de suite des la page 1 (defaut : 3)")
    parser.add_argument("--start-delay-max", type=float, default=0, metavar="S", help="delai aleatoire initial entre 0 et S secondes avant --fetch (defaut : 0)")
    parser.add_argument("--rotate", metavar="I/K", help="avec --fetch : ne lire que le groupe I (modulo K) des boutiques")
    parser.add_argument("--process", metavar="DIR", help="mode traitement depuis un dossier de fichiers .jsonl.gz")
    args = parser.parse_args()
    if args.fetch and args.process is not None:
        parser.error("--fetch et --process sont mutuellement exclusifs")
    if args.fetch:
        if not args.shard or not args.out:
            parser.error("--fetch requiert --shard I/N et --out DIR")
        try:
            parse_shard(args.shard)
        except ValueError as e:
            parser.error(str(e))
        run_fetch(
            args.shard,
            args.out,
            budget_min=args.budget_min,
            only=args.only,
            skip_existing=args.skip_existing,
            abort_burned=args.abort_burned,
            start_delay_max=args.start_delay_max,
            rotate=args.rotate,
        )
    elif args.test_discord:
        post_discord({"username": "Scanner bons plans", "content": "✅ Scanner de chutes de prix branché sur ce salon."}, False)
    elif args.process is not None:
        run(dry=args.dry_run, only=args.only, process_dir=args.process)
    else:
        run(dry=args.dry_run, only=args.only)
