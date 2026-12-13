"""免 key 的自动联网检索：Bing 中国站 + 百度移动版。

只用标准库，供 server.py 在“用户问题明显需要最新信息”时做一次预检索，
把结果拼进提示词；agent 自己的 web_search 工具仍可继续补充。
"""

from __future__ import annotations

import html
import json
import re
import time
import urllib.parse
import urllib.request

PC_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
)
MOBILE_UA = (
    "Mozilla/5.0 (Linux; Android 13; Pixel 7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/122.0.0.0 Mobile Safari/537.36"
)
BAIDU_VERIFY = ("安全验证", "验证码", "wappass")

# 明显需要“新信息”的说法；命中才自动联网，避免每句话都去搜。
TRIGGERS = re.compile(
    r"(最新|最近|近期|今天|今日|现在|目前|实时|刚刚|刚才|本周|上周|本月|今年|去年|"
    r"新闻|热搜|头条|发布会|上映|开售|股价|汇率|油价|金价|天气|气温|台风|比分|赛程|"
    r"政策|新规|价格|多少钱|报价|版本更新|更新了什么|"
    r"搜一下|搜搜|搜下|查一下|查查|百度一下|上网查|联网查|google|bing|latest|news|today|tonight|weather|release|roadmap)"
)


def needs_web(text: str) -> bool:
    """这句话值得先搜一下吗？代码块、超长文、技能前缀直接放过。"""
    t = (text or "").strip()
    if not t or len(t) > 500 or "```" in t:
        return False
    if re.search(r"(不要联网|别联网|不用搜|别搜|不要搜)", t):
        return False
    head = t[:60]
    if head.startswith("技能 ") or "[文件]" in head:
        return False
    return bool(TRIGGERS.search(t))


_FILLER = re.compile(
    r"(请问|帮我|帮忙|给我|我想|想知道|想了解|了解一下|查一下|搜一下|查查|搜搜|看看|"
    r"有什么|有哪些|是什么|怎么样|怎么办|怎么|如何|为什么|是否|可以|能不能|"
    r"今天|今日|现在|目前|最近|近期|最新|今年|本周|上周|本月|刚刚|刚才|"
    r"一下|一些|吗|呢|吧|啊|呀|的|了|？|\?|。|，|,|、|！|!)"
)


def build_query(text: str) -> str:
    """把口语问题压成搜索词，例如“今天AI圈有什么新闻” → “AI圈 新闻 最新 2026年12月”。"""
    q = _FILLER.sub(" ", text or "")
    q = re.sub(r"\s+", " ", q).strip()
    if len(q) > 60:
        q = q[:60]
    fresh = bool(re.search(r"(今天|今日|现在|目前|最近|最新|本周|刚刚|新闻|价格|股价|汇率)", text or ""))
    if fresh:
        now = time.localtime()
        q = f"{q} 最新 {now.tm_year}年{now.tm_mon}月".strip()
    return q or (text or "").strip()[:60]


def _get(url: str, ua: str, timeout: float) -> str:
    req = urllib.request.Request(url, headers={
        "User-Agent": ua,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9",
    })
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read(3_000_000)
    return raw.decode("utf-8", "replace")


def _text(fragment: str) -> str:
    fragment = re.sub(r"<script.*?</script>", " ", fragment, flags=re.S)
    fragment = re.sub(r"<style.*?</style>", " ", fragment, flags=re.S)
    fragment = re.sub(r"<[^>]+>", " ", fragment)
    return re.sub(r"\s+", " ", html.unescape(fragment)).strip()


def parse_bing(page: str) -> list[dict]:
    out = []
    for block in re.split(r'<li class="b_algo"', page)[1:]:
        block = block.split("</li>", 1)[0]
        m = re.search(r'<h2[^>]*>\s*<a[^>]*href="([^"]+)"[^>]*>(.*?)</a>', block, re.S)
        if not m:
            continue
        url = html.unescape(m.group(1))
        if not url.startswith("http"):
            continue
        p = re.search(r"<p[^>]*>(.*?)</p>", block, re.S)
        out.append({
            "title": _text(m.group(2)) or url,
            "url": url,
            "snippet": _text(p.group(1)) if p else "",
        })
    return out[:8]


def parse_baidu(page: str) -> list[dict]:
    out = []
    starts = [m.start() for m in re.finditer(r'<div[^>]*class="c-result result"', page)]
    for i, start in enumerate(starts):
        end = starts[i + 1] if i + 1 < len(starts) else start + 30000
        block = page[start:end].split("</article>", 1)[0]
        mu = re.search(r'"mu":"(https?://[^"]+)"', block)
        if not mu:
            continue
        url = html.unescape(mu.group(1))
        if "recommend_list.baidu.com" in url:
            continue
        t = re.search(r"<h3[^>]*>(.*?)</h3>", block, re.S) or \
            re.search(r'class="cosc-title-slot"[^>]*>(.*?)</span>', block, re.S)
        title = _text(t.group(1)) if t else ""
        if not title:
            continue
        body = _text(re.sub(r"<h3.*?</h3>", " ", block, flags=re.S))
        if body.startswith(title):
            body = body[len(title):]
        snippet = re.split(r'["\[\]{}]', body)[0]
        out.append({
            "title": title,
            "url": url,
            "snippet": re.sub(r"\s+", " ", snippet).strip(" ,;:|·-")[:150],
        })
    return out[:8]


def _bing(query: str, timeout: float) -> list[dict]:
    page = _get("https://cn.bing.com/search?" + urllib.parse.urlencode(
        {"q": query, "setlang": "zh-CN", "form": "QBLH"}), PC_UA, timeout)
    return parse_bing(page)


def _baidu(query: str, timeout: float) -> list[dict]:
    page = _get("https://m.baidu.com/from=0a/s?" + urllib.parse.urlencode(
        {"word": query, "sa": "tb"}), MOBILE_UA, timeout)
    if any(k in page for k in BAIDU_VERIFY) and "c-result result" not in page:
        return []
    return parse_baidu(page)


def _deepseek(query: str, key: str, timeout: float, count: int = 8) -> list[dict]:
    """DeepSeek 官方 Search API（自有搜索引擎，按次计费，需要 API key）。"""
    body = json.dumps({"query": query[:128], "count": count, "need_content": False}).encode()
    req = urllib.request.Request(
        "https://api.deepseek.com/v1/tools/search",
        data=body,
        headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read(2_000_000).decode("utf-8", "replace"))
    hits = []
    for r in data.get("results") or []:
        hits.append({
            "title": (r.get("title") or r.get("url") or "").strip(),
            "url": r.get("url") or "",
            "snippet": re.sub(r"\s+", " ", (r.get("summary") or r.get("snippet") or ""))[:200],
        })
    return [h for h in hits if h["url"]]


def search(query: str, limit: int = 5, timeout: float = 8.0, key: str = "") -> tuple[str, list[dict]]:
    """配了 DeepSeek key 就先走官方 Search API；否则中文先百度、英文先 Bing，另一家兜底。"""
    deadline = time.monotonic() + timeout
    if key:
        left = deadline - time.monotonic()
        try:
            hits = _deepseek(query, key, max(2.0, min(left, 10)), count=max(limit, 5))
            if hits:
                return "DeepSeek", hits[:limit]
        except Exception:
            pass

    order = ("百度", "Bing") if re.search(r"[\u4e00-\u9fff]", query) else ("Bing", "百度")
    hits: list[dict] = []
    used: list[str] = []
    seen: set[str] = set()
    for name in order:
        left = deadline - time.monotonic()
        if left <= 1 or len(hits) >= limit:
            break
        try:
            got = _baidu(query, left) if name == "百度" else _bing(query, min(left, 6))
        except Exception:
            continue
        fresh = [h for h in got if h["url"] not in seen]
        if fresh:
            used.append(name)
            for h in fresh:
                if len(hits) < limit:
                    seen.add(h["url"])
                    hits.append(h)
    return "+".join(used), hits


def format_block(source: str, hits: list[dict]) -> str:
    lines = ["【自动联网检索结果（%s，抓取可能不完整）】" % source]
    for i, h in enumerate(hits, 1):
        lines.append("%d. %s\n   %s" % (i, h["title"], h["url"]))
        if h.get("snippet"):
            lines.append("   " + h["snippet"])
    lines.append("回答时优先使用以上材料并注明来源链接；材料不足再调用 web_search 补充，不要编造。")
    return "\n".join(lines)