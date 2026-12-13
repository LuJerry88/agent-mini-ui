"""把「Bing 中国站 + 百度移动版」搜索源补丁打进已安装的 agent_mini/web.py。

agent-mini 自带的 web_search 只连 DuckDuckGo，国内基本必失败。
补丁只加函数、在 web_search 里多试两家，不改原有逻辑；重装 agent-mini 后
server.py 启动时会再补一次。

用法：
    python webpatch.py            # 自动找 agent_mini/web.py 并打补丁
    python webpatch.py --check    # 只看状态，不写文件
"""

from __future__ import annotations

import glob
import os
import sys

MARK = "def _search_baidu("

CANDIDATES = (
    os.path.expandvars(r"%LOCALAPPDATA%\Packages\PythonSoftwareFoundation.Python.3.13_*\LocalCache\local-packages\Python313\site-packages\agent_mini\web.py"),
    os.path.expandvars(r"%LOCALAPPDATA%\Packages\PythonSoftwareFoundation.Python.3.1*\LocalCache\local-packages\Python3*\site-packages\agent_mini\web.py"),
    os.path.expandvars(r"%APPDATA%\Python\Python3*\site-packages\agent_mini\web.py"),
    r"C:\Py310\Lib\site-packages\agent_mini\web.py",
)

FUNCS = '''
_MOBILE_UA = (
    "Mozilla/5.0 (Linux; Android 13; Pixel 7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/122.0.0.0 Mobile Safari/537.36"
)

# Baidu 电脑版直接返回“安全验证码”，移动版 from=0a 的入口还能出结果。
_BAIDU_VERIFY = ("安全验证", "验证码", "wappass", "百度安全验证")


def parse_bing(page: str) -> list[dict[str, str]]:
    """Results from cn.bing.com (li.b_algo blocks, real URLs)."""
    out = []
    for block in re.split(r'<li class="b_algo"', page)[1:]:
        block = block.split("</li>", 1)[0]
        m = re.search(r'<h2[^>]*>\\s*<a[^>]*href="([^"]+)"[^>]*>(.*?)</a>', block, re.DOTALL)
        if not m:
            continue
        url = unescape(m.group(1))
        if not url.startswith("http"):
            continue
        sm = re.search(r"<p[^>]*>(.*?)</p>", block, re.DOTALL)
        out.append({
            "title": _strip_tags(m.group(2)) or url,
            "url": url,
            "snippet": _strip_tags(sm.group(1)) if sm else "",
        })
    return out[:8]


async def _search_deepseek(client, query: str):
    """DeepSeek 官方 Search API（需要环境变量 DEEPSEEK_API_KEY）。"""
    import os

    key = (os.environ.get("DEEPSEEK_API_KEY") or "").strip()
    if not key:
        return "no key", []
    resp = await client.post(
        "https://api.deepseek.com/v1/tools/search",
        json={"query": query[:128], "count": 8, "need_content": False},
        headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"},
        timeout=20,
    )
    if resp.status_code >= 400:
        return "HTTP %d" % resp.status_code, []
    out = []
    for r in (resp.json().get("results") or []):
        url = r.get("url") or ""
        if not url:
            continue
        out.append({
            "title": (r.get("title") or url).strip(),
            "url": url,
            "snippet": re.sub(r"\\s+", " ", r.get("summary") or r.get("snippet") or "")[:200],
        })
    return "", out[:8]


async def _search_bing(client, query: str):
    """Bing 中国站，国内可直连。"""
    resp = await client.get(
        "https://cn.bing.com/search",
        params={"q": query, "setlang": "zh-CN", "ensearch": "0", "form": "QBLH"},
        headers={"User-Agent": _BROWSER_UA, "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8"},
        follow_redirects=True,
        timeout=15,
    )
    if resp.status_code >= 400:
        return "HTTP %d" % resp.status_code, []
    return "", parse_bing(resp.text)


def parse_baidu(page: str) -> list[dict[str, str]]:
    """Results from m.baidu.com (div.c-result blocks, real URL in data-log)."""
    out = []
    starts = [m.start() for m in re.finditer(r'<div[^>]*class="c-result result"', page)]
    for i, start in enumerate(starts):
        end = starts[i + 1] if i + 1 < len(starts) else start + 30000
        block = page[start:end].split("</article>", 1)[0]
        mu = re.search(r'"mu":"(https?://[^"]+)"', block)
        if not mu:
            continue
        url = unescape(mu.group(1))
        if "recommend_list.baidu.com" in url:
            continue
        t = re.search(r"<h3[^>]*>(.*?)</h3>", block, re.DOTALL) or \\
            re.search(r'class="cosc-title-slot"[^>]*>(.*?)</span>', block, re.DOTALL)
        title = _strip_tags(t.group(1)) if t else ""
        if not title:
            continue
        body = _strip_tags(re.sub(r"<h3.*?</h3>", " ", block, flags=re.DOTALL))
        if body.startswith(title):
            body = body[len(title):]
        snippet = re.split(r'["\\[\\]{}]', body)[0]
        out.append({
            "title": title,
            "url": url,
            "snippet": re.sub(r"\\s+", " ", snippet).strip(" ,;:|·-")[:150],
        })
    return out[:8]


async def _search_baidu(client, query: str):
    resp = await client.get(
        "https://m.baidu.com/from=0a/s",
        params={"word": query, "sa": "tb"},
        headers={"User-Agent": _MOBILE_UA, "Accept-Language": "zh-CN,zh;q=0.9"},
        follow_redirects=True,
        timeout=15,
    )
    if resp.status_code >= 400:
        return "HTTP %d" % resp.status_code, []
    page = resp.text
    if any(marker in page for marker in _BAIDU_VERIFY) and "c-result result" not in page:
        return "blocked by Baidu captcha", []
    return "", parse_baidu(page)


'''

CALLS = '''    # === agentmini-ui patch: 国内可用的搜索源（DeepSeek / Bing 中国站 / 百度） ===
    try:
        why, results = await _search_deepseek(client, query)
        if results:
            return untrusted("web_search", "\\n\\n".join(
                f"{r['title']}\\n{r['url']}" + (f"\\n{r['snippet']}" if r["snippet"] else "")
                for r in results
            ))
        if why and why != "no key":
            failures.append("api.deepseek.com: " + why)
    except httpx.HTTPError as e:
        failures.append("api.deepseek.com: %s" % type(e).__name__)

    try:
        why, results = await _search_bing(client, query)
        if results:
            return untrusted("web_search", "\\n\\n".join(
                f"{r['title']}\\n{r['url']}" + (f"\\n{r['snippet']}" if r["snippet"] else "")
                for r in results
            ))
        failures.append("cn.bing.com: " + (why or "no parsable results"))
    except httpx.HTTPError as e:
        failures.append("cn.bing.com: %s" % type(e).__name__)

    try:
        why, results = await _search_baidu(client, query)
        if results:
            return untrusted("web_search", "\\n\\n".join(
                f"{r['title']}\\n{r['url']}" + (f"\\n{r['snippet']}" if r["snippet"] else "")
                for r in results
            ))
        failures.append("m.baidu.com: " + (why or "no parsable results"))
    except httpx.HTTPError as e:
        failures.append("m.baidu.com: %s" % type(e).__name__)

'''

ANCHOR_FUNCS = "async def web_search(client: httpx.AsyncClient, query: str) -> str:"
ANCHOR_CALLS = "    failures = []\n    for url, parse in _ENDPOINTS:"


def find_target() -> str | None:
    for pattern in CANDIDATES:
        for path in glob.glob(pattern):
            if os.path.isfile(path):
                return path
    return None


def status(path: str) -> str:
    try:
        with open(path, encoding="utf-8") as f:
            src = f.read()
    except OSError as e:
        return "读不了：%s" % e
    if MARK in src:
        return "已打补丁"
    if ANCHOR_FUNCS in src and ANCHOR_CALLS in src:
        return "未打补丁"
    return "版本不匹配，跳过"


def apply(path: str) -> str:
    with open(path, encoding="utf-8") as f:
        src = f.read()
    if MARK in src:
        return "已打补丁"
    if ANCHOR_FUNCS not in src or ANCHOR_CALLS not in src:
        return "版本不匹配，跳过"
    backup = path + ".orig"
    if not os.path.exists(backup):
        with open(backup, "w", encoding="utf-8") as f:
            f.write(src)

    src = src.replace(ANCHOR_FUNCS, FUNCS.lstrip("\n") + ANCHOR_FUNCS, 1)
    src = src.replace(ANCHOR_CALLS, "    failures = []\n" + CALLS + "    for url, parse in _ENDPOINTS:", 1)

    if MARK not in src:
        return "打补丁失败"
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(src)
    try:
        import py_compile
        py_compile.compile(tmp, doraise=True)
    except Exception as e:            # noqa: BLE001
        os.remove(tmp)
        return "补丁语法有误，已放弃：%s" % e
    os.replace(tmp, path)
    return "已打补丁"


def ensure() -> tuple[str | None, str]:
    path = find_target()
    if not path:
        return None, "没找到 agent_mini/web.py"
    return path, apply(path)


if __name__ == "__main__":
    target = find_target()
    if not target:
        print("没找到 agent_mini/web.py")
        raise SystemExit(1)
    print(target, "→", status(target) if "--check" in sys.argv else apply(target))