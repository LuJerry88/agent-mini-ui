"""给已安装的 agent_mini/tools.py 打「Windows 中文输出 + PowerShell 命令」补丁。

两个毛病，都在 Windows 上：
  1. 子进程输出按 UTF-8 硬解，cmd.exe 吐的是 GBK，中文全成乱码。
  2. shell 工具走 cmd.exe，模型写 Get-ChildItem / Test-Path 这类 PowerShell
     命令会直接 "不是内部或外部命令"（exit 255）。

补丁只做两件事：输出先试 UTF-8 再试 GBK；PowerShell 风格的命令改交给
powershell.exe 跑（并把输出编码设成 UTF-8）。重装 agent-mini 后由
server.py 启动时再补一次。

用法：
    python shpatch.py            # 自动找 agent_mini/tools.py 并打补丁
    python shpatch.py --check    # 只看状态
"""

from __future__ import annotations

import glob
import os
import sys

MARK = "def _shpatch_dec("

CANDIDATES = (
    os.path.expandvars(r"%LOCALAPPDATA%\Packages\PythonSoftwareFoundation.Python.3.13_*\LocalCache\local-packages\Python313\site-packages\agent_mini\tools.py"),
    os.path.expandvars(r"%LOCALAPPDATA%\Packages\PythonSoftwareFoundation.Python.3.1*\LocalCache\local-packages\Python3*\site-packages\agent_mini\tools.py"),
    os.path.expandvars(r"%APPDATA%\Python\Python3*\site-packages\agent_mini\tools.py"),
    r"C:\Py310\Lib\site-packages\agent_mini\tools.py",
)

HELPERS = '''def _shpatch_dec(raw: bytes) -> str:
    """Windows 中文输出：先 UTF-8，再 GBK（cp936），都不行才替换。"""
    for enc in ("utf-8", "gbk"):
        try:
            return raw.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode("utf-8", errors="replace")


# 典型的 PowerShell 动词：cmd.exe 认不出这些
_SH_PS_VERB = re.compile(
    r"^\\s*(get|set|new|remove|test|start|stop|select|where|foreach|write|read|"
    r"copy|move|rename|invoke|out|import|export|add|clear|sort|measure|compare|"
    r"resolve|convertto|convertfrom|enable|disable|install|uninstall|update|"
    r"push|pop|join|split|group|format|measure|update)-[a-z]+\\b",
    re.IGNORECASE,
)


def _shpatch_is_ps(command: str) -> bool:
    """这条命令像是 PowerShell 写的吗？"""
    if _SH_PS_VERB.match(command):
        return True
    return "$env:" in command or "-LiteralPath" in command


def _shpatch_wrap(command: str):
    """Windows 上把 PowerShell 命令交给 powershell.exe，输出统一成 UTF-8。"""
    if os.name != "nt" or not _shpatch_is_ps(command):
        return command
    return [
        "powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command",
        "[Console]::OutputEncoding=[System.Text.Encoding]::UTF8; " + command,
    ]


'''

ANCHOR_HELPERS = "@dataclass(frozen=True)\nclass Tool:"
ANCHOR_DECODE = '        parts = [s.decode(errors="replace").rstrip("\\n") for s in (stdout, stderr) if s]'
NEW_DECODE = '        parts = [_shpatch_dec(s).rstrip("\\n") for s in (stdout, stderr) if s]'
ANCHOR_RUN = ("        done = await run_process(command, cwd=str(self.workspace), "
              "timeout=self._shell_timeout, env=self._shell_env)")
NEW_RUN = ("        done = await run_process(_shpatch_wrap(command), cwd=str(self.workspace), "
           "timeout=self._shell_timeout, env=self._shell_env)")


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
    if ANCHOR_DECODE in src and ANCHOR_RUN in src and ANCHOR_HELPERS in src:
        return "未打补丁"
    return "版本不匹配，跳过"


def apply(path: str) -> str:
    with open(path, encoding="utf-8") as f:
        src = f.read()
    if MARK in src:
        return "已打补丁"
    if ANCHOR_DECODE not in src or ANCHOR_RUN not in src or ANCHOR_HELPERS not in src:
        return "版本不匹配，跳过"
    backup = path + ".orig"
    if not os.path.exists(backup):
        with open(backup, "w", encoding="utf-8") as f:
            f.write(src)

    src = src.replace(ANCHOR_HELPERS, HELPERS + ANCHOR_HELPERS, 1)
    src = src.replace(ANCHOR_DECODE, NEW_DECODE, 1)
    src = src.replace(ANCHOR_RUN, NEW_RUN, 1)

    if MARK not in src:
        return "打补丁失败"
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(src)
    try:
        compile(src, path, "exec")
    except SyntaxError as e:
        os.remove(tmp)
        return "补丁语法有误，已放弃：%s" % e
    os.replace(tmp, path)
    return "已打补丁"


def ensure() -> tuple[str | None, str]:
    path = find_target()
    if not path:
        return None, "没找到 agent_mini/tools.py"
    return path, apply(path)


if __name__ == "__main__":
    target = find_target()
    if not target:
        print("没找到 agent_mini/tools.py")
        raise SystemExit(1)
    print(target, "→", status(target) if "--check" in sys.argv else apply(target))