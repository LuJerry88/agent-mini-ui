"""DeepSeek 网页版搜索（用自己登录的账号）

思路来自 GitHub 上几个把 chat.deepseek.com 包装成 API 的项目：
  - LLM-Red-Team/deepseek-free-api
  - cmpdchtr/opendeep
  - 1490844766/deepseek-web-api-proxy
流程：userToken -> 建会话 -> 领 PoW 挑战 -> 用 wasm 解 -> 带 x-ds-pow-response 调
/api/v0/chat/completion 并打开 search_enabled，从流里取 search_results。
"""

import base64
import json
import mimetypes
import os
import struct
import time
import urllib.parse
import urllib.request
import urllib.error
import uuid

BASE = "https://chat.deepseek.com"
HERE = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(HERE, "data")
TOKEN_FILE = os.path.join(DATA_DIR, "deepseek.json")
WASM_FILE = os.path.join(HERE, "dsweb.wasm")

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")


class DsError(Exception):
    pass


# ---------- token 存取 ----------

def clean_token(text):
    """容忍几种粘贴形态：纯 JWT、带引号、以及 DevTools 里整行 {"value":"..."}"""
    t = (text or "").strip()
    if not t:
        return ""
    if t[0] in "{[":
        try:
            obj = json.loads(t)
            if isinstance(obj, dict):
                t = str(obj.get("value") or obj.get("token") or "")
        except Exception:
            pass
    t = t.strip().strip('"').strip("'").strip()
    if t.startswith("Bearer "):
        t = t[7:].strip()
    return t


def load_token():
    try:
        with open(TOKEN_FILE, "r", encoding="utf-8") as f:
            return (json.load(f) or {}).get("userToken") or ""
    except Exception:
        return ""


def save_token(token):
    os.makedirs(DATA_DIR, exist_ok=True)
    tmp = TOKEN_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"userToken": token or ""}, f, ensure_ascii=False)
    os.replace(tmp, TOKEN_FILE)
    return token or ""


def mask_token(token):
    if not token:
        return ""
    if len(token) <= 12:
        return token[:2] + "…" + token[-2:]
    return token[:6] + "…" + token[-6:]


# ---------- HTTP ----------

def _headers(token, extra=None):
    h = {
        "Authorization": "Bearer " + token,
        "Content-Type": "application/json",
        "Accept": "*/*",
        "Referer": "https://chat.deepseek.com/",
        "Origin": "https://chat.deepseek.com",
        "User-Agent": UA,
        "x-client-locale": "zh_CN",
        "x-client-platform": "web",
        "x-client-version": "1.0.0",
        "x-app-version": "20241129.1",
    }
    if extra:
        h.update(extra)
    return h


def _post(path, payload, token, extra=None, timeout=30):
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(BASE + path, data=body,
                                 headers=_headers(token, extra), method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def _get(path, token, timeout=30):
    req = urllib.request.Request(BASE + path, headers=_headers(token), method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def _json_or_raise(status, raw, what):
    text = raw.decode("utf-8", "ignore")
    if status == 429:
        raise DsError("DeepSeek 限流（429），等一会儿再试")
    if status == 401 or status == 403:
        raise DsError("userToken 无效或过期（%s），重新从浏览器复制一次" % status)
    try:
        data = json.loads(text)
    except Exception:
        raise DsError("%s 返回非 JSON（%s）：%s" % (what, status, text[:200]))
    code = data.get("code")
    if code not in (0, None):
        raise DsError("%s 失败：%s" % (what, data.get("msg") or code))
    return data


# ---------- PoW ----------

_challenge_cache = {}


def _solve_pow(challenge):
    """challenge: dict(algorithm, challenge, salt, difficulty, expire_at, signature, target_path)"""
    import wasmtime

    if not os.path.exists(WASM_FILE):
        raise DsError("缺少 dsweb.wasm，PoW 无法求解")

    engine = wasmtime.Engine()
    module = wasmtime.Module(engine, open(WASM_FILE, "rb").read())
    store = wasmtime.Store(engine)
    linker = wasmtime.Linker(engine)
    try:
        linker.define_wasi()
    except Exception:
        pass
    inst = linker.instantiate(store, module)
    ex = inst.exports(store)
    memory = ex["memory"]
    alloc = ex["__wbindgen_export_0"]
    stack_ptr = ex["__wbindgen_add_to_stack_pointer"]
    solve = ex["wasm_solve"]

    def write_str(text):
        b = text.encode("utf-8")
        ptr = alloc(store, len(b), 1)
        memory.write(store, b, ptr)
        return ptr, len(b)

    prefix = "%s_%s_" % (challenge.get("salt", ""), challenge.get("expire_at", 0))
    retptr = stack_ptr(store, -16)
    try:
        c_ptr, c_len = write_str(challenge.get("challenge", ""))
        p_ptr, p_len = write_str(prefix)
        solve(store, retptr, c_ptr, c_len, p_ptr, p_len,
              float(challenge.get("difficulty", 0)))
        buf = memory.read(store, retptr, retptr + 16)
        status = struct.unpack("<i", buf[0:4])[0]
        value = struct.unpack("<d", buf[8:16])[0]
    finally:
        stack_ptr(store, 16)

    answer = None if status == 0 else int(value)
    payload = {
        "algorithm": challenge.get("algorithm"),
        "challenge": challenge.get("challenge"),
        "salt": challenge.get("salt"),
        "answer": answer,
        "signature": challenge.get("signature"),
        "target_path": challenge.get("target_path"),
    }
    return base64.b64encode(json.dumps(payload).encode("utf-8")).decode("ascii")


def _pow_header(token, timeout=30):
    status, raw = _post("/api/v0/chat/create_pow_challenge",
                        {"target_path": "/api/v0/chat/completion"}, token, timeout=timeout)
    data = _json_or_raise(status, raw, "领取 PoW 挑战")
    ch = ((data.get("data") or {}).get("biz_data") or {}).get("challenge")
    if not ch:
        raise DsError("PoW 挑战为空")
    return _solve_pow(ch)


# ---------- 文件 / 图片上传 ----------

def _wait_file(token, fid, timeout=120, interval=0.8):
    """等网页端把文件解析完（图片会判成 VISION，解析 2~5 秒）。"""
    deadline = time.time() + timeout
    last = ""
    while time.time() < deadline:
        status, raw = _get("/api/v0/file/fetch_files?file_ids=" +
                           urllib.parse.quote(fid), token)
        try:
            data = json.loads(raw.decode("utf-8", "ignore"))
        except Exception:
            data = {}
        biz = (data.get("data") or {}).get("biz_data") or {}
        files = biz.get("files") if isinstance(biz, dict) else None
        if files:
            st = (files[0] or {}).get("status") or ""
            last = st
            if st == "SUCCESS":
                return files[0]
            if st in ("FAILED", "ERROR"):
                raise DsError("DeepSeek 解析文件失败（%s）" % st)
        time.sleep(interval)
    raise DsError("DeepSeek 解析文件超时（最后状态 %s）" % (last or "未知"))


def upload_file(path, token=None, timeout=120, wait=True):
    """把本地图片/文件传到自己账号的 DeepSeek 网页端，返回 file_id。

    之后在 chat/completion 里用 ref_file_ids=[file_id] 引用；图片会被标成
    model_kind=VISION，DeepSeek 会真的去看图（不是 OCR 转文字）。
    """
    token = clean_token(token or load_token())
    if not token:
        raise DsError("还没填 DeepSeek 网页账号的 userToken")
    path = os.path.abspath(path)
    if not os.path.exists(path):
        raise DsError("文件不存在：%s" % path)

    target = "/api/v0/file/upload_file"
    status, raw = _post("/api/v0/chat/create_pow_challenge",
                        {"target_path": target}, token)
    data = _json_or_raise(status, raw, "领取上传 PoW 挑战")
    ch = ((data.get("data") or {}).get("biz_data") or {}).get("challenge")
    if not ch:
        raise DsError("上传 PoW 挑战为空")
    pow_hdr = _solve_pow(ch)

    name = os.path.basename(path)
    ctype = mimetypes.guess_type(name)[0] or "application/octet-stream"
    with open(path, "rb") as f:
        blob = f.read()
    bd = "----dswebform" + uuid.uuid4().hex
    body = bytearray()
    body += ("--%s\r\n" % bd).encode()
    body += ('Content-Disposition: form-data; name="file"; filename="%s"\r\n'
             % name).encode("utf-8")
    body += ("Content-Type: %s\r\n\r\n" % ctype).encode()
    body += blob
    body += ("\r\n--%s--\r\n" % bd).encode()

    h = _headers(token, {"Content-Type": "multipart/form-data; boundary=%s" % bd,
                         "x-ds-pow-response": pow_hdr})
    req = urllib.request.Request(BASE + target, data=bytes(body),
                                 headers=h, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            info = json.loads(r.read().decode("utf-8", "ignore"))
    except urllib.error.HTTPError as e:
        raise DsError("上传文件失败 %s：%s"
                      % (e.code, e.read().decode("utf-8", "ignore")[:200]))
    biz = (info.get("data") or {}).get("biz_data") or {}
    fid = biz.get("id")
    if not fid:
        raise DsError("上传文件没拿到 id：%s"
                      % json.dumps(info, ensure_ascii=False)[:200])
    if wait:
        _wait_file(token, fid, timeout=timeout)
    return fid


# ---------- 搜索 ----------

def _create_session(token, timeout=30):
    status, raw = _post("/api/v0/chat_session/create", {"character_id": None},
                        token, timeout=timeout)
    data = _json_or_raise(status, raw, "创建会话")
    biz = (data.get("data") or {}).get("biz_data") or {}
    sid = (biz.get("chat_session") or {}).get("id") or biz.get("id")
    if not sid:
        raise DsError("创建会话没拿到 id：%s" % json.dumps(biz, ensure_ascii=False)[:160])
    return sid


def _delete_session(token, sid):
    try:
        _post("/api/v0/chat_session/delete", {"chat_session_id": sid}, token, timeout=10)
    except Exception:
        pass


def _iter_sse(resp):
    buf = b""
    while True:
        chunk = resp.read(1)
        if not chunk:
            break
        buf += chunk
        if buf.endswith(b"\n"):
            line = buf.strip()
            buf = b""
            if line.startswith(b"data:"):
                yield line[5:].strip()


def _norm_results(items):
    out = []
    for it in items or []:
        if not isinstance(it, dict):
            continue
        url = it.get("url") or it.get("link") or ""
        title = it.get("title") or it.get("name") or url
        if not url:
            continue
        date = it.get("date") or it.get("published_at") or ""
        if isinstance(date, (int, float)) and date > 0:
            date = time.strftime("%Y-%m-%d", time.localtime(date))
        out.append({
            "title": title,
            "url": url,
            "snippet": (it.get("snippet") or it.get("summary") or it.get("content") or "")[:300],
            "site": it.get("site_name") or it.get("site") or "",
            "date": date,
        })
    return out


def _complete(prompt, token=None, search_enabled=True, timeout=45, limit=8,
              file_ids=None):
    """跑一次网页会话，返回 (结果列表, 回答文本)。file_ids 里的文件/图片会一起发过去。"""
    token = token or load_token()
    token = clean_token(token)
    if not token:
        raise DsError("还没填 DeepSeek 网页账号的 userToken")

    sid = _create_session(token)
    try:
        pow_hdr = _pow_header(token)
        payload = {
            "chat_session_id": sid,
            "parent_message_id": None,
            "prompt": prompt,
            "ref_file_ids": list(file_ids or []),
            "thinking_enabled": False,
            "search_enabled": bool(search_enabled),
            "action": None,
            "preempt": False,
            "model_type": "default",
        }
        body = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            BASE + "/api/v0/chat/completion", data=body,
            headers=_headers(token, {"x-ds-pow-response": pow_hdr}), method="POST")

        results, text = [], ""
        cur_type = "RESPONSE"
        try:
            resp = urllib.request.urlopen(req, timeout=timeout)
        except urllib.error.HTTPError as e:
            raw = e.read().decode("utf-8", "ignore")
            if e.code in (401, 403):
                raise DsError("userToken 无效或过期，重新复制一次")
            if e.code == 429:
                raise DsError("DeepSeek 限流（429），等一会儿再试")
            raise DsError("搜索请求失败 %s：%s" % (e.code, raw[:200]))

        with resp:
            ctype = resp.headers.get("Content-Type", "")
            if "text/event-stream" not in ctype:
                raw = resp.read().decode("utf-8", "ignore")
                raise DsError("返回的不是流（%s）：%s" % (ctype, raw[:200]))
            for line in _iter_sse(resp):
                if not line or line == b"[DONE]":
                    continue
                try:
                    d = json.loads(line.decode("utf-8", "ignore"))
                except Exception:
                    continue
                p = d.get("p")
                v = d.get("v")
                # 首次快照：{"response": {..., "fragments":[{type:SEARCH, results:[...]}]}}
                if isinstance(v, dict) and isinstance(v.get("response"), dict):
                    rr = v["response"]
                    for frag in (rr.get("fragments") or []):
                        if isinstance(frag, dict):
                            if frag.get("type") == "SEARCH" and frag.get("results"):
                                results = _norm_results(frag["results"]) or results
                            elif frag.get("type") != "THINK" and frag.get("content"):
                                text += frag["content"]
                    continue
                # 补丁：response/fragments/-1 -> [{"p":"results","v":[...]}, ...]
                if p == "response/fragments/-1" and isinstance(v, list):
                    for it in v:
                        if isinstance(it, dict) and it.get("p") == "results":
                            results = _norm_results(it.get("v")) or results
                    continue
                # 终态：response -> [{"p":"fragments","v":[...]}]
                if p == "response" and isinstance(v, list):
                    for it in v:
                        if not isinstance(it, dict) or it.get("p") != "fragments":
                            continue
                        for frag in (it.get("v") or []):
                            if not isinstance(frag, dict):
                                continue
                            if frag.get("type") == "SEARCH" and frag.get("results"):
                                results = _norm_results(frag["results"]) or results
                            elif frag.get("type") == "RESPONSE" and frag.get("content"):
                                text = frag["content"]
                    continue
                # 正文增量：p 为空、v 是字符串
                if isinstance(v, str):
                    if p in (None, "response/content"):
                        text += v
        return results[:limit], text.strip()
    finally:
        _delete_session(token, sid)


def search(query, token=None, timeout=45, limit=8):
    """联网搜：返回 (结果列表, 附带的回答文本)。"""
    return _complete(query, token=token, search_enabled=True,
                     timeout=timeout, limit=limit)


def ask(prompt, token=None, timeout=90, images=None):
    """纯问答：不联网，直接用网页模型回答，返回文本。images=本地图片路径列表。"""
    ids = []
    for p in (images or []):
        ids.append(upload_file(p, token=token, timeout=timeout))
    _res, text = _complete(prompt, token=token, search_enabled=False,
                           timeout=timeout, limit=0, file_ids=ids)
    if not text:
        raise DsError("DeepSeek 没返回内容")
    return text


if __name__ == "__main__":
    import sys
    args = [a for a in sys.argv[1:]]
    tok = None
    imgs = []
    while "--image" in args:
        i = args.index("--image")
        imgs.append(args[i + 1])
        del args[i:i + 2]
    if "--token" in args:
        i = args.index("--token")
        tok = args[i + 1]
        del args[i:i + 2]
    q = " ".join(args) or "今天有什么新闻"
    t0 = time.time()
    if imgs:
        try:
            ans = ask(q, token=tok, images=imgs)
            print("耗时 %.1fs（含上传 %d 张图）" % (time.time() - t0, len(imgs)))
            print(ans)
        except DsError as e:
            print("失败：", e)
        sys.exit(0)
    try:
        res, ans = search(q, token=tok)
        print("耗时 %.1fs，结果 %d 条" % (time.time() - t0, len(res)))
        for r in res:
            print("-", r["title"], r["url"])
        if ans:
            print("\n回答片段：", ans[:200])
    except DsError as e:
        print("失败：", e)