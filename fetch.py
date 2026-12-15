"""条例のコピペ系譜図：全国の自治体の例規集から、テーマ別（空家、手話言語、ケアラー支援、カスハラ防止など）の条例の本文を集め、
文章の似かた（5文字の断片のジャカード係数）を測って、制定日の早い順に「どこから広がったか」を推定する。"""
import concurrent.futures as cf
import datetime as dt
import html as H
import json
import os
import time
import re
import unicodedata
from collections import Counter, defaultdict
from urllib.parse import urlparse, urljoin

from lib import oc

LIST_PAGE = "https://www.digital.go.jp/resources/data_local_governments"
THEMES = {"空家対策": r"空家|空き家", "太陽光・再エネ設備の規制": r"太陽光|再生可能エネルギー発電設備", "手話言語": r"手話",
          "ケアラー支援": r"ケアラー", "カスタマーハラスメント防止": r"カスタマーハラスメント|カスハラ", "子どもの権利": r"子どもの権利|子ども権利|こどもの権利",
          "自転車の安全利用・保険": r"自転車.*(安全|保険)", "客引き防止": r"客引き", "犯罪被害者支援": r"犯罪被害者",
          "脱炭素・気候変動": r"脱炭素|気候変動|ゼロカーボン", "乾杯条例": r"乾杯", "歯と口腔の健康": r"歯科口腔|歯と口",
          "がん対策": r"がん対策", "食品ロス削減": r"食品ロス", "自治基本条例": r"自治基本条例|まちづくり基本条例", "議会基本条例": r"議会基本条例",
          "ポイ捨て防止": r"ポイ捨て|散乱", "盛土規制": r"盛土|土砂等の埋立", "多様性・パートナーシップ": r"多様性|パートナーシップ|性的指向",
          "差別解消・ヘイト": r"差別|ヘイト"}
REIKI_PATHS = ["/reiki/reiki_menu.html", "/reiki_int/reiki_menu.html", "/reiki/index.html", "/d1w_reiki/reiki.html"]
MAX_PAGES = 45
WORKERS = 4
ERA = {"明治": 1867, "大正": 1911, "昭和": 1925, "平成": 1988, "令和": 2018}


def munis():
    csv = oc.links(LIST_PAGE, r"\.csv$")
    oc.check(csv, "自治体一覧（CSV）が見つかりません")
    df = oc.read_csv(oc.get(csv[0], cache="lglist.csv"))
    c_code, c_name = oc.col(df, "団体コード"), oc.col(df, "団体名")
    c_url = oc.col(df, "自治体サイト", required=False) or oc.col(df, "URL1")
    out = []
    for _, r in df.iterrows():
        u = str(r[c_url]).strip()
        if not u.startswith("http"):
            continue
        p = urlparse(u)
        out.append({"code": str(r[c_code])[:5], "name": str(r[c_name]), "home": "%s://%s/" % (p.scheme, p.netloc)})
    oc.check(len(out) > 1000, "自治体が少なすぎます(%d)" % len(out))
    return out


def text_of(b):
    s = oc.decode(b)
    s = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", s, flags=re.S | re.I)
    s = re.sub(r"<[^>]+>", " ", s)
    return re.sub(r"\s+", " ", H.unescape(s)).strip()


def enact_date(t):
    m = re.search(r"(明治|大正|昭和|平成|令和)\s*(元|\d+)\s*年\s*(\d+)\s*月\s*(\d+)\s*日\s*(?:[^\s]{0,8})?条例第", unicodedata.normalize("NFKC", t))
    if not m:
        return None
    y = ERA[m.group(1)] + (1 if m.group(2) == "元" else int(m.group(2)))
    try:
        return dt.date(y, int(m.group(3)), int(m.group(4))).isoformat()
    except ValueError:
        return None


import threading
_host_locks = {}
_hl = threading.Lock()


def _host_lock(url):
    h = urlparse(url).netloc
    with _hl:
        return _host_locks.setdefault(h, threading.Lock())


_orig_get = oc.get


HOST_WAIT = float(os.environ.get("JOREI_HOST_WAIT", "3"))
_host_last, _host_pause = {}, {}


def _get(url, *a, **k):
    """同じホストには同時に1本だけ、最低3秒あける。429が出たらそのホストを10分休ませる。"""
    h = urlparse(url).netloc
    with _host_lock(url):
        wait = max(_host_last.get(h, 0) + HOST_WAIT, _host_pause.get(h, 0)) - time.time()
        if wait > 0:
            time.sleep(wait)
        try:
            return _orig_get(url, *a, **k)
        except oc.DataError as e:
            if "429" in str(e):
                _host_pause[h] = time.time() + 600
                oc.log("pause host 10min", h)
            raise
        finally:
            _host_last[h] = time.time()


oc.get = _get


def crawl_muni(m):
    """自治体の例規集を探し、テーマに合う条例の本文を集める。"""
    res = []
    try:
        home = oc.decode(oc.get(m["home"], retries=1, timeout=40))
    except oc.DataError:
        return m, res, "home"
    entry = None
    for u, t, b in oc.anchors(m["home"], r".", html=home):
        if "例規" in t:
            entry = u
            break
    cands = [entry] if entry else [urljoin(m["home"], p) for p in REIKI_PATHS]
    start = None
    for c in cands:
        try:
            h = oc.decode(oc.get(c, retries=1, timeout=40))
            start = (c, h)
            break
        except oc.DataError:
            continue
    if not start:
        return m, res, "noreiki"
    base = start[0].rsplit("/", 1)[0]
    host = urlparse(start[0]).netloc
    queue, seen, hits = [start], {start[0]}, {}
    pages = 0
    while queue and pages < MAX_PAGES:
        u, h = queue.pop(0)
        pages += 1
        for link, t, b in oc.anchors(u, r".", html=h):
            if urlparse(link).netloc != host:
                continue
            t = unicodedata.normalize("NFKC", t)
            if t.endswith("条例") and any(re.search(p, t) for p in THEMES.values()) and "施行規則" not in t:
                hits.setdefault(link, t)
            elif link not in seen and (link.startswith(base) or "reiki" in link) and re.search(r"\.html?$", link) and \
                    re.search(r"taikei|mokuji|menu|index|list|bunrui|reiki_kana|50on|aiueo", link, re.I) and len(seen) < 300:
                seen.add(link)
                try:
                    queue.append((link, oc.decode(oc.get(link, retries=1, timeout=40))))
                except oc.DataError:
                    pass
    for link, title in list(hits.items())[:40]:
        try:
            t = text_of(oc.get(link, retries=1, timeout=40, cache="j/%s_%s" % (m["code"], re.sub(r"\W", "_", link[-50:]))))
        except oc.DataError:
            continue
        theme = next(k for k, p in THEMES.items() if re.search(p, title))
        res.append({"code": m["code"], "muni": m["name"], "title": title, "theme": theme, "url": link, "date": enact_date(t), "text": t[:20000]})
    return m, res, "ok"


def shingles(t, muni):
    t = unicodedata.normalize("NFKC", t).replace(muni, "◯")
    t = re.sub(r"[\s　]|第[一二三四五六七八九十百\d]+条|\d+", "", t)
    return {hash(t[i:i + 5]) for i in range(0, max(0, len(t) - 4))}


def run():
    saved = oc.RAW / "cache" / "jorei_got.json"
    prog = oc.RAW / "cache" / "jorei_progress.jsonl"
    if saved.exists() and not prog.exists() and (dt.datetime.now().timestamp() - saved.stat().st_mtime) < 20 * 86400:
        d = json.loads(saved.read_text(encoding="utf-8"))
        got, status = d["got"], Counter(d["status"])
        oc.log("reuse crawl", len(got))
    else:
        ms = munis()
        got, status = [], Counter()
        # 途中経過を1自治体ずつ保存し、中断しても続きから再開できるようにする
        # 同じ自治体が複数行あれば最後の行を使う。トップページに届かなかった（"home"）自治体は
        # 回線の一時的な不調のことが多いので、再開時にもう一度試す。
        last = {}
        if prog.exists():
            for line in prog.read_text(encoding="utf-8").splitlines():
                try:
                    d = json.loads(line)
                except ValueError:
                    continue
                last[d["code"]] = d
        done = set()
        for code, d in last.items():
            if d["st"] == "home":
                continue
            done.add(code)
            got += d["res"]
            status[d["st"]] += 1
        oc.log("resume", len(done), "munis")
        ms = [m for m in ms if m["code"] not in done]
        pf = open(prog, "a", encoding="utf-8")
        with cf.ThreadPoolExecutor(WORKERS) as ex:
            for i, (m, res, st) in enumerate(ex.map(crawl_muni, ms)):
                got += res
                status[st] += 1
                pf.write(json.dumps({"code": m["code"], "st": st, "res": res}, ensure_ascii=False) + "\n")
                pf.flush()
                if i % 100 == 0:
                    oc.log("munis", i, "/", len(ms), dict(status), "ordinances", len(got))
        pf.close()
        saved.write_text(json.dumps({"got": got, "status": dict(status)}, ensure_ascii=False), encoding="utf-8")
    oc.log("status", dict(status))
    oc.check(status["ok"] > 300 and len(got) > 500, "集めた条例が少なすぎます（例規集%d、条例%d）" % (status["ok"], len(got)))
    for g in got:
        g["sh"] = shingles(g["text"], g["muni"])
    edges, rows = [], []
    for theme in THEMES:
        xs = sorted([g for g in got if g["theme"] == theme and g["date"] and len(g["sh"]) > 80], key=lambda g: g["date"])
        for i, g in enumerate(xs):
            best, bs = None, 0.0
            for p in xs[:i]:
                if p["code"] == g["code"] or p["date"] >= g["date"]:
                    continue
                inter = len(g["sh"] & p["sh"])
                s = inter / (len(g["sh"] | p["sh"]) or 1)
                if s > bs:
                    best, bs = p, s
            g["parent"], g["sim"] = (best, bs) if best and bs >= 0.35 else (None, bs)
            if g["parent"]:
                edges.append((best, g, bs))
    kids = Counter(id(a) for a, b, s in edges)
    desc = defaultdict(int)
    by_id = {id(g): g for g in got}
    for a, b, s in sorted(edges, key=lambda e: e[1]["date"], reverse=True):
        desc[id(a)] += 1 + desc[id(b)]
    origin = sorted([{"muni": g["muni"], "title": g["title"], "theme": g["theme"], "date": g["date"], "kids": kids[i], "desc": desc[i], "title_url": g["url"]}
                     for i, g in by_id.items() if kids[i] > 0], key=lambda r: (-r["desc"], -r["kids"]))
    pairs = sorted([{"child": b["muni"], "parent": a["muni"], "theme": b["theme"], "sim": s, "date": b["date"], "pdate": a["date"], "title": b["title"], "title_url": b["url"]}
                    for a, b, s in edges], key=lambda r: -r["sim"])
    themes = []
    for theme in THEMES:
        xs = [g for g in got if g["theme"] == theme]
        if not xs:
            continue
        dated = sorted([g for g in xs if g["date"]], key=lambda g: g["date"])
        cp = [g for g in dated if g.get("parent")]
        themes.append({"theme": theme, "n": len(xs), "first": "%s（%s）" % (dated[0]["muni"], dated[0]["date"]) if dated else "",
                       "copy": len(cp) / len(dated) if dated else None,
                       "sim": (sorted(g.get("sim") or 0 for g in dated)[len(dated) // 2]) if dated else None})
    themes.sort(key=lambda r: -r["n"])
    meth = ("デジタル庁の自治体一覧からたどれる各自治体の例規集を%dページまで巡回し、題名がテーマに合う条例の本文を集めました。"
            "似かた＝本文（自治体名・条番号・数字を除く）を5文字ずつの断片に分けたときの重なり（ジャカード係数）。"
            "同じテーマの条例のうち、制定日がより早く、似かたが0.35以上で最も似ているものを『元』と推定しました。国のひな形や県のモデル条例を各自治体が参考にした場合も、ここでは似た条例どうしのつながりとして表れます。" % MAX_PAGES)
    meth_en = "Ordinance texts from municipal online code books; similarity = Jaccard on 5-char shingles; parent = most similar earlier ordinance (>=0.35) in the same theme."
    R = [{"id": "origin", "tab": "広がった元", "tab_en": "Origins", "title": "文章が多くの自治体に広がった条例（元と推定）", "title_en": "Ordinances most copied",
          "desc": "『子孫』＝この条例からたどれる、似た文章の条例の数（孫以降を含む）。", "rows": origin, "method": meth, "method_en": meth_en,
          "share_label": "muni", "share_value": "desc", "trend": oc.trend(origin, "theme", 50, "件", "件"),
          "columns": [{"key": "muni", "label": "自治体", "label_en": "Municipality"}, {"key": "title", "label": "条例", "label_en": "Ordinance", "type": "link"},
                      {"key": "date", "label": "制定日", "label_en": "Enacted"}, {"key": "desc", "label": "子孫の数", "label_en": "Descendants", "type": "num", "bar": True},
                      {"key": "kids", "label": "直接の子", "label_en": "Direct", "type": "num"}, {"key": "theme", "label": "テーマ", "label_en": "Theme"}]},
         {"id": "pairs", "tab": "そっくりな条例", "tab_en": "Near-copies", "title": "文章がそっくりな条例の組み合わせ", "title_en": "Most similar pairs",
          "rows": pairs[:3000], "method": meth, "method_en": meth_en, "share_label": "child", "share_value": "sim",
          "columns": [{"key": "child", "label": "あとから制定", "label_en": "Later"}, {"key": "parent", "label": "先に制定（元と推定）", "label_en": "Earlier"},
                      {"key": "sim", "label": "似かた", "label_en": "Similarity", "type": "num", "fmt": "pct", "bar": True}, {"key": "theme", "label": "テーマ", "label_en": "Theme"},
                      {"key": "title", "label": "条例", "label_en": "Ordinance", "type": "link"}, {"key": "date", "label": "制定日", "label_en": "Enacted"}, {"key": "pdate", "label": "元の制定日", "label_en": "Parent enacted"}]},
         {"id": "theme", "tab": "テーマ別", "tab_en": "By theme", "title": "テーマ別 集めた条例と、似た文章のある割合", "title_en": "By theme",
          "rows": themes, "method": meth, "method_en": meth_en, "share_label": "theme", "share_value": "n",
          "columns": [{"key": "theme", "label": "テーマ", "label_en": "Theme"}, {"key": "n", "label": "集めた条例", "label_en": "Ordinances", "type": "num", "bar": True},
                      {"key": "copy", "label": "先行の条例と似ている割合", "label_en": "Share with a parent", "type": "num", "fmt": "pct"},
                      {"key": "first", "label": "最初に制定（集めた中で）", "label_en": "First"}]}]
    meta = {"data_period": "%s 時点の例規集" % dt.date.today().isoformat(),
            "stats": [{"label": "例規集を読めた自治体", "label_en": "Municipalities read", "value": status["ok"], "unit": "団体"},
                      {"label": "集めた条例", "label_en": "Ordinances", "value": len(got), "unit": "本"},
                      {"label": "先行の条例とそっくりな条例", "label_en": "With a parent", "value": len(edges), "unit": "本"}],
            "sources": [{"name": "各自治体の例規集", "org": "各自治体", "url": LIST_PAGE, "license": "条例は著作権の対象外（著作権法13条）"}]}
    search = [{"n": "%s %s" % (g["muni"], g["title"]), "s": g["theme"], "k": [["制定日", g["date"] or "不明"]] + ([["元と推定", g["parent"]["muni"]]] if g.get("parent") else []), "u": g["url"]} for g in got]
    oc.write(meta, R, search=search)


if __name__ == "__main__":
    oc.main(run)
