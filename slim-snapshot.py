#!/usr/bin/env python3
"""比价空间 GitHub 单文件版后端减法：内嵌快照瘦身。

把 index.html 数据层里的 SNAPSHOT / EXTRA_SNAPSHOT（v1 对象格式）压成
紧凑的 v2 格式（SNAPSHOT_JSON 字符串，页面打开时不解析、第一次真正
需要快照兜底时才懒解析，见数据层 ensureSnapshot）：

- 只留必要字段：huntlow 池去掉几乎全空的 orig（有原价时稀疏保留）、
  时间戳改相对分钟、标题/店名/分类/平台/链接前缀走共享字典，
  同店同商品多源只存一份文本、来源在搜索合并时并列。
- 每商品只留够用的前 N 条：卡网大全每商品留 60 条（原 100）、
  BiWu 每商品留 30 条（原每页 30、多页合并后可达 60），按买法×
  长质保分层轮取最便宜的——只按价格截断会把代充/长质保整类砍没；
  huntlow 每商品 150 条不砍（尾部才是能展示的标准报价，砍了会丢
  冠军候选），PriceMemo 本就约 12 条不砍。
- 砍冗余文本：PriceAI 套餐 md 只留速览行 + 报价表，FAQ 等散文删掉
  （解析器只读这些行，速览数字与报价不变）。
- 页头 favicon 若是整张大图，缩到 64px（正文主视觉图不动）。

用法：
    python3 slim-snapshot.py index.html          # 瘦身并报告前后对比
    python3 slim-snapshot.py --check index.html  # 只报告，不写文件

幂等：已经是 v2 时直接报告并退出。重新生成 index.html 后，先跑本
脚本，再跑 escape-inline-scripts.py 自检，最后推送。
数据层必须带 ensureSnapshot 解码器（标记 BIJIA_SNAPSHOT_V2），没有
就报错停下，避免把快照压成页面读不懂的格式。
"""

import base64
import collections
import io
import json
import re
import sys

CARDNAV_KEEP = 60
BIWU_KEEP = 30


def extract_json(html, marker):
    i = html.index(marker) + len(marker)
    obj, end = json.JSONDecoder().raw_decode(html[i:])
    return obj, i, i + end


def strip_md(md):
    """只留解析器读的行：报价表、数据更新时间、速览与官方价行。"""
    keep = []
    for line in md.split("\n"):
        if (
            line.startswith("|")
            or "数据更新于" in line
            or "收录了" in line
            or "按买法" in line
            or "官方订阅最便宜" in line
        ):
            keep.append(line)
    return "\n".join(keep)


def guess_group(title):
    """粗分买法×长质保，只为分层保留，不参与页面分类。"""
    t = title.lower()
    if re.search(r"车位|拼车|合租|家庭组", t):
        delivery = "车位"
    elif re.search(r"卡密|cdk|兑换码|激活码", t):
        delivery = "卡密"
    elif re.search(r"代充|直充|直冲|充自己|充值自己", t):
        delivery = "代充"
    elif re.search(r"成品|独享|账密|直登|未接马|已接马", t):
        delivery = "成品号"
    else:
        delivery = "未标明"
    wm = re.search(r"质保\s*(\d+)\s*(天|月)", t)
    long_warranty = bool(wm) and (wm.group(2) == "月" or int(wm.group(1)) >= 28)
    warranty = "长质保" if long_warranty or re.search(r"质保一个月|质保订阅|全程质保", t) else ""
    return delivery + warranty


def stratified_cap(rows, keep):
    """每组按价格排好，轮流取各组最便宜的，直到够数。"""
    if len(rows) <= keep:
        return rows
    groups = {}
    for r in rows:
        groups.setdefault(guess_group(r[0]), []).append(r)
    for g in groups.values():
        g.sort(key=lambda r: r[1])
    order = sorted(groups.values(), key=lambda g: g[0][1])
    out, depth = [], 0
    while len(out) < keep:
        progressed = False
        for g in order:
            if depth < len(g) and len(out) < keep:
                out.append(g[depth])
                progressed = True
        if not progressed:
            break
        depth += 1
    return out

class Dict:
    def __init__(self):
        self.items = []
        self.index = {}

    def add(self, value):
        value = value or ""
        if value not in self.index:
            self.index[value] = len(self.items)
            self.items.append(value)
        return self.index[value]


def url_split(url, prefix_counter):
    """链接拆成 (前缀, 余下)：常见前缀进字典，冷门链接整条存。"""
    cut = url.rfind("/") + 1
    prefix, rest = url[:cut], url[cut:]
    if rest and prefix_counter.get(prefix, 0) >= 3:
        return prefix, rest
    return "", url


def compact(snap, extra):
    titles, shops_d, cats, platforms, prefixes = Dict(), Dict(), Dict(), Dict(), Dict()
    pool = snap["huntlow"]["pool"]
    cardnav = extra.get("cardnav", {})
    biwu = extra.get("biwu", {})
    pricememo = extra.get("pricememo", {})

    # 卡网大全 / BiWu 每商品只留够用条数，按买法×长质保分层轮取
    for slug, v in cardnav.items():
        v["rows"] = stratified_cap(v["rows"], CARDNAV_KEEP)
    for slug, v in biwu.items():
        v["rows"] = stratified_cap(v["rows"], BIWU_KEEP)

    all_urls = [r["url"] for r in pool]
    for src in (cardnav, biwu, pricememo):
        for v in src.values():
            all_urls += [r[2] for r in v["rows"]]
    prefix_counter = collections.Counter(u[: u.rfind("/") + 1] for u in all_urls)

    def url_parts(url):
        prefix, rest = url_split(url, prefix_counter)
        return (prefixes.add(prefix) if prefix else -1), rest

    fetched_at = snap["huntlow"]["fetchedAt"]
    orig_map = {}
    pool_rows = []
    for i, r in enumerate(pool):
        if r.get("orig") is not None and r["orig"] > r["price"]:
            orig_map[str(i)] = r["orig"]
        p_idx, rest = url_parts(r["url"])
        pool_rows.append([
            titles.add(r["name"]),
            r["price"],
            p_idx,
            rest,
            r["stock"] if r["stock"] is not None else -1,
            r["shop"],
            round((fetched_at - r["t"]) / 60000) if r.get("t") else -1,
            shops_d.add(r["shopName"]),
            cats.add(r["category"]),
        ])

    def runs(idxs):
        out = []
        for i in idxs:
            if out and out[-1][0] + out[-1][1] == i:
                out[-1][1] += 1
            else:
                out.append([i, 1])
        return out

    slug_list = []
    slug_index = {}

    def slug_idx(slug):
        if slug not in slug_index:
            slug_index[slug] = len(slug_list)
            slug_list.append(slug)
        return slug_index[slug]

    shop_rows = []
    for s in snap["huntlow"]["shops"]:
        shop_rows.append([
            shops_d.add(s["name"]),
            s["url"],
            platforms.add(s["platform"]),
            s["count"],
            s["lowest"],
            [slug_idx(x) for x in s["slugs"]],
        ])

    def extra_rows(src, kind):
        out = {}
        for slug, v in src.items():
            rows = []
            for r in v["rows"]:
                p_idx, rest = url_parts(r[2])
                if kind == "cardnav":
                    # [title, price, url, stock, inStock, t, shop, platform, category]
                    base = v.get("generatedAt") or fetched_at
                    rows.append([
                        titles.add(r[0]), r[1], p_idx, rest,
                        r[3] if r[3] is not None else -1, r[4],
                        round((base - r[5]) / 60000) if r[5] else -1,
                        shops_d.add(r[6]), platforms.add(r[7]), cats.add(r[8]),
                    ])
                else:
                    # [title, price, url, shop, platform, stockText, updated]
                    stock_text = r[5] or ""
                    m = re.search(r"(?:库存|有货\s*·)\s*(\d+)", stock_text)
                    rows.append([
                        titles.add(r[0]), r[1], p_idx, rest,
                        shops_d.add(r[3]), platforms.add(r[4]),
                        int(m.group(1)) if m else -1,
                        1 if re.search(r"缺货|无货|售罄", stock_text) else 0,
                        r[6] or "",
                    ])
            entry = {"rows": rows}
            for k in ("total", "generatedAt", "latest"):
                if k in v:
                    entry[k] = v[k]
            out[slug] = entry
        return out

    return {
        "v": 2,
        "asOf": snap["asOf"],
        "extraAsOf": extra.get("asOf", ""),
        "catalogMd": strip_md(snap["catalogMd"]),
        "officialMd": strip_md(snap["officialMd"]),
        "apiMd": strip_md(snap["apiMd"]),
        "plans": {slug: strip_md(md) for slug, md in snap["plans"].items()},
        "dict": {
            "title": titles.items,
            "shop": shops_d.items,
            "cat": cats.items,
            "platform": platforms.items,
            "urlPrefix": prefixes.items,
        },
        "huntlow": {
            "fetchedAt": fetched_at,
            "pool": pool_rows,
            "orig": orig_map,
            "bySlug": {slug: runs(idxs) for slug, idxs in snap["huntlow"]["bySlug"].items()},
            "shops": shop_rows,
            "slugList": slug_list,
        },
        "extra": {
            "cardnav": extra_rows(cardnav, "cardnav"),
            "biwu": extra_rows(biwu, "biwu"),
            "pricememo": extra_rows(pricememo, "pricememo"),
        },
    }


def counts(snap, extra):
    def rows(src):
        return sum(len(v["rows"]) for v in src.values())

    return {
        "huntlow池": len(snap["huntlow"]["pool"]),
        "商家": len(snap["huntlow"]["shops"]),
        "卡网大全行": rows(extra.get("cardnav", {})),
        "BiWu行": rows(extra.get("biwu", {})),
        "PriceMemo行": rows(extra.get("pricememo", {})),
        "套餐md": len(snap["plans"]),
    }


def shrink_favicon(html):
    """页头 favicon 若塞了整张大图，缩到 64px；正文主视觉图不动。"""
    head_end = html.find("</head>")
    m = re.search(r"data:image/webp;base64,([A-Za-z0-9+/=]+)", html[:head_end])
    if not m or len(m.group(1)) < 20000:
        return html, 0
    try:
        from PIL import Image
    except ImportError:
        print("提醒：没有 PIL，favicon 大图没缩（不影响功能）")
        return html, 0
    raw = base64.b64decode(m.group(1))
    img = Image.open(io.BytesIO(raw)).convert("RGB")
    img.thumbnail((64, 64))
    buf = io.BytesIO()
    img.save(buf, "WEBP", quality=82)
    small = base64.b64encode(buf.getvalue()).decode()
    html = html[: m.start(1)] + small + html[m.end(1):]
    return html, len(m.group(1)) - len(small)


def main():
    args = [a for a in sys.argv[1:] if a != "--check"]
    check_only = "--check" in sys.argv
    if len(args) != 1:
        print(__doc__)
        return 2
    path = args[0]
    html = open(path, encoding="utf-8").read()
    before = len(html.encode())

    if "const SNAPSHOT_JSON = " in html:
        print(f"已是 v2 紧凑快照（{before} 字节），不用再瘦身。")
        return 0
    if "BIJIA_SNAPSHOT_V2" not in html:
        print("错误：数据层没有 ensureSnapshot 解码器（BIJIA_SNAPSHOT_V2 标记），先补解码器再瘦身。")
        return 1

    snap, snap_start, snap_end = extract_json(html, "const SNAPSHOT = ")
    extra, extra_start, extra_end = extract_json(html, "const EXTRA_SNAPSHOT = ")
    before_counts = counts(snap, extra)
    before_snap_bytes = len(html[snap_start:snap_end].encode()) + len(
        html[extra_start:extra_end].encode()
    )

    compacted = compact(snap, extra)
    after_counts = {
        "huntlow池": len(compacted["huntlow"]["pool"]),
        "商家": len(compacted["huntlow"]["shops"]),
        "卡网大全行": sum(len(v["rows"]) for v in compacted["extra"]["cardnav"].values()),
        "BiWu行": sum(len(v["rows"]) for v in compacted["extra"]["biwu"].values()),
        "PriceMemo行": sum(len(v["rows"]) for v in compacted["extra"]["pricememo"].values()),
        "套餐md": len(compacted["plans"]),
    }
    payload = json.dumps(compacted, ensure_ascii=False, separators=(",", ":"))
    # 作为 JS 字符串字面量嵌入：页面打开不解析，ensureSnapshot 时才 JSON.parse
    literal = json.dumps(payload, ensure_ascii=False)
    replacement = "const SNAPSHOT_JSON = " + literal + ";"
    # SNAPSHOT 与 EXTRA_SNAPSHOT 相邻（中间只有分号换行），整段替换
    html = html[: snap_start - len("const SNAPSHOT = ")] + replacement + html[extra_end + 1:]
    html, favicon_saved = shrink_favicon(html)
    after = len(html.encode())

    print(f"快照 JSON：{before_snap_bytes} -> {len(payload.encode())} 字节"
          f"（-{100 - len(payload.encode()) * 100 // before_snap_bytes}%）")
    print(f"条数：{before_counts} -> {after_counts}")
    if favicon_saved:
        print(f"favicon 缩小：省 {favicon_saved} 字符")
    print(f"index.html：{before} -> {after} 字节（-{100 - after * 100 // before}%）")
    if check_only:
        print("（--check 只报告，没写文件）")
        return 0
    open(path, "w", encoding="utf-8").write(html)
    print("已写入。接着跑：python3 escape-inline-scripts.py index.html")
    return 0


if __name__ == "__main__":
    sys.exit(main())
