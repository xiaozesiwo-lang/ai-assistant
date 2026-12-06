# -*- coding: utf-8 -*-
"""Live model catalog and price estimates from ModelGo's public catalog API."""
import datetime
import json
import threading
import time
from pathlib import Path

import requests

CATALOG_URL = ("https://modelgo-web-api.modelgo.ai/api/v1/catalog/models"
               "?exclude_model_prefix=pytest&page_size=100")
REFRESH_SECONDS = 6 * 3600

# Seedance bills video by tokens: width * height * fps * seconds / 1024.
SEEDANCE_TOKENS_PER_SEC = {"480p": 864 * 480 * 24 / 1024,
                           "720p": 1280 * 720 * 24 / 1024,
                           "1080p": 1920 * 1080 * 24 / 1024}
# Token-billed image models: rough output tokens per image (estimate).
IMAGE_TOKENS_EST = {"gemini-3-pro-image": 1120, "gemini-3.1-flash-image": 1290,
                    "gemini-3.1-flash-lite-image": 1290}
DEFAULT_IMAGE_TOKENS = 1600
GPT_IMAGE_TOKENS = 6240  # high quality 1024x1536, conservative

RANKINGS_URL = "https://modelgo-web-api.modelgo.ai/api/v1/model-discovery/rankings?page_size=100&type=%s&metric=%s"
RANK_BOARDS = {
    "text": [("TEXT_CHAT", "INTELLIGENCE_INDEX", "智力分")],
    "image": [("TEXT_TO_IMAGE", "ELO", "文生图"), ("IMAGE_EDITING", "ELO", "图片编辑")],
    "video": [("IMAGE_TO_VIDEO", "ELO", "图生视频"), ("TEXT_TO_VIDEO", "ELO", "文生视频")],
}
RES_ORDER = ["480P", "720P", "768P", "1080P", "2K", "4K"]


def _f(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return 0.0


def kind_of(m):
    outs = m.get("output_modalities") or []
    if "video" in outs:
        return "video"
    if "image" in outs:
        return "image"
    if outs == ["text"]:
        return "text"
    return "other"


class Catalog:
    def __init__(self, cache_file):
        self.cache_file = Path(cache_file)
        self.models = {}
        self.fetched_at = 0
        self.ranks = {}
        self.lock = threading.Lock()
        if self.cache_file.exists():
            try:
                data = json.loads(self.cache_file.read_text(encoding="utf-8"))
                self.models = {m["model_id"]: m for m in data["models"]}
                self.fetched_at = data.get("fetched_at", 0)
            except Exception:  # noqa
                pass
        try:
            self.load_cached_rankings()
        except Exception:  # noqa
            self.ranks = {}

    # ------------------------------------------------------------ fetching
    def refresh(self, force=False):
        if not force and time.time() - self.fetched_at < REFRESH_SECONDS and self.models:
            return True
        items, cursor = [], None
        try:
            for _ in range(20):
                url = CATALOG_URL + ("&cursor=%s" % cursor if cursor else "")
                d = requests.get(url, timeout=20).json()["data"]
                items.extend(d["items"])
                if not d.get("has_more"):
                    break
                cursor = d.get("next_cursor")
        except Exception:  # noqa
            return False
        with self.lock:
            self.models = {m["model_id"]: m for m in items if m.get("model_id")}
            self.fetched_at = time.time()
            self.cache_file.write_text(json.dumps({"fetched_at": self.fetched_at, "models": items},
                                                  ensure_ascii=False), encoding="utf-8")
        return True

    def start_auto_refresh(self):
        def loop():
            while True:
                self.refresh()
                self.refresh_rankings()
                time.sleep(1800)
        threading.Thread(target=loop, daemon=True).start()

    def age_text(self):
        if not self.fetched_at:
            return "还没拿到价格"
        return datetime.datetime.fromtimestamp(self.fetched_at).strftime("%m-%d %H:%M 更新")

    def get(self, model_id):
        return self.models.get(model_id)

    def list(self, kind):
        return [m for m in self.models.values() if kind_of(m) == kind and m.get("status", "available") == "available"]

    # ------------------------------------------------------------ prices (USD)
    def text_price(self, model_id):
        """(in, out, cache) USD per 1M tokens at the current time, or None."""
        m = self.get(model_id)
        if not m:
            return None
        p = m.get("pricing") or {}
        inp, out, cache = _f(p.get("input_per_1m")), _f(p.get("output_per_1m")), _f(p.get("cache_read_per_1m"))
        # Peak-hour pricing (rules are in Asia/Shanghai time = UTC+8).
        now = (datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=8)).strftime("%H:%M")
        for r in m.get("pricing_rules") or []:
            if r.get("dimension") == "peak_time" and r.get("start_time", "") <= now < r.get("end_time", ""):
                rate = _f(r.get("rate")) or 1
                inp = _f(r.get("input_per_1m")) or inp * rate
                out = _f(r.get("output_per_1m")) or out * rate
                cache = cache * rate
        if inp == 0 and out == 0:
            return None
        return inp, out, cache or inp

    def peak_note(self, model_id):
        m = self.get(model_id) or {}
        rules = [r for r in m.get("pricing_rules") or [] if r.get("dimension") == "peak_time"]
        if not rules:
            return ""
        return "高峰 %s 加价×%s" % ("、".join(r.get("label", "") for r in rules), rules[0].get("rate", "?"))

    def _img_tokens(self, model_id):
        if model_id.startswith("gpt-image"):
            return GPT_IMAGE_TOKENS
        return IMAGE_TOKENS_EST.get(model_id, DEFAULT_IMAGE_TOKENS)

    def image_price(self, model_id, big=False):
        """(usd_per_image, is_estimate) or None."""
        m = self.get(model_id)
        if not m:
            return None
        tiers = m.get("price_tiers") or []
        want = "image_output_large" if big else "image_output_small"
        for t in tiers:
            if t.get("bucket") == want and t.get("unit") == "张":
                return _f(t["price"]), False
        for t in tiers:
            if t.get("unit") == "张" and t.get("bucket", "").startswith("image_output"):
                return _f(t["price"]), big  # asked for large but only one tier listed: mark as estimate
        for t in tiers:  # token billed
            if t.get("bucket") == "image_output" and t.get("unit") == "M":
                toks = self._img_tokens(model_id)
                return _f(t["price"]) * toks / 1e6, True
        p = m.get("pricing") or {}
        if _f(p.get("per_call_price")):
            return _f(p["per_call_price"]), False
        if _f(p.get("output_per_1m")):
            toks = self._img_tokens(model_id)
            return _f(p["output_per_1m"]) * toks / 1e6, True
        return None

    def video_price(self, model_id, seconds=5, resolution="720p", mode="图生视频", audio=True):
        """(usd, is_estimate) for one clip, or None."""
        m = self.get(model_id)
        if not m:
            return None
        res = resolution.upper()
        tiers = m.get("price_tiers") or []

        def score(t):
            label = t.get("label", "")
            s = 0
            if res in label.upper():
                s += 4
            if mode in label:
                s += 2
            if ("无音频" in label) == (not audio):
                s += 1
            return s

        per_sec = [t for t in tiers if t.get("unit") == "秒"]
        if per_sec:
            t = max(per_sec, key=score)
            return _f(t["price"]) * seconds, False
        per_tok = [t for t in tiers if t.get("unit") == "M"]
        if per_tok or _f((m.get("pricing") or {}).get("output_per_1m")):
            price = _f(max(per_tok, key=score)["price"]) if per_tok else _f(m["pricing"]["output_per_1m"])
            toks = SEEDANCE_TOKENS_PER_SEC.get(resolution.lower(), SEEDANCE_TOKENS_PER_SEC["720p"]) * seconds
            return price * toks / 1e6, True
        return None

    def resolutions(self, model_id):
        m = self.get(model_id) or {}
        found = set()
        for t in m.get("price_tiers") or []:
            label = (t.get("label") or "").upper()
            for r in RES_ORDER:
                if r in label:
                    found.add(r)
        return [r for r in RES_ORDER if r in found]

    def pick_resolution(self, model_id, wanted="720p"):
        """Return a resolution the model is priced for, closest to the wanted one."""
        avail = self.resolutions(model_id)
        w = wanted.upper()
        if not avail or w in avail:
            return wanted.lower()
        idx = RES_ORDER.index(w) if w in RES_ORDER else 1
        best = min(avail, key=lambda r: (abs(RES_ORDER.index(r) - idx), RES_ORDER.index(r)))
        return best.lower()

    def unit_cost(self, model_id, rate=7.1):
        """Comparable CNY cost: per script (text), per image, per 5s clip (video)."""
        m = self.get(model_id)
        if not m:
            return None
        k = kind_of(m)
        if k == "text":
            p = self.text_price(model_id)
            return (4000 * p[0] + 2000 * p[1]) / 1e6 * rate if p else None
        if k == "image":
            p = self.image_price(model_id)
            return p[0] * rate if p else None
        if k == "video":
            p = self.video_price(model_id, 5, self.pick_resolution(model_id, "720p"))
            return p[0] * rate if p else None
        return None

    # ------------------------------------------------------------ rankings
    def refresh_rankings(self, force=False):
        cache = self.cache_file.with_name("rankings.json")
        if not force and cache.exists() and time.time() - cache.stat().st_mtime < 24 * 3600 and getattr(self, "ranks", None):
            return True
        ranks = {}
        try:
            for kind, boards in RANK_BOARDS.items():
                best, pcts = {}, {}
                for typ, metric, label in boards:
                    d = requests.get(RANKINGS_URL % (typ, metric), timeout=20).json()["data"]
                    total = d.get("total") or len(d.get("items") or [])
                    seen = set()
                    for it in d.get("items") or []:
                        mid = it.get("modelgo_id")
                        if not mid or not it.get("is_integrated") or mid in seen:
                            continue
                        seen.add(mid)  # items are sorted, first = best variant
                        pcts.setdefault(mid, []).append(1 - (it["rank"] - 1) / max(total, 1))
                        cur = best.get(mid)
                        if cur is None or it["rank"] < cur["rank"]:
                            best[mid] = {"board": label, "rank": it["rank"], "total": total,
                                         "score": it.get("value"), "variant": it.get("model_name", "")}
                for mid, v in best.items():
                    v["pct"] = round(sum(pcts[mid]) / len(pcts[mid]), 4)
                ranks[kind] = best
        except Exception:  # noqa
            if cache.exists():
                self.ranks = json.loads(cache.read_text(encoding="utf-8"))
            return False
        self.ranks = ranks
        cache.write_text(json.dumps(ranks, ensure_ascii=False), encoding="utf-8")
        return True

    def load_cached_rankings(self):
        cache = self.cache_file.with_name("rankings.json")
        self.ranks = json.loads(cache.read_text(encoding="utf-8")) if cache.exists() else {}

    def rank_of(self, model_id):
        m = self.get(model_id)
        if not m:
            return None
        return (getattr(self, "ranks", {}) or {}).get(kind_of(m), {}).get(model_id)

    def quality_text(self, model_id):
        r = self.rank_of(model_id)
        if not r:
            return "暂无评测"
        return "%s第%d名/%d（%s分）" % (r["board"], r["rank"], r["total"], r["score"])

    def recommend(self, kind, rate=7.1):
        """Data-driven picks among available, ranked models: best / value / cheapest."""
        rows = []
        for m in self.list(kind):
            mid = m["model_id"]
            r = self.rank_of(mid)
            c = self.unit_cost(mid, rate)
            if r and c:
                rows.append((mid, r.get("pct", 0), c))
        if not rows:
            return {}
        best = max(rows, key=lambda x: (x[1], -x[2]))
        floor = min(x[1] for x in rows) - 0.05
        value = max(rows, key=lambda x: (x[1] - floor) / x[2])
        pcts = sorted(x[1] for x in rows)
        median = pcts[len(pcts) // 2]
        cheap = min([x for x in rows if x[1] >= median], key=lambda x: x[2])
        return {"best": best[0], "value": value[0], "cheap": cheap[0]}

    # ------------------------------------------------------------ display
    def summary(self, model_id, rate=7.1):
        """One short Chinese line: price for a typical use, discount, flags."""
        m = self.get(model_id)
        if not m:
            return "目录里没有这个模型"
        k = kind_of(m)
        if k == "text":
            p = self.text_price(model_id)
            s = "输入 ¥%.2f / 输出 ¥%.2f 每百万token" % (p[0] * rate, p[1] * rate) if p else "价格未知"
            peak = self.peak_note(model_id)
            if peak:
                s += "（%s）" % peak
        elif k == "image":
            p = self.image_price(model_id)
            s = ("约 ¥%.2f/张%s" % (p[0] * rate, "（估）" if p[1] else "")) if p else "价格未知"
        elif k == "video":
            res = self.pick_resolution(model_id, "720p")
            p = self.video_price(model_id, 5, res)
            s = ("5秒%s 约 ¥%.2f%s" % (res, p[0] * rate, "（估）" if p[1] else "")) if p else "价格未知"
        else:
            s = ""
        promo = (m.get("promotion") or {}).get("discount_label")
        if promo:
            s += " · " + promo
        if m.get("is_new"):
            s += " · 新"
        return s

    def brief(self, model_id, rate=7.1):
        m = self.get(model_id) or {}
        return {"model": model_id, "name": m.get("display_name", model_id),
                "price": self.summary(model_id, rate),
                "quality": self.quality_text(model_id),
                "released": m.get("released_at", ""),
                "about": (m.get("description") or "")[:70]}
