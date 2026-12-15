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
import base64
import hashlib
import hmac
import io
import json
import mimetypes
import os
import re
import secrets
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import uuid
import webbrowser
import zipfile
import datetime
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import URLError
from urllib.parse import unquote, urlparse
from urllib.request import Request, urlopen

APP_DIR = Path(__file__).resolve().parent
DATA_DIR = APP_DIR / "data"
REPORT_DIR = DATA_DIR / "reports"
META_FILE = DATA_DIR / "meta.json"
USERS_FILE = DATA_DIR / "users.json"
OWNERS_FILE = DATA_DIR / "owners.json"
FOLDERS_FILE = DATA_DIR / "folders.json"
MEM_DIR = DATA_DIR / "memory"
SECRET_FILE = DATA_DIR / "secret.key"

TOKEN_TTL = 30 * 24 * 3600          # 登录有效期 30 天
PBKDF2_ROUNDS = 200_000
USER_NAME_RE = re.compile(r"^[A-Za-z0-9_\-\u4e00-\u9fa5]{2,20}$")

HOME = Path.home()
AM_HOME = HOME / ".agent-mini"
SESS_DIR = AM_HOME / "sessions"
CONFIG_FILE = AM_HOME / "config.json"
DS_MODEL = "deepseek-web"   # 走 DeepSeek 网页账号的“纯问答”模型，由本进程代理成 OpenAI 接口
PORT = 8765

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
# 侧边栏分组 = 项目：名字 + 工作目录 + 默认模型 + 权限档 + 独立记忆
# --------------------------------------------------------------------------- #
SANDBOX_LEVELS = ("", "workspace", "readonly", "unrestricted")


def _folder_slug(name):
    """分组名 → 记忆文件名：保留中文，去掉路径分隔符和空白。"""
    s = re.sub(r'[\\/:*?"<>|\s]+', "_", str(name or "").strip())
    return (s.strip("._") or "default")[:60]


def _norm_folder(x):
    """把一个分组条目规整成对象；老的字符串数组也能转。"""
    if isinstance(x, str):
        name = x.strip()[:40]
        return {"name": name, "workspace": "", "model": "", "sandbox": ""} if name else None
    if not isinstance(x, dict):
        return None
    name = str(x.get("name") or "").strip()[:40]
    if not name:
        return None
    sandbox = str(x.get("sandbox") or "").strip()
    return {
        "name": name,
        "workspace": str(x.get("workspace") or "").strip(),
        "model": str(x.get("model") or "").strip()[:80],
        "sandbox": sandbox if sandbox in SANDBOX_LEVELS else "",
    }


def load_folders():
    """分组列表（对象形式），兼容旧版纯字符串。"""
    d = _read_json(FOLDERS_FILE, [])
    if not isinstance(d, list):
        return []
    out, seen = [], set()
    for x in d:
        f = _norm_folder(x)
        if f and f["name"] not in seen:
            seen.add(f["name"])
            out.append(f)
    return out


def folder_names(items=None):
    return [f["name"] for f in (items if items is not None else load_folders())]


def folder_meta_map(items=None):
    return {f["name"]: f for f in (items if items is not None else load_folders())}


def save_folders(items):
    with _lock:
        _write_json(FOLDERS_FILE, [f for f in (_norm_folder(x) for x in items) if f])


def find_folder(name):
    for f in load_folders():
        if f["name"] == name:
            return f
    return None


def _ensure_dir(raw, mkdir=False):
    """校验/创建项目文件夹。返回 (规范化路径, 错误信息)。"""
    raw = str(raw or "").strip()
    if not raw:
        return "", None
    try:
        p = Path(raw).expanduser()
    except (OSError, ValueError):
        return "", "路径不合法：%s" % raw
    if p.is_dir():
        return str(p), None
    if mkdir:
        try:
            p.mkdir(parents=True, exist_ok=True)
            return str(p), None
        except OSError as e:
            return "", "建不了这个文件夹：%s" % e
    return "", "这个文件夹不存在：%s" % raw


TREE_SKIP = {".git", "node_modules", "__pycache__", ".venv", "venv", "env", "dist",
             "build", ".next", ".nuxt", ".idea", ".vscode", "logs", "target", "vendor"}


def list_tree(workspace, limit=1500):
    """给输入框的 @ 补全列出项目里的文件和文件夹（文件夹带结尾斜杠）。"""
    try:
        root = Path(workspace).expanduser()
    except (OSError, ValueError):
        return [], False
    if not root.is_dir():
        return [], False
    items, truncated = [], False
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames
                             if d not in TREE_SKIP and not d.startswith(".")
                             and not d.startswith("_backup"))
        here = Path(dirpath)
        if here != root:
            try:
                items.append(here.relative_to(root).as_posix() + "/")
            except ValueError:
                pass
            if len(items) >= limit:
                truncated = True
                break
        for fn in sorted(filenames):
            try:
                rel = (here / fn).relative_to(root).as_posix()
            except ValueError:
                continue
            items.append(rel)
            if len(items) >= limit:
                truncated = True
                break
        if truncated:
            break
    items.sort()
    return items, truncated


AT_TOKEN = re.compile(
    r'(?<![\w@])@(?:"([^"\n]{1,300})"|([^\s@，。；：、“”‘’（）()\[\]【】<>]{1,160}))')


def _ref_block(path, label, max_bytes):
    """读一个文件，返回 markdown 代码块；读不了返回 None。"""
    try:
        if path.stat().st_size > max_bytes * 4:
            return None
        data = path.read_text("utf-8", errors="replace")
    except (OSError, ValueError):
        return None
    if len(data) > max_bytes:
        data = data[:max_bytes] + "\n…（文件过长，已截断）"
    lang = path.suffix.lstrip(".").lower() or "text"
    return "### %s\n```%s\n%s\n```" % (label, lang, data)


def expand_at_refs(message, workspace, max_files=3, max_bytes=40000, allow_abs=False):
    """把消息里的 @路径 展开成文件内容；@文件夹/ 会读进里面的文件。

    allow_abs=True 时允许引用项目之外的绝对路径（仅限本机访问）。
    """
    try:
        root = Path(workspace).expanduser().resolve()
    except (OSError, ValueError):
        root = None
    seen, blocks = [], []

    def walk_dir(base, cap):
        out = []
        for dirpath, dirnames, filenames in os.walk(base):
            dirnames[:] = sorted(d for d in dirnames
                                 if d not in TREE_SKIP and not d.startswith("."))
            for fn in sorted(filenames):
                out.append(Path(dirpath) / fn)
                if len(out) >= cap:
                    return out
        return out

    for m in AT_TOKEN.finditer(message):
        raw = (m.group(1) or m.group(2) or "").strip().strip("。,;:：、").replace("\\", "/")
        if not raw or raw in seen:
            continue
        seen.append(raw)
        try:
            target = Path(raw).expanduser()
            is_abs = target.is_absolute()
            base = target.resolve() if is_abs else ((root / raw).resolve() if root else None)
        except (OSError, ValueError):
            continue
        if base is None:
            continue
        if is_abs and not allow_abs:
            continue
        if not is_abs and root is not None and base != root and root not in base.parents:
            continue

        if base.is_dir():
            for f in walk_dir(base, max(1, max_files - len(blocks))):
                try:
                    label = str(f.relative_to(root).as_posix()) if root and root in f.parents \
                        else f.name
                except ValueError:
                    label = f.name
                block = _ref_block(f, label, max_bytes)
                if block:
                    blocks.append(block)
                if len(blocks) >= max_files:
                    break
        elif base.is_file():
            block = _ref_block(base, raw if not is_abs else base.name, max_bytes)
            if block:
                blocks.append(block)
        if len(blocks) >= max_files:
            break

    if not blocks:
        return message
    return (message + "\n\n## 用户引用的文件（内容已读入，不用再读）\n\n"
            + "\n\n".join(blocks))


PICK_LOCK = threading.Lock()


def pick_folder_dialog():
    """在电脑桌面弹出选文件夹对话框（手机点也是弹在电脑上）。"""
    if not PICK_LOCK.acquire(blocking=False):
        return {"error": "已经有一个选择框开着，先在电脑上选完"}
    try:
        ps = (
            "[Console]::OutputEncoding=[System.Text.Encoding]::UTF8;"
            "Add-Type -AssemblyName System.Windows.Forms;"
            "$d = New-Object System.Windows.Forms.FolderBrowserDialog;"
            "$d.Description = '选择项目文件夹';"
            "$d.ShowNewFolderButton = $true;"
            "if ($d.ShowDialog() -eq 'OK') { Write-Output $d.SelectedPath }"
        )
        out = subprocess.run(
            ["powershell.exe", "-NoProfile", "-STA", "-Command", ps],
            capture_output=True, text=True, timeout=300,
            encoding="utf-8", errors="replace",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        path = "\n".join(x for x in (out.stdout or "").splitlines() if x.strip()).strip()
        if not path:
            return {"canceled": True}
        return {"path": path, "canceled": False}
    except subprocess.TimeoutExpired:
        return {"error": "等你选文件夹太久（5 分钟），超时了"}
    except OSError as e:
        return {"error": "打不开选择框：%s" % e}
    finally:
        PICK_LOCK.release()


def pick_files_dialog():
    """在电脑桌面弹出选文件对话框（可多选）。"""
    if not PICK_LOCK.acquire(blocking=False):
        return {"error": "已经有一个选择框开着，先在电脑上选完"}
    try:
        ps = (
            "[Console]::OutputEncoding=[System.Text.Encoding]::UTF8;"
            "Add-Type -AssemblyName System.Windows.Forms;"
            "$d = New-Object System.Windows.Forms.OpenFileDialog;"
            "$d.Title = '选择要引用的文件';"
            "$d.Multiselect = $true;"
            "$d.Filter = '所有文件 (*.*)|*.*';"
            "if ($d.ShowDialog() -eq 'OK') { Write-Output ($d.FileNames -join \"`n\") }"
        )
        out = subprocess.run(
            ["powershell.exe", "-NoProfile", "-STA", "-Command", ps],
            capture_output=True, text=True, timeout=300,
            encoding="utf-8", errors="replace",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        paths = [x.strip() for x in (out.stdout or "").splitlines() if x.strip()]
        if not paths:
            return {"canceled": True, "paths": []}
        return {"paths": paths, "canceled": False}
    except subprocess.TimeoutExpired:
        return {"error": "等你选文件太久（5 分钟），超时了"}
    except OSError as e:
        return {"error": "打不开选择框：%s" % e}
    finally:
        PICK_LOCK.release()


def capture_screen(user, scale_max=2200):
    """截当前电脑整个屏幕，存到工作区 uploads 下，返回和上传一致的字段。"""
    ws = Path(read_config()["workspace"])
    updir = ws / "uploads" / safe_dirname(user)
    updir.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d_%H%M%S")
    dest = updir / f"{stamp}_截图.png"
    n = 1
    while dest.exists():
        dest = updir / f"{stamp}_{n}_截图.png"
        n += 1
    p = str(dest).replace("'", "''")
    ps = (
        "[Console]::OutputEncoding=[System.Text.Encoding]::UTF8;"
        "Add-Type -AssemblyName System.Windows.Forms;"
        "Add-Type -AssemblyName System.Drawing;"
        "$b = [System.Windows.Forms.SystemInformation]::VirtualScreen;"
        "$bmp = New-Object System.Drawing.Bitmap $b.Width, $b.Height;"
        "$g = [System.Drawing.Graphics]::FromImage($bmp);"
        "$g.CopyFromScreen($b.Location, [System.Drawing.Point]::Empty, $b.Size);"
        "$max = %d;"
        "if ($b.Width -gt $max) {"
        "  $h = [int]($b.Height * $max / $b.Width);"
        "  $s = New-Object System.Drawing.Bitmap $max, $h;"
        "  $g2 = [System.Drawing.Graphics]::FromImage($s);"
        "  $g2.InterpolationMode = 'HighQualityBicubic';"
        "  $g2.DrawImage($bmp, 0, 0, $max, $h);"
        "  $s.Save('%s', [System.Drawing.Imaging.ImageFormat]::Png);"
        "  $g2.Dispose(); $s.Dispose();"
        "} else { $bmp.Save('%s', [System.Drawing.Imaging.ImageFormat]::Png) }"
        "$g.Dispose(); $bmp.Dispose(); Write-Output 'ok'"
    ) % (scale_max, p, p)
    try:
        out = subprocess.run(
            ["powershell.exe", "-NoProfile", "-STA", "-Command", ps],
            capture_output=True, text=True, timeout=30,
            encoding="utf-8", errors="replace",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except subprocess.TimeoutExpired:
        return {"error": "截图超时了"}
    except OSError as e:
        return {"error": "截图失败：%s" % e}
    if not dest.exists() or dest.stat().st_size == 0:
        msg = ((out.stderr or out.stdout or "").strip() or "没有生成图片")[:300]
        return {"error": "截图失败：" + msg}
    return {
        "ok": True, "name": dest.name,
        "rel": f"uploads/{safe_dirname(user)}/{dest.name}",
        "abs": str(dest), "size": dest.stat().st_size,
    }


SNIP_LOCK = threading.Lock()

SNIP_PS = r"""$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing
Add-Type -TypeDefinition 'using System.Runtime.InteropServices; public class DpiAw { [DllImport("user32.dll")] public static extern bool SetProcessDPIAware(); }'
Add-Type -TypeDefinition @'
using System;
using System.Text;
using System.Runtime.InteropServices;
public class SnipWin {
  [DllImport("user32.dll")] public static extern IntPtr GetForegroundWindow();
  [DllImport("user32.dll")] public static extern bool ShowWindow(IntPtr h, int cmd);
  [DllImport("user32.dll")] public static extern bool SetForegroundWindow(IntPtr h);
  [DllImport("user32.dll", CharSet = CharSet.Unicode)] public static extern int GetClassName(IntPtr h, StringBuilder s, int n);
  public static string Cls(IntPtr h) { var b = new StringBuilder(256); GetClassName(h, b, 256); return b.ToString(); }
}
'@
Add-Type -ReferencedAssemblies System.Windows.Forms, System.Drawing -TypeDefinition @'
using System;
using System.Drawing;
using System.Windows.Forms;
public class SnipForm : Form {
  public string Kind { get { return "snip"; } }
  public SnipForm() {
    DoubleBuffered = true;
    SetStyle(ControlStyles.OptimizedDoubleBuffer | ControlStyles.AllPaintingInWmPaint | ControlStyles.UserPaint, true);
    UpdateStyles();
  }
}
'@
[DpiAw]::SetProcessDPIAware() | Out-Null
$target = [IntPtr]::Zero
$fg = [SnipWin]::GetForegroundWindow()
if ($fg -ne [IntPtr]::Zero) {
  $cls = [SnipWin]::Cls($fg)
  if ($cls -notmatch 'Progman|WorkerW|Shell_TrayWnd') { $target = $fg }
}
if ($target -ne [IntPtr]::Zero) {
  [SnipWin]::ShowWindow($target, 6) | Out-Null
  Start-Sleep -Milliseconds 500
}
$vs = [System.Windows.Forms.SystemInformation]::VirtualScreen
$bmp = New-Object System.Drawing.Bitmap $vs.Width, $vs.Height
$g = [System.Drawing.Graphics]::FromImage($bmp)
$g.CopyFromScreen($vs.Location, [System.Drawing.Point]::Empty, $vs.Size)
$g.Dispose()
# 预先做好一张“压暗”的底图，拖动时只贴图，不再每次算半透明蒙版（蒙版每帧重算会闪）
$dim = New-Object System.Drawing.Bitmap $bmp.Width, $bmp.Height
$dg = [System.Drawing.Graphics]::FromImage($dim)
$dg.InterpolationMode = [System.Drawing.Drawing2D.InterpolationMode]::NearestNeighbor
$dg.DrawImageUnscaled($bmp, 0, 0)
$mask = New-Object System.Drawing.SolidBrush ([System.Drawing.Color]::FromArgb(150, 0, 0, 0))
$dg.FillRectangle($mask, 0, 0, $dim.Width, $dim.Height)
$mask.Dispose()
$dg.Dispose()
$f = New-Object SnipForm
$f.FormBorderStyle = 'None'
$f.StartPosition = 'Manual'
$f.AutoScaleMode = [System.Windows.Forms.AutoScaleMode]::None
$f.Bounds = $vs
$f.TopMost = $true
$f.ShowInTaskbar = $false
$f.Cursor = [System.Windows.Forms.Cursors]::Cross
$f.BackColor = [System.Drawing.Color]::Black
$f.KeyPreview = $true
$script:bmp = $bmp
$script:dim = $dim
$script:sel = New-Object System.Drawing.Rectangle 0, 0, 0, 0
$script:down = $false
$script:sx = 0
$script:sy = 0
$script:accent = New-Object System.Drawing.Pen ([System.Drawing.Color]::FromArgb(255, 77, 107, 254)), 2
$script:hintFont = New-Object System.Drawing.Font 'Microsoft YaHei', 14
$script:sizeFont = New-Object System.Drawing.Font 'Consolas', 12
$f.Add_Paint({
  param($s, $e)
  $gfx = $e.Graphics
  $gfx.DrawImageUnscaled($script:dim, 0, 0)
  $r = $script:sel
  if ($r.Width -gt 0 -and $r.Height -gt 0) {
    $gfx.DrawImage($script:bmp, $r, $r, [System.Drawing.GraphicsUnit]::Pixel)
    $gfx.DrawRectangle($script:accent, $r)
    $label = '{0} × {1}' -f $r.Width, $r.Height
    $ly = $r.Y - 26
    if ($ly -lt 4) { $ly = $r.Y + 6 }
    $lx = $r.X
    if ($lx -lt 4) { $lx = 4 }
    $bg = New-Object System.Drawing.SolidBrush ([System.Drawing.Color]::FromArgb(210, 20, 22, 28))
    $sz = $gfx.MeasureString($label, $script:sizeFont)
    $gfx.FillRectangle($bg, $lx, $ly, $sz.Width + 10, $sz.Height + 2)
    $bg.Dispose()
    $gfx.DrawString($label, $script:sizeFont, [System.Drawing.Brushes]::White, $lx + 5, $ly + 1)
  }
  $hint = '拖一个框选区 · 松开完成 · Esc 取消'
  $hb = New-Object System.Drawing.SolidBrush ([System.Drawing.Color]::FromArgb(200, 20, 22, 28))
  $hs = $gfx.MeasureString($hint, $script:hintFont)
  $gfx.FillRectangle($hb, 20, 20, $hs.Width + 14, $hs.Height + 6)
  $hb.Dispose()
  $gfx.DrawString($hint, $script:hintFont, [System.Drawing.Brushes]::White, 27, 23)
})
$f.Add_MouseDown({
  param($s, $e)
  $script:down = $true
  $script:sx = $e.X
  $script:sy = $e.Y
  $script:sel = New-Object System.Drawing.Rectangle $e.X, $e.Y, 0, 0
})
$f.Add_MouseMove({
  param($s, $e)
  if ($script:down) {
    $x = [Math]::Min($script:sx, $e.X)
    $y = [Math]::Min($script:sy, $e.Y)
    $w = [Math]::Abs($e.X - $script:sx)
    $h = [Math]::Abs($e.Y - $script:sy)
    $script:sel = New-Object System.Drawing.Rectangle $x, $y, $w, $h
    $s.Invalidate()
  }
})
$f.Add_MouseUp({
  param($s, $e)
  $script:down = $false
  $s.Close()
})
$f.Add_KeyDown({
  param($s, $e)
  if ($e.KeyCode -eq [System.Windows.Forms.Keys]::Escape) {
    $script:sel = New-Object System.Drawing.Rectangle 0, 0, 0, 0
    $s.Close()
  }
})
$script:guard = New-Object System.Windows.Forms.Timer
$script:guard.Interval = 120000
$script:guard.Add_Tick({
  $script:sel = New-Object System.Drawing.Rectangle 0, 0, 0, 0
  $script:guard.Stop()
  $f.Close()
})
$script:guard.Start()
if ($env:AM_SNIP_TEST -eq '1') {
  $script:tm = New-Object System.Windows.Forms.Timer
  $script:tm.Interval = 500
  $script:tm.Add_Tick({
    $script:sel = New-Object System.Drawing.Rectangle 120, 120, 400, 250
    $script:tm.Stop()
    $f.Close()
  })
  $script:tm.Start()
}
$f.ShowDialog() | Out-Null
if ($target -ne [IntPtr]::Zero) {
  [SnipWin]::ShowWindow($target, 9) | Out-Null
  [SnipWin]::SetForegroundWindow($target) | Out-Null
}
if ($script:sel.Width -gt 8 -and $script:sel.Height -gt 8) {
  $crop = $script:bmp.Clone($script:sel, $script:bmp.PixelFormat)
  $crop.Save('__DEST__', [System.Drawing.Imaging.ImageFormat]::Png)
  $crop.Dispose()
  Write-Output 'OK'
} else {
  Write-Output 'CANCEL'
}
$script:bmp.Dispose()
$script:dim.Dispose()
$f.Dispose()
"""


def snip_region(user):
    """在电脑屏幕上弹一个全屏覆盖层，让用户直接拖一个框选区。"""
    if not SNIP_LOCK.acquire(blocking=False):
        return {"error": "已经有一个选区框开着，先拖完或按 Esc"}
    ws = Path(read_config()["workspace"])
    updir = ws / "uploads" / safe_dirname(user)
    updir.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d_%H%M%S")
    dest = updir / f"{stamp}_选区.png"
    n = 1
    while dest.exists():
        dest = updir / f"{stamp}_{n}_选区.png"
        n += 1
    script = SNIP_PS.replace("__DEST__", str(dest).replace("'", "''"))
    tf = None
    try:
        fd, tf = tempfile.mkstemp(prefix="amsnip_", suffix=".ps1")
        os.close(fd)
        with open(tf, "w", encoding="utf-8-sig", newline="\r\n") as fh:
            fh.write(script)
        out = subprocess.run(
            ["powershell.exe", "-NoProfile", "-STA", "-ExecutionPolicy", "Bypass", "-File", tf],
            capture_output=True, text=True, timeout=300,
            encoding="utf-8", errors="replace",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        text = ((out.stdout or "") + "\n" + (out.stderr or "")).strip()
    except subprocess.TimeoutExpired:
        return {"error": "等你拖选区太久（5 分钟），超时了"}
    except OSError as e:
        return {"error": "打不开选区框：%s" % e}
    finally:
        SNIP_LOCK.release()
        if tf:
            try:
                os.unlink(tf)
            except OSError:
                pass
    if "CANCEL" in text:
        return {"canceled": True}
    if not dest.exists() or dest.stat().st_size == 0:
        return {"error": "选区截图失败：" + (text[:300] or "没有生成图片")}
    return {
        "ok": True, "name": dest.name,
        "rel": f"uploads/{safe_dirname(user)}/{dest.name}",
        "abs": str(dest), "size": dest.stat().st_size,
    }


# ---- 每个项目自己的记忆（agent-mini 的 memory.json 同格式）----
def folder_memory_file(name):
    return MEM_DIR / (_folder_slug(name) + ".json")


def load_facts(name):
    d = _read_json(folder_memory_file(name), [])
    if not isinstance(d, list):
        return []
    out = []
    for e in d:
        if isinstance(e, dict) and e.get("key"):
            out.append({"key": str(e["key"]), "value": str(e.get("value") or ""),
                        "timestamp": str(e.get("timestamp") or "")})
    return out


def save_facts(name, facts):
    MEM_DIR.mkdir(parents=True, exist_ok=True)
    with _lock:
        _write_json(folder_memory_file(name), facts[-1000:])


def add_fact(name, key, value):
    key = (key or "").strip()[:60]
    if not key:
        return False, "记忆的标题不能为空"
    facts = [f for f in load_facts(name) if f["key"].strip().lower() != key.lower()]
    facts.append({"key": key, "value": (value or "").strip()[:2000],
                  "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S")})
    save_facts(name, facts)
    return True, ""


def del_fact(name, key):
    norm = (key or "").strip().lower()
    facts = load_facts(name)
    kept = [f for f in facts if f["key"].strip().lower() != norm]
    if len(kept) == len(facts):
        return False, "没有这条记忆"
    save_facts(name, kept)
    return True, ""


# ---- 项目的 AGENTS.md（agent-mini 每次运行都会读 workspace 根目录的这个文件）----
def agents_path(name):
    f = find_folder(name)
    if not f or not f["workspace"]:
        return None
    try:
        return Path(f["workspace"]).expanduser() / "AGENTS.md"
    except (OSError, ValueError):
        return None


def read_agents(name):
    p = agents_path(name)
    if not p:
        return ""
    try:
        return p.read_text("utf-8", errors="replace")
    except OSError:
        return ""


def write_agents(name, text):
    p = agents_path(name)
    if not p:
        return False, "先给这个分组设置项目文件夹"
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text((text or "").strip() + "\n", "utf-8")
    except OSError as e:
        return False, "写不进去：%s" % e
    return True, ""


AGENTS_TEMPLATE = """# 项目约定

<!-- 这个文件每次对话都会被自动读到。只写“必须遵守的规矩”，越短越管用；写完可以把这些提示删掉。 -->

## 技术栈
<!-- 例如：Python 3.13 + Flask，前端原生 JS，不要引入新框架 -->

## 怎么跑
<!-- 例如：python server.py --lan；日志在 logs/server.log -->

## 代码风格
<!-- 例如：变量 snake_case，改动集中在一处，不要顺手重构 -->

## 别动这些
<!-- 例如：data/ 目录、logs/、已经上线的接口 -->
"""


def ensure_agents(name):
    """给新项目落一个带注释的 AGENTS.md 模板（已存在就不动）。"""
    p = agents_path(name)
    if not p:
        return False
    if p.exists():
        return False
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(AGENTS_TEMPLATE, "utf-8")
        return True
    except OSError:
        return False


def project_state(name):
    """一个项目的完整面板数据。"""
    meta = find_folder(name) or {"name": name, "workspace": "", "model": "", "sandbox": ""}
    p = agents_path(name)
    return {
        "ok": True,
        "meta": meta,
        "facts": load_facts(name),
        "agents_md": read_agents(name),
        "agents_path": str(p) if p else "",
    }


def project_op(body):
    """项目面板的读写：设置、记忆增删、AGENTS.md 保存。"""
    op = (body.get("op") or "").strip()
    name = (body.get("name") or "").strip()[:40]
    if not name:
        return {"error": "缺少分组名"}
    if not find_folder(name):
        return {"error": "分组不存在"}

    if op == "get":
        return project_state(name)

    if op == "save":
        items = load_folders()
        for f in items:
            if f["name"] != name:
                continue
            if "workspace" in body:
                ws, err = _ensure_dir(body.get("workspace"), mkdir=bool(body.get("mkdir")))
                if err:
                    return {"error": err}
                f["workspace"] = ws
            if "model" in body:
                f["model"] = str(body.get("model") or "").strip()[:80]
            if "sandbox" in body:
                s = str(body.get("sandbox") or "").strip()
                f["sandbox"] = s if s in SANDBOX_LEVELS else ""
        save_folders(items)
        return project_state(name)

    if op == "fact.add":
        ok, err = add_fact(name, body.get("key"), body.get("value"))
        return {"error": err} if not ok else project_state(name)

    if op == "fact.del":
        ok, err = del_fact(name, body.get("key"))
        return {"error": err} if not ok else project_state(name)

    if op == "agents.save":
        ok, err = write_agents(name, body.get("text"))
        return {"error": err} if not ok else project_state(name)

    return {"error": "未知操作"}


def folder_op(body):
    """新建 / 改名 / 删除 / 改设置；改名和删除会同步更新会话的 folder 字段。"""
    op = (body.get("op") or "").strip()
    name = (body.get("name") or "").strip()[:40]
    items = load_folders()

    if op == "add":
        if not name:
            return {"error": "分组名不能为空"}
        if name in folder_names(items):
            return {"ok": True, "folders": folder_names(items), "folderMeta": folder_meta_map(items)}
        ws, err = _ensure_dir(body.get("workspace"), mkdir=bool(body.get("mkdir")))
        if err:
            return {"error": err}
        items.append({"name": name, "workspace": ws,
                      "model": str(body.get("model") or "").strip()[:80],
                      "sandbox": str(body.get("sandbox") or "").strip()
                      if body.get("sandbox") in SANDBOX_LEVELS else ""})
        save_folders(items)
        made = ensure_agents(name)
        return {"ok": True, "folders": folder_names(items), "folderMeta": folder_meta_map(items),
                "agentsCreated": made}

    if op == "rename":
        to = (body.get("to") or "").strip()[:40]
        names = folder_names(items)
        if name not in names:
            return {"error": "分组不存在"}
        if not to:
            return {"error": "新名字不能为空"}
        if to != name and to in names:
            return {"error": "已经有同名分组"}
        for f in items:
            if f["name"] == name:
                f["name"] = to
        save_folders(items)
        with _lock:
            meta = load_meta()
            for item in meta.values():
                if (item or {}).get("folder") == name:
                    item["folder"] = to
            save_meta(meta)
        # 记忆文件跟着改名，否则记忆会丢
        old_mem, new_mem = folder_memory_file(name), folder_memory_file(to)
        if old_mem.exists() and old_mem != new_mem:
            try:
                new_mem.parent.mkdir(parents=True, exist_ok=True)
                old_mem.replace(new_mem)
            except OSError:
                pass
        return {"ok": True, "folders": folder_names(items), "folderMeta": folder_meta_map(items)}

    if op == "del":
        if name in folder_names(items):
            items = [f for f in items if f["name"] != name]
            save_folders(items)
        with _lock:
            meta = load_meta()
            for item in meta.values():
                if (item or {}).get("folder") == name:
                    item.pop("folder", None)
            save_meta(meta)
        try:
            folder_memory_file(name).unlink()
        except OSError:
            pass
        return {"ok": True, "folders": folder_names(items), "folderMeta": folder_meta_map(items)}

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
        # 默认只允许本机注册账号；公网/局域网过来的只能登录已有账号
        "allowRemoteRegister": bool(cfg.get("allowRemoteRegister")),
    }


def agent_mini_exe():
    exe = shutil.which("agent-mini")
    if exe:
        return exe
    return _store_python_exe()


def ensure_ds_provider():
    """让 agent-mini 认识 provider=local + deepseek-web：指向本进程的 /v1 代理。"""
    cfg = {}
    if CONFIG_FILE.exists():
        try:
            cfg = json.loads(CONFIG_FILE.read_text("utf-8"))
        except Exception:
            cfg = {}
    provs = cfg.setdefault("providers", {})
    cur = provs.get("local") or {}
    want_url = "http://127.0.0.1:%d/v1" % PORT
    if cur.get("baseUrl") == want_url and cur.get("model") == DS_MODEL:
        return False
    cur.update({"baseUrl": want_url, "apiKey": "local", "model": DS_MODEL,
                "reasoningEffort": None})
    provs["local"] = cur
    CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
    CONFIG_FILE.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), "utf-8")
    return True


def ds_ready():
    """有没有可用的 DeepSeek 网页账号（配了 userToken 才算）。"""
    try:
        import dsweb
        return bool(dsweb.clean_token(dsweb.load_token()))
    except Exception:                                            # noqa: BLE001
        return False


DS_IMAGE_PROMPT = ("请仔细看这张图片，先用一句话说它是什么，再把画面里能看到的文字逐条"
                   "转写出来，最后说明布局和关键内容。不要客套话。")


def ds_describe(paths, prompt=DS_IMAGE_PROMPT, timeout=180):
    """用自己登录的 DeepSeek 网页账号看图（真看图，不是本地转文字）。

    返回 (提示词片段, 用到的图片路径)。失败返回 ("", [])。
    """
    import dsweb
    parts, used = [], []
    for p in (paths or [])[:3]:
        try:
            ans = (dsweb.ask(prompt, images=[p], timeout=timeout) or "").strip()
        except Exception:                                        # noqa: BLE001
            continue
        if ans:
            used.append(p)
            parts.append("- 图片 %s：\n%s" % (os.path.basename(p), ans))
    if not parts:
        return "", []
    return ("【图片内容（由 DeepSeek 网页账号看图得出，你看不到原始像素，只能依赖这段转述）】\n"
            + "\n".join(parts)), used


def img_to_temp(url, limit=20 * 1024 * 1024):
    """把 OpenAI 里的 image_url（data: base64 / http(s) / 本地路径）落成临时文件。"""
    if not url:
        return ""
    url = str(url).strip()
    TMP_IMG = DATA_DIR / "tmpimg"
    TMP_IMG.mkdir(parents=True, exist_ok=True)
    if url.startswith("data:"):
        try:
            head, b64 = url.split(",", 1)
            ext = ".png"
            for k, e in (("image/jpeg", ".jpg"), ("image/jpg", ".jpg"),
                         ("image/webp", ".webp"), ("image/gif", ".gif"),
                         ("image/bmp", ".bmp")):
                if k in head:
                    ext = e
            blob = base64.b64decode(b64)
        except Exception:                                        # noqa: BLE001
            return ""
        p = TMP_IMG / (uuid.uuid4().hex[:12] + ext)
        p.write_bytes(blob)
        return str(p)
    if url.startswith(("http://", "https://")):
        try:
            with urlopen(url, timeout=30) as r:
                blob = r.read(limit)
            ext = mimetypes.guess_extension(
                (r.headers.get("Content-Type") or "").split(";")[0].strip()) or ".png"
        except Exception:                                        # noqa: BLE001
            return ""
        p = TMP_IMG / (uuid.uuid4().hex[:12] + ext)
        p.write_bytes(blob)
        return str(p)
    return url if os.path.exists(url) else ""


# --------------------------------------------------------------------------- #
# 定时任务（参考 APScheduler 的触发器 / croniter 的 cron 解析，自己实现，不加依赖）
# --------------------------------------------------------------------------- #
SCHED_FILE = DATA_DIR / "schedules.json"
SCHED_RUN_FILE = DATA_DIR / "sched_runs.json"
SCHED_LOCK = threading.Lock()
SCHED_RUNNING = set()
SCHED_TICK = 15
SCHED_TYPES = ("interval", "daily", "weekly", "cron")
WEEK_NAMES = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]


def _read_json(path, default):
    try:
        if path.exists():
            return json.loads(path.read_text("utf-8"))
    except Exception:
        pass
    return default


def load_schedules():
    d = _read_json(SCHED_FILE, [])
    return d if isinstance(d, list) else []


def save_schedules(items):
    _write_json(SCHED_FILE, items)


def load_sched_runs():
    d = _read_json(SCHED_RUN_FILE, {})
    return d if isinstance(d, dict) else {}


def save_sched_runs(d):
    _write_json(SCHED_RUN_FILE, d)


def _parse_hm(s):
    try:
        hh, mm = str(s).split(":")[:2]
        return max(0, min(23, int(hh))), max(0, min(59, int(mm)))
    except Exception:
        return 9, 0


def schedule_text(s):
    kind = (s or {}).get("type")
    if kind == "interval":
        m = int(s.get("minutes") or 0)
        if m >= 60 and m % 60 == 0:
            return "每 %d 小时" % (m // 60)
        return "每 %d 分钟" % m
    if kind == "daily":
        return "每天 %s" % (s.get("time") or "09:00")
    if kind == "weekly":
        wd = int(s.get("weekday") or 1)
        return "每%s %s" % (WEEK_NAMES[max(0, min(6, wd - 1))], s.get("time") or "09:00")
    if kind == "cron":
        return "cron %s" % (s.get("expr") or "")
    return "未设置"


def _cron_field(field, val, lo, hi):
    for part in str(field).split(","):
        part = part.strip()
        if not part:
            continue
        step = 1
        if "/" in part:
            part, sp = part.split("/", 1)
            try:
                step = max(1, int(sp))
            except ValueError:
                return False
            part = part.strip()
        if part == "*":
            start, end = lo, hi
        elif "-" in part:
            a, _, b = part.partition("-")
            try:
                start, end = int(a), int(b)
            except ValueError:
                return False
        else:
            try:
                start = end = int(part)
            except ValueError:
                return False
        if start <= val <= end and (val - start) % step == 0:
            return True
    return False


def cron_match(expr, dt):
    parts = str(expr).split()
    if len(parts) != 5:
        return False
    mi, ho, dom, mon, dow = parts
    if not _cron_field(mi, dt.minute, 0, 59):
        return False
    if not _cron_field(ho, dt.hour, 0, 23):
        return False
    if not _cron_field(dom, dt.day, 1, 31):
        return False
    if not _cron_field(mon, dt.month, 1, 12):
        return False
    cron_dow = (dt.weekday() + 1) % 7          # 周一=1 … 周日=0
    return _cron_field(dow, cron_dow, 0, 6)


def sched_next(schedule, after=None):
    """算下一次触发时间戳；算不出来返回 0。"""
    s = schedule or {}
    kind = s.get("type")
    now_ts = time.time() if after is None else float(after)
    now = datetime.datetime.fromtimestamp(now_ts)
    if kind == "interval":
        mins = max(1, int(s.get("minutes") or 60))
        return now_ts + mins * 60
    if kind == "daily":
        hh, mm = _parse_hm(s.get("time") or "09:00")
        cand = now.replace(hour=hh, minute=0, second=0, microsecond=0) + datetime.timedelta(minutes=mm)
        if cand <= now:
            cand += datetime.timedelta(days=1)
        return cand.timestamp()
    if kind == "weekly":
        hh, mm = _parse_hm(s.get("time") or "09:00")
        want = max(1, min(7, int(s.get("weekday") or 1)))
        cand = now.replace(hour=hh, minute=0, second=0, microsecond=0) + datetime.timedelta(minutes=mm)
        for _ in range(9):
            if cand > now and cand.isoweekday() == want:
                return cand.timestamp()
            cand += datetime.timedelta(days=1)
        return 0
    if kind == "cron":
        expr = (s.get("expr") or "").strip()
        if len(expr.split()) != 5:
            return 0
        t = now.replace(second=0, microsecond=0) + datetime.timedelta(minutes=1)
        for _ in range(60 * 24 * 366):
            if cron_match(expr, t):
                return t.timestamp()
            t += datetime.timedelta(minutes=1)
        return 0
    return 0


def _sched_view(t, runs):
    out = dict(t)
    out["runs"] = (runs.get(t.get("id")) or [])[:8]
    out["scheduleText"] = schedule_text(t.get("schedule") or {})
    out["stepCount"] = len(norm_steps(t))
    return out


def list_schedules(user):
    runs = load_sched_runs()
    items = [t for t in load_schedules() if (t.get("owner") or "") == user]
    items.sort(key=lambda x: (0 if x.get("enabled") else 1, str(x.get("name") or "")))
    return {"tasks": [_sched_view(t, runs) for t in items]}


def _sched_update(tid, **patch):
    with SCHED_LOCK:
        items = load_schedules()
        found = None
        for t in items:
            if t.get("id") == tid:
                t.update(patch)
                found = t
                break
        if found is not None:
            save_schedules(items)
        return found


def _sched_add_run(tid, entry):
    with SCHED_LOCK:
        runs = load_sched_runs()
        arr = runs.get(tid) or []
        arr.insert(0, dict(entry))
        runs[tid] = arr[:20]
        save_sched_runs(runs)


def _sched_close_run(tid, started, **patch):
    with SCHED_LOCK:
        runs = load_sched_runs()
        arr = runs.get(tid) or []
        for e in arr:
            if abs(float(e.get("at") or 0) - float(started)) < 0.001:
                e.update(patch)
                break
        runs[tid] = arr[:20]
        save_sched_runs(runs)


def norm_steps(task):
    """把任务归一成步骤数组；老任务（只有 prompt）当成一步。"""
    out = []
    for raw in (task.get("steps") or []):
        if not isinstance(raw, dict):
            continue
        sk = (raw.get("skill") or "").strip()
        text = (raw.get("prompt") or "").strip()
        if not sk and not text:
            continue
        out.append({
            "skill": sk,
            "prompt": text,
            "onError": "continue" if (raw.get("onError") == "continue") else "stop",
        })
    if not out:
        out = [{"skill": "", "prompt": (task.get("prompt") or "").strip(), "onError": "stop"}]
    return out


def skill_by_name(name):
    """按技能名找技能（大小写不敏感，也认目录名和文件名）。"""
    name = (name or "").strip()
    if not name:
        return None
    low = name.lower()
    for s in list_skills():
        cands = [s.get("name") or "",
                 Path(s.get("file") or "").stem,
                 Path(s.get("dir") or "").name]
        for c in cands:
            if c and c.lower() == low:
                return s
    return None


def compose_step(skill, text, prev, idx, total):
    """拼一步的消息：有技能就注入 SKILL.md，{{prev}} 换成上一步输出。"""
    text = (text or "").strip()
    if "{{prev}}" in text:
        text = text.replace("{{prev}}", (prev[-6000:] if prev else "（上一步没有输出）"))
    if skill:
        body = (skill.get("prompt") or skill.get("content") or "").strip()[:24000]
        head = "【技能：%s】请严格按以下技能说明执行，不要跳过步骤。\n\n" % skill.get("name")
        if "$ARGUMENTS" in body or "{{args}}" in body:
            arg = text or "（按当前上下文处理）"
            msg = head + body.replace("$ARGUMENTS", arg).replace("{{args}}", arg)
        else:
            msg = head + body + "\n\n——————\n" + (text or "按上面的技能说明处理当前任务。")
    else:
        msg = text or "（空步骤）"
    return msg + ("\n\n（定时任务第 %d/%d 步：直接执行并给出结果，不要反问，也不要等待确认。）"
                  % (idx, total))


def _sched_execute(task):
    """跑一次任务：新会话、按分组的工作区/模型/记忆，按步骤顺序执行。"""
    started = time.time()
    tid = task.get("id") or ""
    owner = task.get("owner") or first_user()
    cfg = read_config()
    proj = find_folder(task.get("folder") or "") if task.get("folder") else None
    ws = (proj.get("workspace") if proj else "") or cfg["workspace"]
    model = task.get("model") or (proj.get("model") if proj else "") or cfg["model"]
    sandbox = (proj.get("sandbox") if proj else "") or ""
    memory = str(folder_memory_file(proj["name"])) if proj else None
    exe = agent_mini_exe()
    sid = uuid.uuid4().hex[:16]
    steps = norm_steps(task)
    total = len(steps)

    _sched_add_run(tid, {"at": started, "status": "running", "session": sid,
                         "seconds": 0, "error": "", "reply": "",
                         "stepTotal": total, "steps": []})
    _sched_update(tid, lastStatus="running", lastRunAt=started)

    if not exe:
        _sched_close_run(tid, started, status="err", error="找不到 agent-mini 可执行文件")
        _sched_update(tid, lastStatus="err", lastError="找不到 agent-mini 可执行文件")
        return

    env = os.environ.copy()
    env.pop("PYTHONNOUSERSITE", None)
    env.pop("PYTHONPATH", None)
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"

    prev = ""
    last_reply = ""
    results = []
    first_error = ""
    stopped_at = 0
    for i, st in enumerate(steps, 1):
        t0 = time.time()
        skill = skill_by_name(st["skill"]) if st["skill"] else None
        if st["skill"] and not skill:
            results.append({"index": i, "skill": st["skill"], "prompt": st["prompt"][:200],
                            "status": "err", "seconds": 0, "error": "技能不存在：" + st["skill"],
                            "reply": ""})
            first_error = first_error or ("第 %d 步技能不存在：%s" % (i, st["skill"]))
            stopped_at = i
            if st["onError"] != "continue":
                break
            continue

        msg = compose_step(skill, st["prompt"], prev, i, total)
        report = REPORT_DIR / ("sched_%s_s%d.json" % (sid, i))
        cmd = [exe, "chat", "-m", msg, "-s", sid, "--provider", cfg["provider"],
               "--model", model, "--workspace", ws, "-y", "--report", str(report)]
        if sandbox:
            cmd += ["--sandbox", sandbox]
        if memory:
            cmd += ["--memory", memory]

        error = ""
        out = ""
        try:
            p = subprocess.run(
                cmd, cwd=str(AM_HOME), env=env,
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=1800, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            out = (p.stdout or "").strip()
            if p.returncode != 0:
                error = ((p.stderr or p.stdout or "").strip()
                         or ("退出码 %s" % p.returncode))[-800:]
        except subprocess.TimeoutExpired:
            error = "执行超时（30 分钟）"
        except OSError as e:
            error = "启动失败：%s" % e

        data = {}
        if report.exists():
            try:
                data = json.loads(report.read_text("utf-8"))
            except Exception:
                data = {}
            try:
                report.unlink()
            except OSError:
                pass
        reply = str(data.get("reply") or "").strip() or out[-4000:]
        step_ok = bool(reply) and not error

        results.append({
            "index": i,
            "skill": st["skill"],
            "prompt": st["prompt"][:200],
            "status": "ok" if step_ok else "err",
            "seconds": round(time.time() - t0, 1),
            "error": error[:400],
            "reply": reply[:400],
        })
        prev = reply or prev
        last_reply = reply or last_reply
        if step_ok:
            continue

        first_error = first_error or ("第 %d 步失败：%s" % (i, error or "没有输出"))
        stopped_at = i
        if st["onError"] != "continue":
            break

    # 没轮到的步骤标成 skipped
    done = {r["index"] for r in results}
    for i in range(1, total + 1):
        if i not in done:
            results.append({"index": i, "skill": steps[i - 1]["skill"],
                            "prompt": steps[i - 1]["prompt"][:200],
                            "status": "skip", "seconds": 0, "error": "", "reply": ""})
    results.sort(key=lambda r: r["index"])

    ran_ok = [r for r in results if r["status"] == "ok"]
    failed = [r for r in results if r["status"] == "err"]
    skipped = [r for r in results if r["status"] == "skip"]
    ok = bool(ran_ok) and not failed and not skipped
    error = first_error if (failed or skipped) else ""

    seconds = round(time.time() - started, 1)
    if sid:
        set_owner(sid, owner)
        patch_meta(sid, {
            "title": ((task.get("name") or "定时任务") + " · "
                      + time.strftime("%m-%d %H:%M", time.localtime(started))),
            "folder": task.get("folder") or "",
            "model": model,
            "workspace": ws,
        })
    _sched_close_run(tid, started, status="ok" if ok else "err", seconds=seconds,
                     error=error[:600], reply=(last_reply or "")[:600], steps=results)
    next_ts = sched_next(task.get("schedule") or {})
    _sched_update(
        tid,
        lastStatus="ok" if ok else "err",
        lastError=error[:600],
        lastRunAt=started,
        lastSession=sid,
        nextRunAt=next_ts if task.get("enabled") else 0,
    )


def sched_run_task(task):
    tid = task.get("id") or ""
    if not tid or tid in SCHED_RUNNING:
        return False
    SCHED_RUNNING.add(tid)
    try:
        _sched_execute(task)
    except Exception as e:          # noqa: BLE001
        _sched_update(tid, lastStatus="err", lastError="执行异常：%s" % e)
    finally:
        SCHED_RUNNING.discard(tid)
    return True


def sched_start():
    threading.Thread(target=_sched_loop, daemon=True).start()


def _sched_loop():
    time.sleep(3)
    while True:
        try:
            now = time.time()
            for t in load_schedules():
                if not t.get("enabled"):
                    continue
                nxt = float(t.get("nextRunAt") or 0)
                if not nxt:
                    _sched_update(t["id"], nextRunAt=sched_next(t.get("schedule") or {}))
                    continue
                if nxt <= now and t["id"] not in SCHED_RUNNING:
                    # 先把下次时间往后推，避免同一分钟重复触发
                    _sched_update(t["id"], nextRunAt=sched_next(t.get("schedule") or {}, now + 60))
                    threading.Thread(target=sched_run_task, args=(dict(t),), daemon=True).start()
        except Exception:
            pass
        time.sleep(SCHED_TICK)


def sched_save(body, user):
    raw = body.get("task") or {}
    name = (raw.get("name") or "").strip()[:40]
    if not name:
        return {"error": "任务名不能为空"}
    steps = []
    raw_steps = raw.get("steps")
    if isinstance(raw_steps, list):
        for s in raw_steps[:20]:
            if not isinstance(s, dict):
                continue
            sk = (s.get("skill") or "").strip()[:80]
            text = (s.get("prompt") or "").strip()
            if not sk and not text:
                continue
            if sk and not skill_by_name(sk):
                return {"error": "技能不存在：%s" % sk}
            steps.append({
                "skill": sk,
                "prompt": text,
                "onError": "continue" if (s.get("onError") == "continue") else "stop",
            })
    if not steps:
        prompt = (raw.get("prompt") or "").strip()
        if not prompt:
            return {"error": "至少写一步提示词"}
        steps = [{"skill": "", "prompt": prompt, "onError": "stop"}]
    prompt = steps[0]["prompt"] or ("技能：%s" % steps[0]["skill"])
    sched_raw = raw.get("schedule") or {}
    kind = sched_raw.get("type")
    if kind not in SCHED_TYPES:
        return {"error": "频率类型不对"}
    if kind == "interval":
        try:
            mins = int(sched_raw.get("minutes") or 60)
        except (TypeError, ValueError):
            mins = 60
        schedule = {"type": "interval", "minutes": max(1, min(60 * 24 * 30, mins))}
    elif kind in ("daily", "weekly"):
        hh, mm = _parse_hm(sched_raw.get("time") or "09:00")
        schedule = {"type": kind, "time": "%02d:%02d" % (hh, mm)}
        if kind == "weekly":
            try:
                wd = int(sched_raw.get("weekday") or 1)
            except (TypeError, ValueError):
                wd = 1
            schedule["weekday"] = max(1, min(7, wd))
    else:
        expr = (sched_raw.get("expr") or "").strip()
        if len(expr.split()) != 5 or not sched_next({"type": "cron", "expr": expr}):
            return {"error": "cron 要写 5 段，例如 0 9 * * *（每天 9 点）"}
        schedule = {"type": "cron", "expr": " ".join(expr.split())}

    enabled = bool(raw.get("enabled", True))
    folder = (raw.get("folder") or "").strip()
    if folder and not find_folder(folder):
        return {"error": "分组不存在：%s" % folder}

    with SCHED_LOCK:
        items = load_schedules()
        tid = (raw.get("id") or "").strip()
        target = None
        for t in items:
            if t.get("id") == tid:
                target = t
                break
        if target is not None and (target.get("owner") or "") != user:
            target = None
        if target is None:
            tid = "t_" + uuid.uuid4().hex[:10]
            target = {"id": tid, "owner": user, "created": time.time(),
                      "lastStatus": "", "lastRunAt": 0, "lastError": "",
                      "lastSession": "", "nextRunAt": 0}
            items.append(target)
        target.update({
            "name": name,
            "prompt": prompt,
            "steps": steps,
            "folder": folder,
            "model": (raw.get("model") or "").strip(),
            "enabled": enabled,
            "schedule": schedule,
        })
        target["nextRunAt"] = sched_next(schedule) if enabled else 0
        save_schedules(items)
    return list_schedules(user)


def sched_delete(body, user):
    tid = (body.get("id") or "").strip()
    with SCHED_LOCK:
        items = load_schedules()
        keep = [t for t in items if not (t.get("id") == tid and (t.get("owner") or "") == user)]
        if len(keep) == len(items):
            return {"error": "任务不存在"}
        save_schedules(keep)
        runs = load_sched_runs()
        runs.pop(tid, None)
        save_sched_runs(runs)
    return list_schedules(user)


def sched_toggle(body, user):
    tid = (body.get("id") or "").strip()
    item = None
    with SCHED_LOCK:
        items = load_schedules()
        for t in items:
            if t.get("id") == tid and (t.get("owner") or "") == user:
                t["enabled"] = not bool(t.get("enabled"))
                t["nextRunAt"] = sched_next(t.get("schedule") or {}) if t["enabled"] else 0
                item = t
                break
        if item is None:
            return {"error": "任务不存在"}
        save_schedules(items)
    return list_schedules(user)


def sched_run_now(body, user):
    tid = (body.get("id") or "").strip()
    for t in load_schedules():
        if t.get("id") == tid and (t.get("owner") or "") == user:
            if tid in SCHED_RUNNING:
                return {"error": "这个任务正在跑，等它结束"}
            threading.Thread(target=sched_run_task, args=(dict(t),), daemon=True).start()
            return {"ok": True}
    return {"error": "任务不存在"}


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


# --------------------------------------------------------------------------- #
# 技能：目录式技能包（SKILL.md + scripts/），兼容老的单文件 .md
#   目录结构参照 GitHub 上的 Agent Skills 约定：
#     skills/<名字>/SKILL.md      —— frontmatter(name/description/keywords) + 正文
#     skills/<名字>/scripts/*.py  —— 可执行脚本，模型用 shell 工具调用
#     skills/<名字>/REFERENCE.md  —— 按需展开的补充资料
# --------------------------------------------------------------------------- #
SKILL_EXTS = {
    ".py": "python", ".js": "node", ".mjs": "node", ".cjs": "node",
    ".sh": "bash", ".ps1": "powershell", ".bat": "cmd", ".cmd": "cmd",
}
SKILL_RUN_TIMEOUT = 120
SKILL_OUT_MAX = 40000
SKILL_FILE_MAX = 300
SKILL_SKIP_DIRS = {".git", "__pycache__", ".github", ".idea", ".vscode",
                   "node_modules", ".venv", ".mypy_cache", ".pytest_cache"}


class SkillError(Exception):
    """技能相关的可预期错误，直接回给界面。"""


def skills_root():
    return Path(read_config()["workspace"]) / "skills"


def _safe_child(base, rel):
    """把 rel 解析到 base 之内，越界就抛错。"""
    base = base.resolve()
    p = (base / str(rel or "").strip().lstrip("/\\")).resolve()
    if p != base and base not in p.parents:
        raise SkillError("路径越界")
    return p


def _skip_rel(rel):
    return any(part in SKILL_SKIP_DIRS for part in Path(rel).parts)


def _walk_files(d):
    out = []
    try:
        for p in sorted(d.rglob("*")):
            if not p.is_file():
                continue
            rel = p.relative_to(d).as_posix()
            if _skip_rel(rel):
                continue
            try:
                size = p.stat().st_size
            except OSError:
                continue
            out.append({"path": rel, "size": size})
            if len(out) >= SKILL_FILE_MAX:
                break
    except OSError:
        pass
    return out


def _first_line(body):
    for line in body.splitlines():
        if line.strip():
            return line.strip().lstrip("#").strip()
    return ""


def _split_kw(front):
    raw = front.get("keywords", "") or front.get("触发词", "") or front.get("tags", "")
    return [w.strip() for w in re.split(r"[,，、;；]", raw) if w.strip()]


def _pick_name(front, path, desc):
    name = (front.get("name") or "").strip()
    if not name:
        name = path.parent.name if path.name.upper() == "SKILL.MD" else path.stem
    if name.lower() in ("skill", "readme", "index", "skills"):
        name = desc[:24].strip() or path.stem
    return name


def build_skill_prompt(body, base, scripts, refs):
    """把 SKILL.md 正文 + 本机可执行资源清单拼成喂给模型的提示词。"""
    body = (body or "").strip()
    if not scripts and not refs:
        return body
    lines = [body, "", "## 本机已有资源（技能自带，可直接使用）", ""]
    if scripts:
        lines.append("技能目录：%s" % base)
        lines.append("")
        lines.append("需要时用 shell 工具执行，先把工作目录切到上面这个目录：")
        lines.append("")
        for s in scripts:
            hint = s.get("usage") or "%s \"%s\"" % (s["lang"], s["path"])
            lines.append("- `%s` → `%s`" % (s["path"], hint))
        lines.append("")
        lines.append("不确定参数就先跑 `--help` 或空参数看用法，别猜。")
    if refs:
        lines.append("")
        lines.append("配套文档（需要时再读）：" + "、".join("`%s`" % r for r in refs))
    return "\n".join(lines)


def _skill_from_dir(d):
    md = d / "SKILL.md"
    try:
        txt = md.read_text("utf-8", errors="replace")
    except OSError:
        return None
    front, body = _parse_front(txt)
    desc = (front.get("description") or "").strip() or _first_line(body)
    files = _walk_files(d)
    scripts = []
    for f in files:
        lang = SKILL_EXTS.get(Path(f["path"]).suffix.lower())
        if not lang:
            continue
        parts = Path(f["path"]).parts
        lib = (parts[-1] == "__init__.py" or parts[-1].startswith("_")
               or "helpers" in parts or "validators" in parts or "lib" in parts)
        if lib:
            # 带 __main__ 的再放出来，helper 里偶尔也有能单独跑的
            try:
                head = (d / f["path"]).read_text("utf-8", errors="replace")[:6000]
                lib = "__main__" not in head
            except OSError:
                pass
        scripts.append({"path": f["path"], "lang": lang, "size": f["size"],
                        "runnable": not lib})
    scripts.sort(key=lambda x: (len(Path(x["path"]).parts), x["path"]))
    refs = [f["path"] for f in files
            if f["path"].lower().endswith(".md") and f["path"].lower() != "skill.md"]
    name = _pick_name(front, md, desc)
    entries = [s for s in scripts if s["runnable"]][:10]
    has_req = any(f["path"].lower() in ("requirements.txt", "scripts/requirements.txt") for f in files)
    return {
        "name": name,
        "kind": "dir",
        "file": "skills/%s/SKILL.md" % d.name,
        "dir": "skills/%s" % d.name,
        "abs": str(d),
        "desc": desc[:120],
        "chars": len(txt),
        "keywords": _split_kw(front),
        "license": (front.get("license") or "").strip(),
        "allowed": (front.get("allowed-tools") or front.get("allowed_tools") or "").strip(),
        "content": body.strip()[:20000],
        "prompt": build_skill_prompt(body, str(d), entries, refs)[:24000],
        "files": files,
        "scripts": scripts,
        "entries": len(entries),
        "requirements": has_req,
        "refs": refs,
    }


def _skill_from_file(p):
    try:
        txt = p.read_text("utf-8", errors="replace")
    except OSError:
        return None
    front, body = _parse_front(txt)
    desc = (front.get("description") or "").strip() or _first_line(body)
    return {
        "name": _pick_name(front, p, desc),
        "kind": "file",
        "file": "skills/%s" % p.name,
        "dir": "",
        "abs": str(p),
        "desc": desc[:120],
        "chars": len(txt),
        "keywords": _split_kw(front),
        "license": "",
        "allowed": "",
        "content": body.strip()[:20000],
        "prompt": body.strip()[:20000],
        "files": [{"path": p.name, "size": p.stat().st_size}],
        "scripts": [],
        "entries": 0,
        "requirements": False,
        "refs": [],
    }


def list_skills():
    """扫工作区 skills/：目录式技能包优先，单文件 .md 兼容保留。"""
    d = skills_root()
    out = []
    if not d.is_dir():
        return out
    try:
        entries = sorted(d.iterdir(), key=lambda x: (not x.is_dir(), x.name.lower()))
    except OSError:
        return out
    for p in entries:
        if p.is_dir():
            if _skip_rel(p.name):
                continue
            sk = _skill_from_dir(p) if (p / "SKILL.md").is_file() else None
            if sk:
                out.append(sk)
        elif p.suffix.lower() == ".md":
            sk = _skill_from_file(p)
            if sk:
                out.append(sk)
    # 同名时以目录式技能包为准，老的散装 .md 不再重复出现
    dirs = {s["name"] for s in out if s["kind"] == "dir"}
    return [s for s in out if s["kind"] == "dir" or s["name"] not in dirs]


def _find_skill(name):
    for sk in list_skills():
        if sk["name"] == name or Path(sk["dir"] or sk["file"]).name == name:
            return sk
    return None


# ---------- 安装 ---------- #
def _fetch(url, timeout=90):
    req = Request(url, headers={"User-Agent": "agent-mini-ui"})
    with urlopen(req, timeout=timeout) as r:
        return r.read()


def parse_github_source(src):
    """支持 https://github.com/o/r[/tree/ref/path] 与 o/r[/path][@ref]。"""
    s = (src or "").strip()
    if not s:
        raise SkillError("请填写 GitHub 地址")
    ref, path = "", ""
    m = re.match(r"^(?:https?://)?(?:www\.)?github\.com/([^/\s]+)/([^/\s#?]+)"
                 r"(?:/(?:tree|blob)/([^/\s]+)(?:/([^\s#?]+))?)?", s)
    if m:
        owner, repo, ref, path = m.group(1), m.group(2), m.group(3) or "", m.group(4) or ""
    else:
        body = s
        if "@" in body.rsplit("/", 1)[-1]:
            body, ref = body.rsplit("@", 1)
        parts = [x for x in body.split("/") if x]
        if len(parts) < 2:
            raise SkillError("格式应为 owner/repo 或 GitHub 链接")
        owner, repo, path = parts[0], parts[1], "/".join(parts[2:])
    if repo.lower().endswith(".git"):
        repo = repo[:-4]
    return owner, repo, ref.strip(), path.strip("/")


def _repo_zip(owner, repo, ref):
    urls = []
    if ref:
        urls = ["https://codeload.github.com/%s/%s/zip/refs/heads/%s" % (owner, repo, ref),
                "https://codeload.github.com/%s/%s/zip/refs/tags/%s" % (owner, repo, ref),
                "https://codeload.github.com/%s/%s/zip/%s" % (owner, repo, ref)]
    else:
        urls = ["https://codeload.github.com/%s/%s/zip/refs/heads/main" % (owner, repo),
                "https://codeload.github.com/%s/%s/zip/refs/heads/master" % (owner, repo)]
    last = None
    for u in urls:
        try:
            return _fetch(u)
        except Exception as e:          # noqa: BLE001
            last = e
    raise SkillError("下载失败：%s" % last)


def _extract_zip(data, dest):
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except Exception as e:              # noqa: BLE001
        raise SkillError("不是有效的 zip：%s" % e)
    total = 0
    with zf:
        for info in zf.infolist():
            name = info.filename
            if name.startswith("/") or ".." in Path(name).parts:
                continue
            total += info.file_size
            if total > 300 * 1024 * 1024:
                raise SkillError("压缩包太大了")
            zf.extract(info, dest)


def _install_tree(src, name_hint=""):
    root = skills_root()
    root.mkdir(parents=True, exist_ok=True)
    slug = re.sub(r"[^\w\u4e00-\u9fa5.-]+", "-", (name_hint or src.name).strip()).strip("-.") or "skill"
    dest = root / slug
    i = 2
    while dest.exists():
        dest = root / ("%s-%d" % (slug, i))
        i += 1
    shutil.copytree(src, dest, ignore=shutil.ignore_patterns(*SKILL_SKIP_DIRS, "*.pyc"))
    return dest


def install_skill_zip(data, path_hint="", name_hint=""):
    tmp = Path(tempfile.mkdtemp(prefix="amskill_"))
    try:
        _extract_zip(data, tmp)
        subs = [p for p in tmp.iterdir() if p.is_dir()]
        base = subs[0] if len(subs) == 1 else tmp
        if path_hint:
            cand = base / path_hint
            if not cand.is_dir():
                cand = tmp / path_hint
            if not cand.is_dir():
                raise SkillError("压缩包里没有这个路径：%s" % path_hint)
            base = cand
        if (base / "SKILL.md").is_file():
            src = base
        else:
            found = sorted({p.parent for p in base.rglob("SKILL.md")})
            if not found:
                raise SkillError("没找到 SKILL.md，不像标准技能包")
            if len(found) > 1:
                rels = [f.relative_to(base).as_posix() for f in found][:15]
                raise SkillError("包含多个技能，请指定路径其一：" + "、".join(rels))
            src = found[0]
        return _install_tree(src, name_hint or src.name)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def install_skill_github(src, path_hint="", ref="", name_hint=""):
    owner, repo, ref2, path2 = parse_github_source(src)
    data = _repo_zip(owner, repo, ref or ref2)
    return install_skill_zip(data, path_hint or path2, name_hint)


def install_skill_local(raw):
    p = Path(str(raw or "").strip().strip('"'))
    if not p.exists():
        raise SkillError("路径不存在：%s" % p)
    if p.is_file() and p.suffix.lower() == ".md":
        root = skills_root()
        root.mkdir(parents=True, exist_ok=True)
        dest = root / p.name
        shutil.copy2(p, dest)
        return dest
    if not p.is_dir():
        raise SkillError("请给技能目录或 .md 文件")
    src = p
    if not (src / "SKILL.md").is_file():
        found = sorted({x.parent for x in src.rglob("SKILL.md")})
        if len(found) != 1:
            raise SkillError("目录里没有唯一的 SKILL.md")
        src = found[0]
    return _install_tree(src, src.name)


def remove_skill(name):
    sk = _find_skill(name)
    if not sk:
        raise SkillError("找不到技能：%s" % name)
    root = skills_root().resolve()
    target = Path(sk["abs"])
    if target.resolve() == root or root not in target.resolve().parents:
        raise SkillError("只能删除 skills 目录下的技能")
    if sk["kind"] == "dir":
        shutil.rmtree(target, ignore_errors=True)
    else:
        target.unlink()
    return sk["name"]


def read_skill_file(name, rel):
    sk = _find_skill(name)
    if not sk or sk["kind"] != "dir":
        raise SkillError("找不到技能")
    base = Path(sk["abs"])
    f = _safe_child(base, rel)
    if not f.is_file():
        raise SkillError("文件不存在")
    if f.stat().st_size > 300 * 1024:
        raise SkillError("文件太大，不在界面里预览")
    try:
        txt = f.read_text("utf-8", errors="replace")
    except OSError as e:
        raise SkillError("读取失败：%s" % e)
    return {"name": sk["name"], "path": rel, "text": txt}


def _skill_cmd(lang, script_path, args):
    if lang == "python":
        exe = sys.executable
        return [exe, str(script_path)] + args
    if lang == "node":
        return [shutil.which("node") or "node", str(script_path)] + args
    if lang == "bash":
        return [shutil.which("bash") or "bash", str(script_path)] + args
    if lang == "powershell":
        return ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
                "-File", str(script_path)] + args
    if lang == "cmd":
        return ["cmd", "/c", str(script_path)] + args
    raise SkillError("不认识的脚本类型")


def run_skill_script(name, script, args="", timeout=None):
    sk = _find_skill(name)
    if not sk:
        raise SkillError("找不到技能：%s" % name)
    if sk["kind"] != "dir":
        raise SkillError("这个技能只有说明文字，没有脚本")
    base = Path(sk["abs"])
    f = _safe_child(base, script)
    if not f.is_file():
        raise SkillError("脚本不存在：%s" % script)
    lang = SKILL_EXTS.get(f.suffix.lower())
    if not lang:
        raise SkillError("不支持这种脚本：%s" % f.suffix)
    extra = shlex.split(args or "", posix=False)
    cmd = _skill_cmd(lang, f, extra)
    tmo = max(5, min(int(timeout or SKILL_RUN_TIMEOUT), 600))
    env = os.environ.copy()
    env.pop("PYTHONNOUSERSITE", None)
    env.pop("PYTHONPATH", None)
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    t0 = time.time()
    try:
        p = subprocess.run(cmd, cwd=str(base), env=env, capture_output=True,
                           text=True, encoding="utf-8", errors="replace", timeout=tmo)
    except subprocess.TimeoutExpired:
        raise SkillError("执行超时（%d 秒）" % tmo)
    except Exception as e:              # noqa: BLE001
        raise SkillError("启动失败：%s" % e)
    return {
        "ok": p.returncode == 0,
        "code": p.returncode,
        "out": (p.stdout or "")[-SKILL_OUT_MAX:],
        "err": (p.stderr or "")[-8000:],
        "ms": int((time.time() - t0) * 1000),
        "cmd": " ".join(cmd),
    }


def list_models():
    cfg = read_config()
    base = (cfg["baseUrl"] or "").rstrip("/")
    names, err = [], None
    if base:
        try:
            with urlopen(base + "/api/tags", timeout=3) as r:
                data = json.loads(r.read().decode("utf-8"))
            names = [m.get("name") for m in data.get("models", []) if m.get("name")]
            names.sort()
        except URLError as e:
            err = f"连不上 {base}：{e.reason}"
        except Exception as e:
            err = str(e)
    return names, err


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
        if p == "/v1/models":
            return self._json({"object": "list", "data": [
                {"id": DS_MODEL, "object": "model", "owned_by": "deepseek-web"}]})
        if p in ("/", "/index.html"):
            return self._file(APP_DIR / "index.html", "text/html; charset=utf-8")
        if p in ("/favicon.ico", "/icon.ico"):
            return self._file(APP_DIR / "agentmini.ico", "image/x-icon")
        if p in ("/apple-touch-icon.png", "/apple-touch-icon-precomposed.png"):
            return self._file(APP_DIR / "apple-touch-icon.png", "image/png")
        if p == "/api/ping":
            return self._json({"app": "agentmini", "auth": True})
        if p == "/api/auth-config":
            allow = self._client_is_local() or read_config()["allowRemoteRegister"]
            return self._json({"allow_register": bool(allow)})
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
        if p == "/api/ds-token":
            u = self._need_auth()
            if not u:
                return
            try:
                import dsweb
                tok = dsweb.load_token()
                return self._json({"set": bool(tok), "mask": dsweb.mask_token(tok)})
            except Exception as e:
                return self._json({"set": False, "mask": "", "error": str(e)})
        if p.startswith("/api/session/"):
            u = self._need_auth()
            if not u:
                return
            sid = p.rsplit("/", 1)[-1]
            if not can_see(sid, u):
                return self._json({"error": "无权访问这个对话"}, 403)
            return self._json(read_session(sid))
        if p == "/api/skill/file":
            u = self._need_auth()
            if not u:
                return
            from urllib.parse import parse_qs
            qs = parse_qs(urlparse(self.path).query)
            try:
                return self._json(read_skill_file((qs.get("name") or [""])[0],
                                                  (qs.get("path") or [""])[0]))
            except SkillError as e:
                return self._json({"error": str(e)}, 400)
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
            "folders": folder_names(),
            "folderMeta": folder_meta_map(),
            "exe": agent_mini_exe(),
            "python": sys.version.split()[0],
        })

    # ---------- 注册 / 登录 / 登出 ----------
    def _client_is_local(self):
        """请求是否真的来自本机：来源 IP 必须是回环，且 Host 必须是 127.0.0.1/localhost。

        只判 IP 不够——内网穿透/反向代理（花生壳、路由器端口映射）都是从
        127.0.0.1 转发进来的，必须再核对 Host 才能区分"本机打开"和"手机打开"。
        """
        try:
            ip = (self.client_address[0] or "").strip()
        except Exception:
            return False
        if not (ip in ("127.0.0.1", "::1", "localhost") or ip.startswith("::ffff:127.")):
            return False
        host = (self.headers.get("Host") or "").strip().lower()
        hostname = host.rsplit(":", 1)[0] if ":" in host and not host.endswith("]") else host
        return hostname in ("127.0.0.1", "localhost", "[::1]")

    def register(self, body):
        if not self._client_is_local() and not read_config()["allowRemoteRegister"]:
            return self._json(
                {"error": "注册已关闭：请在这台电脑上打开 http://127.0.0.1:8765 注册新账号"}, 403)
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
    def ds_proxy(self, body):
        """把 agent-mini 的 OpenAI 请求转给 DeepSeek 网页账号，只回文本。"""
        import dsweb
        msgs = body.get("messages") or []
        prompt = ""
        imgs = []
        for m in msgs:
            if (m.get("role") or "") != "user":
                continue
            c = m.get("content")
            if isinstance(c, str):
                prompt = c or prompt
                continue
            if not isinstance(c, list):
                continue
            texts = []
            for part in c:
                if not isinstance(part, dict):
                    continue
                ptype = part.get("type")
                if ptype in ("image_url", "input_image"):
                    u = part.get("image_url")
                    url = u.get("url") if isinstance(u, dict) else (u or part.get("image"))
                    p = img_to_temp(url)
                    if p:
                        imgs.append(p)
                else:
                    texts.append(part.get("text") or "")
            if any(texts):
                prompt = " ".join(t for t in texts if t)
        if not prompt.strip():
            return self._json({"error": "空消息"}, 400)
        try:
            answer = dsweb.ask(prompt, timeout=180, images=imgs[:3])
        except Exception as e:                                  # noqa: BLE001
            answer = "（DeepSeek 网页账号出错：%s）" % e

        created = int(time.time())
        base = {"id": "ds-web-%d" % created, "object": "chat.completion.chunk",
                "created": created, "model": DS_MODEL}
        if not body.get("stream"):
            payload = {"id": base["id"], "object": "chat.completion", "created": created,
                       "model": DS_MODEL,
                       "choices": [{"index": 0, "finish_reason": "stop",
                                    "message": {"role": "assistant", "content": answer}}],
                       "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}}
            return self._json(payload)

        chunks = [
            dict(base, choices=[{"index": 0, "delta": {"role": "assistant", "content": answer},
                                 "finish_reason": None}]),
            dict(base, choices=[{"index": 0, "delta": {}, "finish_reason": "stop"}]),
        ]
        raw = "".join("data: %s\n\n" % json.dumps(c, ensure_ascii=False) for c in chunks)
        raw += "data: [DONE]\n\n"
        data = raw.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        try:
            self.wfile.write(data)
        except Exception:
            pass

    def do_POST(self):
        p = self.path.split("?")[0]
        if p == "/api/login":
            return self.login(self._body())
        if p == "/api/register":
            return self.register(self._body())
        if p == "/api/logout":
            return self.logout()
        # 本机 agent-mini 通过 provider=local 调这里，底下是 DeepSeek 网页账号
        if p == "/v1/chat/completions":
            return self.ds_proxy(self._body())

        user = self._need_auth()
        if not user:
            return
        # 上传是原始字节流，必须自己读完 body，不能走统一的 JSON 解析
        if p == "/api/upload":
            return self.upload(user)
        if p == "/api/skills/zip":
            return self.skill_zip()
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

        if p == "/api/ds-token":
            u = self._need_auth()
            if not u:
                return
            tok = (body.get("token") or "").strip()
            try:
                import dsweb
                tok = dsweb.clean_token(tok)
                if tok and len(tok) < 40:
                    return self._json({"error": "这段不像 userToken（太短），复制 value 那一整串 eyJ…"}, 400)
                saved = dsweb.save_token(tok)
                return self._json({"ok": True, "set": bool(saved),
                                   "mask": dsweb.mask_token(saved)})
            except Exception as e:
                return self._json({"error": "保存失败：%s" % e}, 500)

        if p == "/api/ds-test":
            u = self._need_auth()
            if not u:
                return
            q = (body.get("query") or "").strip() or "今天有什么新闻"
            t0 = time.time()
            try:
                import dsweb
                tok = dsweb.clean_token(body.get("token") or "") or dsweb.load_token()
                if not tok:
                    return self._json({"ok": False, "error": "还没填 userToken"}, 400)
                if body.get("token"):
                    dsweb.save_token(tok)
                res, ans = dsweb.search(q, token=tok, timeout=60, limit=8)
                return self._json({"ok": True, "elapsed": round(time.time() - t0, 1),
                                   "results": res, "answer": ans[:600]})
            except Exception as e:
                return self._json({"ok": False,
                                   "elapsed": round(time.time() - t0, 1),
                                   "error": str(e)})

        if p == "/api/skills":
            return self._json(list_skills())

        if p == "/api/skills/install":
            try:
                local = (body.get("local") or "").strip()
                if local:
                    dest = install_skill_local(local)
                else:
                    dest = install_skill_github(body.get("source") or "",
                                                body.get("path") or "",
                                                body.get("ref") or "",
                                                body.get("name") or "")
            except SkillError as e:
                return self._json({"error": str(e)}, 400)
            except Exception as e:       # noqa: BLE001
                return self._json({"error": "安装失败：%s" % e}, 500)
            return self._json({"ok": True, "installed": dest.name, "skills": list_skills()})

        if p == "/api/skills/run":
            try:
                res = run_skill_script(body.get("name") or "", body.get("script") or "",
                                       body.get("args") or "", body.get("timeout"))
            except SkillError as e:
                return self._json({"error": str(e)}, 400)
            except Exception as e:       # noqa: BLE001
                return self._json({"error": "执行失败：%s" % e}, 500)
            return self._json(res)

        if p == "/api/skills/remove":
            try:
                gone = remove_skill(body.get("name") or "")
            except SkillError as e:
                return self._json({"error": str(e)}, 400)
            return self._json({"ok": True, "removed": gone, "skills": list_skills()})

        if p == "/api/folders":
            return self._json(folder_op(body))

        if p == "/api/sched":
            return self._json(list_schedules(user))
        if p == "/api/sched/save":
            return self._json(sched_save(body, user))
        if p == "/api/sched/delete":
            return self._json(sched_delete(body, user))
        if p == "/api/sched/toggle":
            return self._json(sched_toggle(body, user))
        if p == "/api/sched/run":
            return self._json(sched_run_now(body, user))

        if p == "/api/project":
            return self._json(project_op(body))

        if p == "/api/tree":
            files, truncated = list_tree(str(body.get("workspace") or "").strip())
            return self._json({"files": files, "truncated": truncated})

        if p == "/api/pick-folder":
            return self._json(pick_folder_dialog())

        if p == "/api/pick-files":
            return self._json(pick_files_dialog())

        if p == "/api/screenshot":
            return self._json(capture_screen(user))

        if p == "/api/snip":
            return self._json(snip_region(user))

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

    # ---------- 技能包 zip 上传：直接解到 skills/ 下 ----------
    def skill_zip(self):
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0:
            return self._json({"error": "空文件"}, 400)
        if length > UPLOAD_MAX:
            return self._json({"error": "zip 不能超过 100 MB"}, 413)
        buf = bytearray()
        while len(buf) < length:
            chunk = self.rfile.read(min(65536, length - len(buf)))
            if not chunk:
                break
            buf.extend(chunk)
        path_hint = unquote(self.headers.get("X-Path") or "")
        name_hint = unquote(self.headers.get("X-Name") or "")
        try:
            dest = install_skill_zip(bytes(buf), path_hint, name_hint)
        except SkillError as e:
            return self._json({"error": str(e)}, 400)
        except Exception as e:           # noqa: BLE001
            return self._json({"error": "安装失败：%s" % e}, 500)
        return self._json({"ok": True, "installed": dest.name, "skills": list_skills()})

    # ---------- 核心：跑一轮对话 ----------
    def chat(self, body, user):
        message = (body.get("message") or "").strip()
        sid = (body.get("sessionId") or "").strip()
        model = (body.get("model") or "").strip()
        workspace = (body.get("workspace") or "").strip()
        auto_approve = bool(body.get("autoApprove", True))
        folder = (body.get("folder") or "").strip()
        if not folder and sid:
            folder = str((load_meta().get(sid) or {}).get("folder") or "")

        cfg = read_config()
        proj = find_folder(folder) if folder else None
        memory_file = None
        sandbox = ""
        if proj:
            workspace = proj.get("workspace") or workspace
            model = model or proj.get("model") or ""
            sandbox = proj.get("sandbox") or ""
            memory_file = str(folder_memory_file(proj["name"]))
        model = model or cfg["model"]
        workspace = workspace or cfg["workspace"]
        exe = agent_mini_exe()

        if not message:
            return self._json({"error": "消息为空"}, 400)
        message = expand_at_refs(message, workspace,
                                 allow_abs=self._client_is_local())
        # 图片：默认先用本地视觉模型转成文字；勾了「原图」或说了「看原图」时，
        # 直接把图片 base64 塞进消息（agent_mini 的 --image，要求模型自己有 vision）。
        vision_note, vision_imgs, vision_model, raw_imgs = "", [], "", []
        vision_src = ""
        try:
            import vision as _vision
            vision_model = _vision.MODEL
            _paths = _vision.find_images(message, workspace)
            if _paths:
                _raw = bool(body.get("visionRaw")) or _vision.wants_raw(message)
                if _raw and _vision.supports_vision(model):
                    raw_imgs = _paths
                elif _raw and ds_ready():
                    # 模型自己没视觉能力，但配了 DeepSeek 网页账号：让它真看图
                    vision_note, vision_imgs = ds_describe(_paths)
                    vision_src = "ds" if vision_imgs else ""
                if not raw_imgs and not vision_imgs:
                    vision_note, vision_imgs = _vision.describe_all(message, workspace, model=_vision.MODEL)
        except Exception:
            vision_note, vision_imgs, raw_imgs, vision_src = "", [], [], ""
        # 自动联网：用户问的是"最新/今天/价格"这类，先抓一次再交给模型。
        web_source, web_hits = "", []
        if body.get("webAuto", True):
            try:
                from websearch import needs_web, search, build_query
                if needs_web(message):
                    ds_token = ""
                    try:
                        import dsweb
                        ds_token = dsweb.load_token()
                    except Exception:
                        ds_token = ""
                    web_source, web_hits = search(build_query(message), limit=5,
                                                  timeout=8, token=ds_token)
            except Exception:
                web_source, web_hits = "", []
        prompt = message
        if vision_note:
            prompt = vision_note + "\n\n" + prompt
        if web_hits:
            from websearch import format_block
            prompt = format_block(web_source, web_hits) + "\n\n" + prompt
        if not exe:
            return self._json({"error": "找不到 agent-mini 可执行文件"}, 500)
        if sid and not can_see(sid, user):
            return self._json({"error": "无权访问这个对话"}, 403)

        provider = cfg["provider"]
        if model == DS_MODEL:
            # 已从模型下拉里拿掉；老会话里残留的选择回落到默认模型
            fallback = (cfg.get("model") or "").strip()
            model = fallback if fallback and fallback != DS_MODEL else "qwen3.5:9b"

        run_id = uuid.uuid4().hex[:12]
        report = REPORT_DIR / f"{run_id}.json"
        cmd = [exe, "chat", "-m", prompt]
        if sid:
            cmd += ["-s", sid]
        cmd += ["--provider", provider, "--model", model]
        if workspace:
            cmd += ["--workspace", workspace]
        if auto_approve:
            cmd += ["-y"]
        if sandbox:
            cmd += ["--sandbox", sandbox]
        if memory_file:
            cmd += ["--memory", memory_file]
        cmd += ["--report", str(report)]
        for _p in raw_imgs:
            cmd += ["--image", str(_p)]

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
        if raw_imgs:
            emit({"type": "log", "kind": "text", "name": "",
                  "text": "🖼 原图直送 · %s · %d 张" % (model, len(raw_imgs))})
        elif vision_imgs:
            emit({"type": "log", "kind": "text", "name": "",
                  "text": "🖼 已识图 · %s · %d 张"
                          % ("DeepSeek 网页账号" if vision_src == "ds" else vision_model,
                             len(vision_imgs))})
        if web_hits:
            emit({"type": "log", "kind": "text", "name": "",
                  "text": "🌐 已联网 · %s · %d 条" % (web_source or "未知源", len(web_hits))})
        else:
            emit({"type": "log", "kind": "text", "name": "",
                  "text": "📴 未联网"})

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
    global PORT
    PORT = port
    srv = ThreadingHTTPServer((host, port), Handler)
    srv.daemon_threads = True
    try:
        from webpatch import ensure as ensure_web_patch
        wpath, wstat = ensure_web_patch()
        print("  联网补丁：%s%s" % (wstat, ("（%s）" % wpath) if wpath else ""))
    except Exception as e:      # noqa: BLE001
        print("  联网补丁：检查失败 %s" % e)
    try:
        from shpatch import ensure as ensure_sh_patch
        spath, sstat = ensure_sh_patch()
        print("  shell补丁：%s%s" % (sstat, ("（%s）" % spath) if spath else ""))
    except Exception as e:      # noqa: BLE001
        print("  shell补丁：检查失败 %s" % e)
    try:
        from imgpatch import ensure as ensure_img_patch
        ipath, istat = ensure_img_patch()
        print("  图片补丁：%s%s" % (istat, ("（%s）" % ipath) if ipath else ""))
    except Exception as e:      # noqa: BLE001
        print("  图片补丁：检查失败 %s" % e)
    try:
        sched_start()
    except Exception:
        pass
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