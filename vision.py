"""图片识图：让纯文本模型也能「看」到图。

agent-mini 只发纯文本，本地 9b 模型看不到图片。这里在把消息交给模型之前，
先用本机 Ollama 上的视觉模型（默认 minicpm-v）把图片转成一段文字描述，
再拼到提示词前面；模型读的是这段文字，等于「看过」了。

- 只依赖标准库；装了 Pillow 会先把长边缩到 1024，识图速度快很多。
- 识别结果按「文件内容哈希 + 模型」缓存在 data/vision_cache.json，
  同一张图再问一次是秒回。
- 失败不报错，返回空串，对话照常进行。

用法：
    python vision.py 图片路径 [更多图片...]     # 命令行直接看效果
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import re
import time
import urllib.request

APP_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(APP_DIR, "data")
CACHE_FILE = os.path.join(DATA_DIR, "vision_cache.json")

OLLAMA = os.environ.get("AGENTMINI_OLLAMA", "http://127.0.0.1:11435").rstrip("/")
MODEL = os.environ.get("AGENTMINI_VISION_MODEL", "minicpm-v:latest")
MAX_SIDE = int(os.environ.get("AGENTMINI_VISION_SIDE", "1024"))
TIMEOUT = float(os.environ.get("AGENTMINI_VISION_TIMEOUT", "180"))
MAX_IMAGES = 3

IMAGE_EXT = (".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif")

PROMPT = (
    "请用中文客观描述这张图片：画面主体、界面/物体布局，然后逐字转写图中所有可见文字"
    "（按钮、菜单、标题、报错信息都要）。不要寒暄，不要评价，直接给内容，控制在 350 字以内。"
)

# 消息里出现的图片路径：uploads/xxx.png、C:\...\a.jpg 等
_PATH_RE = re.compile(
    r"((?:[A-Za-z]:[\\/][^\s，。（）()\"'<>|]+?)|(?:[\w.\-]+[\\/][^\s，。（）()\"'<>|]*?))"
    r"(\.png|\.jpg|\.jpeg|\.webp|\.bmp|\.gif)",
    re.IGNORECASE,
)


def is_image(path: str) -> bool:
    return str(path).lower().endswith(IMAGE_EXT)


def _load_cache() -> dict:
    try:
        with open(CACHE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _save_cache(cache: dict) -> None:
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        if len(cache) > 120:                      # 只留最近的，别无限长
            for k in list(cache)[:len(cache) - 120]:
                cache.pop(k, None)
        with open(CACHE_FILE, "w", encoding="utf-8") as f:
            json.dump(cache, f, ensure_ascii=False)
    except Exception:
        pass


def _prepare(path: str) -> tuple[bytes, str]:
    """读图并缩到长边 MAX_SIDE，返回 (jpeg字节, 内容哈希)。"""
    with open(path, "rb") as f:
        raw = f.read()
    digest = hashlib.sha1(raw).hexdigest()[:16]
    try:
        from PIL import Image
        im = Image.open(io.BytesIO(raw)).convert("RGB")
        w, h = im.size
        if max(w, h) > MAX_SIDE:
            s = MAX_SIDE / max(w, h)
            im = im.resize((max(1, int(w * s)), max(1, int(h * s))), Image.LANCZOS)
        buf = io.BytesIO()
        im.save(buf, "JPEG", quality=85)
        return buf.getvalue(), digest
    except Exception:
        return raw, digest                            # 没装 Pillow 就原图直发


def describe(path: str, model: str = MODEL, timeout: float = TIMEOUT) -> str:
    """一张图 → 一段文字；失败返回 ''。"""
    if not os.path.isfile(path):
        return ""
    data, digest = _prepare(path)
    key = digest + ":" + model
    cache = _load_cache()
    if cache.get(key):
        return cache[key]
    body = json.dumps({
        "model": model,
        "prompt": PROMPT,
        "images": [base64.b64encode(data).decode()],
        "stream": False,
        "options": {"num_predict": 480, "temperature": 0},
    }).encode("utf-8")
    req = urllib.request.Request(OLLAMA + "/api/generate", data=body,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            text = (json.loads(r.read().decode("utf-8")).get("response") or "").strip()
    except Exception:
        return ""
    if text:
        cache[key] = text
        _save_cache(cache)
    return text


def find_images(message: str, workspace: str, limit: int = MAX_IMAGES) -> list[str]:
    """从消息文本里挑出真实存在的图片路径（相对路径按工作区解析）。"""
    seen, out = set(), []
    for m in _PATH_RE.finditer(message):
        raw = (m.group(1) + m.group(2)).strip()
        if not is_image(raw):
            continue
        p = raw if os.path.isabs(raw) else os.path.join(workspace, raw.replace("/", os.sep))
        p = os.path.normpath(p)
        if p in seen or not os.path.isfile(p):
            continue
        seen.add(p)
        out.append(p)
        if len(out) >= limit:
            break
    return out


def describe_all(message: str, workspace: str, model: str = MODEL) -> tuple[str, list[str]]:
    """消息里的图片全部转成文字，返回 (拼好的提示块, 成功的图片路径)。"""
    paths = find_images(message, workspace)
    if not paths:
        return "", []
    blocks, done = [], []
    for i, p in enumerate(paths, 1):
        t0 = time.time()
        text = describe(p, model=model)
        if not text:
            continue
        done.append(p)
        blocks.append("【图 %d（%s，%.1fs）】\n%s" % (
            i, os.path.basename(p), time.time() - t0, text))
    if not blocks:
        return "", []
    note = ("【图片识别结果（%s 本地视觉模型，模型只看到了这段文字，不是原图）】\n%s"
            % (model, "\n\n".join(blocks)))
    return note, done


_CAPS: dict[str, bool] = {}

RAW_HINTS = ("看原图", "原图直", "直接看图", "发原图", "不要转述")


def supports_vision(model: str) -> bool:
    """这个模型在 Ollama 里报告了 vision 能力吗？（结果缓存）"""
    if model in _CAPS:
        return _CAPS[model]
    ok = False
    try:
        body = json.dumps({"model": model}).encode("utf-8")
        req = urllib.request.Request(OLLAMA + "/api/show", data=body,
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=5) as r:
            caps = json.loads(r.read().decode("utf-8")).get("capabilities") or []
        ok = "vision" in caps
    except Exception:
        ok = False
    _CAPS[model] = ok
    return ok


def wants_raw(message: str) -> bool:
    """用户话里有没有「看原图」这类要求。"""
    return any(h in (message or "") for h in RAW_HINTS)


if __name__ == "__main__":
    import sys
    for arg in sys.argv[1:]:
        print("=" * 40, os.path.basename(arg))
        t = time.time()
        print(describe(arg) or "(识别失败)")
        print("耗时 %.1fs" % (time.time() - t))
