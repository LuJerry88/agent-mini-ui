# -*- coding: utf-8 -*-
"""
Agent Mini Web UI —— 给本地命令行 agent-mini 套一层图形外壳。

功能：
  · 左侧会话列表（读 ~/.agent-mini/sessions 真实会话文件）
  · 多对话切换 / 新建 / 重命名 / 删除
  · 模型选择（实时拉取本地 Ollama 的模型列表）
  · 对话内容持久化（复用 agent-mini 自己的会话文件，CLI 与界面互通）
  · 流式执行日志 + 工具调用卡片 + 本次运行统计
  · 账号注册 / 登录，每个账号只看得到自己的对话与上传文件

只依赖 Python 标准库，直接 `python server.py` 即可。
"""
import hashlib
import hmac
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import threading
import time
import uuid
import webbrowser
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import URLError
from urllib.parse import unquote
from urllib.request import urlopen

APP_DIR = Path(__file__).resolve().parent
DATA_DIR = APP_DIR / "data"
REPORT_DIR = DATA_DIR / "reports"
META_FILE = DATA_DIR / "meta.json"
USERS_FILE = DATA_DIR / "users.json"
OWNERS_FILE = DATA_DIR / "owners.json"
FOLDERS_FILE = DATA_DIR / "folders.json"
SECRET_FILE = DATA_DIR / "secret.key"

TOKEN_TTL = 30 * 24 * 3600          # 登录有效期 30 天
PBKDF2_ROUNDS = 200_000
USER_NAME_RE = re.compile(r"^[A-Za-z0-9_\-\u4e00-\u9fa5]{2,20}$")

HOME = Path.home()
AM_HOME = HOME / ".agent-mini"
SESS_DIR = AM_HOME / "sessions"
CONFIG_FILE = AM_HOME / "config.json"

def _store_python_exe():
    """Store 版 Python 装的 agent-mini 不在 PATH 上，按包目录扫一遍。"""
    base = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
    patterns = [
        "Packages/PythonSoftwareFoundation.Python.3.*/LocalCache/local-packages/Python3*/Scripts/agent-mini.exe",
        "Packages/PythonSoftwareFoundation.Python.3.*/LocalCache/local-packages/Python3*/Scripts/agent-mini",
    ]
    for pat in patterns:
        for p in sorted(base.glob(pat), reverse=True):
            return str(p)
    return None

ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
BOX_CHARS = "┌┐└┘│├┤─╭╮╰╯═║"
UPLOAD_MAX = 100 * 1024 * 1024

DATA_DIR.mkdir(parents=True, exist_ok=True)
REPORT_DIR.mkdir(parents=True, exist_ok=True)

_lock = threading.RLock()
RUNS = {}  # run_id -> (Popen, 用户名)


# --------------------------------------------------------------------------- #
# 账号 / 鉴权
# --------------------------------------------------------------------------- #
def _read_json(path, default):
    if path.exists():
        try:
            return json.loads(path.read_text("utf-8"))
        except Exception:
            return default
    return default


def _write_json(path, obj):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2), "utf-8")
    tmp.replace(path)


def load_users():
    return _read_json(USERS_FILE, {})


def save_users(users):
    with _lock:
        _write_json(USERS_FILE, users)


def load_owners():
    return _read_json(OWNERS_FILE, {})


def save_owners(owners):
    with _lock:
        _write_json(OWNERS_FILE, owners)


def owner_of(sid):
    return load_owners().get(sid)


# --------------------------------------------------------------------------- #
# 侧边栏分组（文件夹）
# --------------------------------------------------------------------------- #
def load_folders():
    d = _read_json(FOLDERS_FILE, [])
    if not isinstance(d, list):
        return []
    out = []
    for x in d:
        name = str(x or "").strip()
        if name and name not in out:
            out.append(name)
    return out


def save_folders(items):
    with _lock:
        _write_json(FOLDERS_FILE, list(items))


def folder_op(body):
    """新建 / 重命名 / 删除分组；改名和删除会同步更新会话的 folder 字段。"""
    op = (body.get("op") or "").strip()
    name = (body.get("name") or "").strip()[:40]
    items = load_folders()

    if op == "add":
        if not name:
            return {"error": "分组名不能为空"}
        if name in items:
            return {"ok": True, "folders": items}
        items.append(name)
        save_folders(items)
        return {"ok": True, "folders": items}

    if op == "rename":
        to = (body.get("to") or "").strip()[:40]
        if name not in items:
            return {"error": "分组不存在"}
        if not to:
            return {"error": "新名字不能为空"}
        if to != name and to in items:
            return {"error": "已经有同名分组"}
        items[items.index(name)] = to
        save_folders(items)
        with _lock:
            meta = load_meta()
            for item in meta.values():
                if (item or {}).get("folder") == name:
                    item["folder"] = to
            save_meta(meta)
        return {"ok": True, "folders": items}

    if op == "del":
        if name in items:
            items.remove(name)
            save_folders(items)
        with _lock:
            meta = load_meta()
            for item in meta.values():
                if (item or {}).get("folder") == name:
                    item.pop("folder", None)
            save_meta(meta)
        return {"ok": True, "folders": items}

    return {"error": "未知操作"}


def set_owner(sid, user):
    with _lock:
        owners = load_owners()
        if owners.get(sid) != user:
            owners[sid] = user
            _write_json(OWNERS_FILE, owners)


def first_user():
    """最早注册的账号。命令行/历史遗留的无主会话归它，避免升级后旧对话消失。"""
    users = load_users()
    if not users:
        return None
    return sorted(users.items(), key=lambda kv: kv[1].get("created") or 0)[0][0]


def can_see(sid, user):
    """会话可见性：有主的只给主人，无主的只给第一个账号。"""
    if not user:
        return False
    o = owner_of(sid)
    if o:
        return o == user
    return user == first_user()


def hash_pw(password, salt=None):
    salt = salt or secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"),
                             bytes.fromhex(salt), PBKDF2_ROUNDS)
    return salt, dk.hex()


def check_pw(password, rec):
    try:
        _, digest = hash_pw(password, rec.get("salt") or "")
        return hmac.compare_digest(digest, rec.get("hash") or "")
    except Exception:
        return False


def _secret():
    if SECRET_FILE.exists():
        return SECRET_FILE.read_bytes()
    s = secrets.token_bytes(32)
    SECRET_FILE.write_bytes(s)
    return s


def make_token(user):
    from urllib.parse import quote
    rec = load_users().get(user) or {}
    pwv = (rec.get("hash") or "")[:8]       # 密码指纹：改密码后旧登录态自动失效
    exp = int(time.time()) + TOKEN_TTL
    msg = f"{user}.{exp}.{pwv}".encode("utf-8")
    sig = hmac.new(_secret(), msg, hashlib.sha256).hexdigest()[:40]
    return f"{quote(user, safe='')}.{exp}.{pwv}.{sig}"


def verify_token(value):
    from urllib.parse import unquote
    try:
        raw, exp, pwv, sig = (value or "").split(".")
        user = unquote(raw)
        if int(exp) < time.time():
            return None
        rec = load_users().get(user)
        if not rec or (rec.get("hash") or "")[:8] != pwv:
            return None
        msg = f"{user}.{exp}.{pwv}".encode("utf-8")
        want = hmac.new(_secret(), msg, hashlib.sha256).hexdigest()[:40]
        if not hmac.compare_digest(sig, want):
            return None
        return user
    except Exception:
        return None


def safe_dirname(user):
    """用户名映射成目录名，去掉非法字符。"""
    return re.sub(r'[\\/:*?"<>|\s]+', "_", user).strip(" .") or "user"


# --------------------------------------------------------------------------- #
# 基础读写
# --------------------------------------------------------------------------- #
def load_meta():
    if META_FILE.exists():
        try:
            return json.loads(META_FILE.read_text("utf-8"))
        except Exception:
            return {}
    return {}


def save_meta(meta):
    tmp = META_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(meta, ensure_ascii=False, indent=2), "utf-8")
    tmp.replace(META_FILE)


def patch_meta(sid, patch):
    with _lock:
        meta = load_meta()
        item = meta.get(sid) or {}
        item.update({k: v for k, v in patch.items() if v is not None})
        meta[sid] = item
        save_meta(meta)
    return meta[sid]


def read_config():
    cfg = {}
    if CONFIG_FILE.exists():
        try:
            cfg = json.loads(CONFIG_FILE.read_text("utf-8"))
        except Exception:
            cfg = {}
    provider = cfg.get("provider") or "ollama"
    prov = (cfg.get("providers") or {}).get(provider) or {}
    return {
        "provider": provider,
        "baseUrl": prov.get("baseUrl") or "",
        "model": prov.get("model") or prov.get("defaultModel") or "",
        "workspace": cfg.get("workspace") or str(AM_HOME / "workspace"),
    }


def agent_mini_exe():
    exe = shutil.which("agent-mini")
    if exe:
        return exe
    return _store_python_exe()


def list_sessions(user):
    cfg = read_config()
    meta = load_meta()
    out = []
    if not SESS_DIR.exists():
        return out
    for p in SESS_DIR.glob("*.json"):
        try:
            d = json.loads(p.read_text("utf-8"))
        except Exception:
            continue
        sid = d.get("id") or p.stem
        if not can_see(sid, user):
            continue
        conv = d.get("conversation") or []
        title = ""
        for m in conv:
            if m.get("role") == "user" and m.get("content"):
                title = str(m["content"]).strip().replace("\n", " ")
                break
        m = meta.get(sid) or {}
        out.append({
            "id": sid,
            "title": m.get("title") or title or "新对话",
            "updated": d.get("updated") or m.get("updated") or p.stat().st_mtime,
            "count": len(conv),
            "model": m.get("model") or cfg["model"],
            "workspace": m.get("workspace") or cfg["workspace"],
            "pinned": bool(m.get("pinned")),
            "folder": m.get("folder") or "",
        })
    out.sort(key=lambda x: (str(x["updated"])), reverse=True)
    return out


def read_session(sid):
    p = SESS_DIR / f"{sid}.json"
    if not p.exists():
        return {"id": sid, "conversation": [], "missing": True}
    try:
        d = json.loads(p.read_text("utf-8"))
    except Exception as e:
        return {"id": sid, "conversation": [], "error": str(e)}
    conv = d.get("conversation") or []
    # 过滤掉内部提示词噪音，保留可展示的来回
    msgs = []
    for m in conv:
        role = m.get("role")
        if role not in ("user", "assistant"):
            continue
        c = m.get("content")
        if not isinstance(c, str):
            c = json.dumps(c, ensure_ascii=False)
        msgs.append({"role": role, "content": c})
    return {"id": sid, "updated": d.get("updated"), "messages": msgs}


def _parse_front(text):
    """拆 skill 文件头部的简易 frontmatter：---\nkey: value\n---"""
    if not text.startswith("---"):
        return {}, text
    end = text.find("\n---", 3)
    if end == -1:
        return {}, text
    block, body = text[3:end], text[end + 4:]
    d = {}
    for line in block.splitlines():
        if ":" in line:
            k, v = line.split(":", 1)
            d[k.strip().lower()] = v.strip()
    return d, body


def list_skills():
    """工作区 skills/*.md 当作技能，内容随列表一起返回（文件都不大）。

    frontmatter 支持 keywords：逗号分隔的触发词，界面据此自动命中。
    """
    ws = Path(read_config()["workspace"])
    d = ws / "skills"
    out = []
    if not d.is_dir():
        return out
    files = sorted(d.glob("*.md")) + sorted(d.glob("*/SKILL.md"))
    for p in files:
        try:
            txt = p.read_text("utf-8", errors="replace")
        except OSError:
            continue
        front, body = _parse_front(txt)
        desc = ""
        for line in body.splitlines():
            if line.strip():
                desc = line.strip().lstrip("#").strip()
                break
        raw_kw = front.get("keywords", "") or front.get("触发词", "")
        kws = [w.strip() for w in re.split(r"[,，、;；]", raw_kw) if w.strip()]
        name = front.get("name") or (p.parent.name if p.name.upper() == "SKILL.MD" else p.stem)
        if name.strip().lower() in ("skill", "readme", "index", "skills"):
            name = desc[:24].strip() or p.stem
        out.append({
            "name": name,
            "file": f"skills/{p.name}",
            "desc": desc[:90],
            "chars": len(body),
            "keywords": kws,
            "content": body.strip()[:12000],
        })
    return out


def list_models():
    cfg = read_config()
    base = (cfg["baseUrl"] or "").rstrip("/")
    if not base:
        return [], "配置文件里没有 baseUrl"
    try:
        with urlopen(base + "/api/tags", timeout=3) as r:
            data = json.loads(r.read().decode("utf-8"))
        names = [m.get("name") for m in data.get("models", []) if m.get("name")]
        names.sort()
        return names, None
    except URLError as e:
        return [], f"连不上 {base}：{e.reason}"
    except Exception as e:
        return [], str(e)


# --------------------------------------------------------------------------- #
# 子进程输出解析
# --------------------------------------------------------------------------- #
def classify(raw_line):
    """把 agent-mini 的终端输出归类：tool / toolres / text / skip"""
    s = ANSI_RE.sub("", raw_line).rstrip("\r\n")
    t = s.strip()
    if not t:
        return "skip", "", ""
    if t[0] in BOX_CHARS:
        return "skip", "", ""
    if re.match(r"^\d+\s+iterations?\b", t):
        return "skip", "", ""
    if t.startswith("Resumed session"):
        return "skip", "", ""
    if t.startswith("⚡"):
        body = t.lstrip("⚡").strip()
        name = body.split()[0] if body else "tool"
        return "tool", body[len(name):].strip(), name
    if t[0] in "✓✗⚠":
        return "toolres", t.lstrip("✓✗⚠").strip(), ""
    return "text", t, ""


# --------------------------------------------------------------------------- #
# HTTP
# --------------------------------------------------------------------------- #
class Handler(BaseHTTPRequestHandler):
    server_version = "AgentMiniUI/1.0"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        if "/api/" in (args[0] if args else ""):
            return
        sys.stderr.write("[%s] %s\n" % (time.strftime("%H:%M:%S"), fmt % args))

    # ---------- helpers ----------
    def _json(self, obj, code=200, headers=None):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (headers or []):
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _user(self):
        try:
            jar = SimpleCookie(self.headers.get("Cookie") or "")
            morsel = jar.get("am_auth")
            return verify_token(morsel.value) if morsel else None
        except Exception:
            return None

    def _need_auth(self):
        u = self._user()
        if not u:
            self._json({"error": "未登录或登录已过期", "auth": False}, 401)
        return u

    def _cookie(self, value, max_age):
        return ("Set-Cookie",
                f"am_auth={value}; Path=/; Max-Age={max_age}; HttpOnly; SameSite=Lax")

    def _body(self):
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            n = 0
        if not n:
            return {}
        try:
            return json.loads(self.rfile.read(n).decode("utf-8"))
        except Exception:
            return {}

    def _file(self, path, ctype):
        if not path.exists():
            self.send_error(404)
            return
        data = path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    # ---------- GET ----------
    def do_GET(self):
        p = self.path.split("?")[0]
        if p in ("/", "/index.html"):
            return self._file(APP_DIR / "index.html", "text/html; charset=utf-8")
        if p == "/favicon.ico":
            self.send_response(204)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if p == "/api/ping":
            return self._json({"app": "agentmini", "auth": True})
        if p == "/api/me":
            u = self._user()
            if not u:
                return self._json({"error": "未登录", "auth": False}, 401)
            return self._json({"user": u, "auth": True})
        if p == "/api/bootstrap":
            u = self._need_auth()
            if not u:
                return
            return self._bootstrap(u)
        if p.startswith("/api/session/"):
            u = self._need_auth()
            if not u:
                return
            sid = p.rsplit("/", 1)[-1]
            if not can_see(sid, u):
                return self._json({"error": "无权访问这个对话"}, 403)
            return self._json(read_session(sid))
        return self._json({"error": "not found"}, 404)

    def _bootstrap(self, user):
        cfg = read_config()
        models, err = list_models()
        sess = list_sessions(user)
        return self._json({
            "user": user,
            "config": cfg,
            "models": models,
            "modelError": err,
            "sessions": sess,
            "skills": list_skills(),
            "folders": load_folders(),
            "exe": agent_mini_exe(),
            "python": sys.version.split()[0],
        })

    # ---------- 注册 / 登录 / 登出 ----------
    def register(self, body):
        name = (body.get("user") or "").strip()
        pw = body.get("password") or ""
        if not USER_NAME_RE.match(name):
            return self._json({"error": "用户名 2-20 位，只能中英文、数字、下划线、短横线"}, 400)
        if len(pw) < 6:
            return self._json({"error": "密码至少 6 位"}, 400)
        users = load_users()
        if any(k.lower() == name.lower() for k in users):
            return self._json({"error": "用户名已存在"}, 409)
        salt, digest = hash_pw(pw)
        users[name] = {
            "salt": salt, "hash": digest,
            "created": time.time(), "id": "u_" + secrets.token_hex(4),
        }
        save_users(users)
        try:
            os.chmod(USERS_FILE, 0o600)
        except Exception:
            pass
        return self._json({"ok": True, "user": name})

    def login(self, body):
        name = (body.get("user") or "").strip()
        pw = body.get("password") or ""
        users = load_users()
        rec = users.get(name)
        if not rec:
            for k, v in users.items():
                if k.lower() == name.lower():
                    name, rec = k, v
                    break
        if not rec or not check_pw(pw, rec):
            return self._json({"error": "用户名或密码不对"}, 401)
        return self._json({"ok": True, "user": name},
                          headers=[self._cookie(make_token(name), TOKEN_TTL)])

    def logout(self):
        return self._json({"ok": True}, headers=[self._cookie("", 0)])

    def change_password(self, user, body):
        old = body.get("old") or ""
        new = body.get("new") or ""
        if len(new) < 6:
            return self._json({"error": "新密码至少 6 位"}, 400)
        users = load_users()
        rec = users.get(user)
        if not rec or not check_pw(old, rec):
            return self._json({"error": "原密码不对"}, 400)
        if check_pw(new, rec):
            return self._json({"error": "新密码不能和原密码一样"}, 400)
        salt, digest = hash_pw(new)
        rec["salt"] = salt
        rec["hash"] = digest
        rec["pwChanged"] = time.time()
        save_users(users)
        # 密码指纹变了，其它设备上的登录态失效；当前这个重新发一张新票
        return self._json({"ok": True}, headers=[self._cookie(make_token(user), TOKEN_TTL)])

    # ---------- POST ----------
    def do_POST(self):
        p = self.path.split("?")[0]
        if p == "/api/login":
            return self.login(self._body())
        if p == "/api/register":
            return self.register(self._body())
        if p == "/api/logout":
            return self.logout()

        user = self._need_auth()
        if not user:
            return
        # 上传是原始字节流，必须自己读完 body，不能走统一的 JSON 解析
        if p == "/api/upload":
            return self.upload(user)
        body = self._body()

        if p == "/api/chat":
            return self.chat(body, user)

        if p == "/api/password":
            return self.change_password(user, body)

        if p == "/api/cancel":
            run_id = body.get("runId") or ""
            item = RUNS.get(run_id)
            if item and item[1] == user and item[0].poll() is None:
                proc = item[0]
                try:
                    subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                                   capture_output=True)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
                return self._json({"ok": True})
            return self._json({"ok": False, "reason": "not running"})

        if p == "/api/meta":
            sid = body.get("id")
            if not sid:
                return self._json({"error": "id required"}, 400)
            if not can_see(sid, user):
                return self._json({"error": "无权访问这个对话"}, 403)
            return self._json(patch_meta(sid, body.get("patch") or {}))

        if p.startswith("/api/session/") and p.endswith("/delete"):
            sid = p[len("/api/session/"):-len("/delete")]
            if not can_see(sid, user):
                return self._json({"error": "无权访问这个对话"}, 403)
            f = SESS_DIR / f"{sid}.json"
            if f.exists():
                f.unlink()
            with _lock:
                meta = load_meta()
                meta.pop(sid, None)
                save_meta(meta)
                owners = load_owners()
                owners.pop(sid, None)
                save_owners(owners)
            return self._json({"ok": True})

        if p == "/api/models":
            models, err = list_models()
            return self._json({"models": models, "error": err})

        if p == "/api/skills":
            return self._json(list_skills())

        if p == "/api/folders":
            return self._json(folder_op(body))

        return self._json({"error": "not found"}, 404)

    # ---------- 附件上传：按账号分目录，写到工作区 uploads/<账号>/ ----------
    def upload(self, user):
        raw = self.headers.get("X-Filename") or ""
        name = unquote(raw) or "file"
        name = os.path.basename(name.replace("\\", "/")) or "file"
        name = re.sub(r'[<>:"|?*\x00-\x1f]', "_", name).strip(" .")[:110] or "file"
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0:
            return self._json({"error": "空文件"}, 400)
        if length > UPLOAD_MAX:
            return self._json({"error": "单个文件不能超过 100 MB"}, 413)

        ws = Path(read_config()["workspace"])
        folder = safe_dirname(user)
        updir = ws / "uploads" / folder
        updir.mkdir(parents=True, exist_ok=True)

        stamp = time.strftime("%Y%m%d_%H%M%S")
        dest = updir / f"{stamp}_{name}"
        n = 1
        while dest.exists():
            dest = updir / f"{stamp}_{n}_{name}"
            n += 1

        got = 0
        try:
            with dest.open("wb") as f:
                while got < length:
                    chunk = self.rfile.read(min(65536, length - got))
                    if not chunk:
                        break
                    f.write(chunk)
                    got += len(chunk)
        except Exception as e:
            try:
                dest.unlink()
            except Exception:
                pass
            return self._json({"error": f"写入失败：{e}"}, 500)

        return self._json({
            "ok": True, "name": name, "rel": f"uploads/{folder}/{dest.name}",
            "abs": str(dest), "size": got,
        })

    # ---------- 核心：跑一轮对话 ----------
    def chat(self, body, user):
        message = (body.get("message") or "").strip()
        sid = (body.get("sessionId") or "").strip()
        model = (body.get("model") or "").strip()
        workspace = (body.get("workspace") or "").strip()
        auto_approve = bool(body.get("autoApprove", True))

        cfg = read_config()
        model = model or cfg["model"]
        workspace = workspace or cfg["workspace"]
        exe = agent_mini_exe()

        if not message:
            return self._json({"error": "消息为空"}, 400)
        if not exe:
            return self._json({"error": "找不到 agent-mini 可执行文件"}, 500)
        if sid and not can_see(sid, user):
            return self._json({"error": "无权访问这个对话"}, 403)

        run_id = uuid.uuid4().hex[:12]
        report = REPORT_DIR / f"{run_id}.json"
        cmd = [exe, "chat", "-m", message]
        if sid:
            cmd += ["-s", sid]
        cmd += ["--provider", cfg["provider"], "--model", model]
        if workspace:
            cmd += ["--workspace", workspace]
        if auto_approve:
            cmd += ["-y"]
        cmd += ["--report", str(report)]

        env = os.environ.copy()
        env.pop("PYTHONNOUSERSITE", None)
        env.pop("PYTHONPATH", None)
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONUTF8"] = "1"

        # SSE 头
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache, no-transform")
        self.send_header("Connection", "keep-alive")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True

        def emit(obj):
            try:
                self.wfile.write(("data: " + json.dumps(obj, ensure_ascii=False) + "\n\n")
                                 .encode("utf-8"))
                self.wfile.flush()
                return True
            except Exception:
                return False

        try:
            proc = subprocess.Popen(
                cmd, cwd=str(AM_HOME), env=env,
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
                text=True, encoding="utf-8", errors="replace", bufsize=1,
                creationflags=subprocess.CREATE_NEW_PROCESS_GROUP,
            )
        except Exception as e:
            emit({"type": "error", "message": f"启动失败：{e}"})
            return

        RUNS[run_id] = (proc, user)
        emit({"type": "start", "runId": run_id, "model": model, "workspace": workspace})

        tools = []
        buf_text = []
        started = time.time()
        alive = True

        try:
            for raw in proc.stdout:
                kind, text, name = classify(raw)
                if kind == "skip":
                    continue
                if kind == "text":
                    buf_text.append(text)
                if kind == "tool":
                    tools.append({"name": name, "detail": text, "ok": None})
                if kind == "toolres" and tools:
                    tools[-1]["ok"] = not text.startswith("✗") and not text.startswith("⚠")
                    tools[-1]["result"] = text
                alive = emit({"type": "log", "kind": kind, "text": text, "name": name})
                if not alive:
                    break
        except Exception as e:
            emit({"type": "error", "message": f"读取输出出错：{e}"})

        proc.wait()
        RUNS.pop(run_id, None)
        elapsed = time.time() - started

        data = {}
        if report.exists():
            try:
                data = json.loads(report.read_text("utf-8"))
            except Exception:
                data = {}
            try:
                report.unlink()
            except Exception:
                pass

        new_sid = data.get("session") or sid
        reply = data.get("reply") or ("\n".join(buf_text).strip())

        if not alive:
            return

        if new_sid:
            set_owner(new_sid, user)
            patch = {"model": model, "workspace": workspace}
            if not sid:
                meta = load_meta()
                if not (meta.get(new_sid) or {}).get("title"):
                    src = message
                    if src.startswith("【技能："):
                        cut = src.find("\n——————\n")
                        if cut != -1:
                            src = src[cut + len("\n——————\n"):]
                    t_src = "\n".join(l for l in src.splitlines()
                                      if not l.strip().startswith("- uploads/")
                                      and not l.startswith("我上传了以下文件"))
                    patch["title"] = (t_src.strip() or "新对话")[:30].replace("\n", " ")
            patch_meta(new_sid, patch)

        emit({
            "type": "done",
            "runId": run_id,
            "session": new_sid,
            "reply": reply,
            "tools": data.get("tool_calls") or tools,
            "usage": data.get("usage") or {},
            "iterations": data.get("iterations"),
            "elapsed": round(elapsed, 1),
            "finish": data.get("finish_reason"),
            "code": proc.returncode,
        })


def pick_port(preferred):
    for port in range(preferred, preferred + 20):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            if s.connect_ex(("127.0.0.1", port)) != 0:
                return port
    return preferred


def already_running(port):
    """端口上已经是我们自己的服务，就不用再开一个。"""
    try:
        with urlopen(f"http://127.0.0.1:{port}/api/ping", timeout=1.2) as r:
            data = json.loads(r.read().decode("utf-8"))
        return data.get("app") == "agentmini"
    except Exception:
        return False


def lan_ips():
    """列出本机可用的局域网 IPv4，给手机访问用。"""
    out = []
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if ip and not ip.startswith("127.") and ip not in out:
                out.append(ip)
    except Exception:
        pass
    if not out:
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.connect(("8.8.8.8", 80))
            out.append(s.getsockname()[0])
            s.close()
        except Exception:
            pass
    return out


def main():
    argv = sys.argv[1:]
    lan = "--lan" in argv
    ports = [a for a in argv if not a.startswith("--")]
    want = int(ports[0]) if ports else 8765
    host = "0.0.0.0" if lan else "127.0.0.1"
    if already_running(want):
        url = f"http://127.0.0.1:{want}"
        print("=" * 56)
        print("  Agent Mini 界面已经在运行")
        print(f"  {url}")
        print("  没有再开一个实例；浏览器会自动打开这个地址")
        print("=" * 56)
        if not os.environ.get("AMUI_NO_OPEN"):
            webbrowser.open(url)
        time.sleep(1.2)
        return
    port = pick_port(want)
    srv = ThreadingHTTPServer((host, port), Handler)
    srv.daemon_threads = True
    url = f"http://127.0.0.1:{port}"
    print("=" * 56)
    print("  Agent Mini 图形界面已启动")
    print(f"  本机：{url}")
    if lan:
        for ip in lan_ips():
            print(f"  局域网：http://{ip}:{port}   （手机 / iPad 用这个）")
        print("  提示：同一 WiFi 下明文传输，别在公共网络开")
    else:
        print("  只允许本机访问；要手机连就加参数：python server.py --lan")
    print("  关闭这个窗口即停止服务")
    print("=" * 56)
    if not os.environ.get("AMUI_NO_OPEN"):
        threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止")


if __name__ == "__main__":
    main()