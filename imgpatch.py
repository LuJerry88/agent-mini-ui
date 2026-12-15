"""给已安装的 agent_mini 打「--image 真发原图」补丁。

agent-mini 原本只发纯文本消息，图片永远不会进模型。Ollama 的 chat 接口其实
支持在消息里带 `images: [base64]`（providers/ollama.py 的 to_ollama 会原样透
传多余字段），缺的只是把图塞进去的手。

这个补丁做三件事：
  1. `agent-mini chat` 增加 `--image PATH`（可重复），把图片编码成 base64；
  2. 该轮的第一条 user 消息带上 `images` 字段，视觉模型（gemma4 / qwen3.5 /
     minicpm-v）就能直接看图，不用再转成文字；
  3. 只对 ollama provider 生效；会话落盘时不含 base64，不会把历史撑爆。

重装 agent-mini 后由 server.py 启动时自动再补一次。

用法：
    python imgpatch.py            # 打补丁
    python imgpatch.py --check    # 只看状态
"""

from __future__ import annotations

import glob
import os
import sys

MARK = "def _attach_images("

CANDIDATES = (
    os.path.expandvars(r"%LOCALAPPDATA%\Packages\PythonSoftwareFoundation.Python.3.13_*\LocalCache\local-packages\Python313\site-packages\agent_mini"),
    os.path.expandvars(r"%LOCALAPPDATA%\Packages\PythonSoftwareFoundation.Python.3.1*\LocalCache\local-packages\Python3*\site-packages\agent_mini"),
    os.path.expandvars(r"%APPDATA%\Python\Python3*\site-packages\agent_mini"),
    r"C:\Py310\Lib\site-packages\agent_mini",
)

# ---------- cli.py ----------

CLI_OPT_OLD = '''@click.option("-v", "--verbose", is_flag=True, help="Show debug logs.")
def chat(message, session, workspace, provider_name, model, yes, no_stream, show_thinking, no_markdown,
         report_path, memory_path, sandbox_level, verbose):'''

CLI_OPT_NEW = '''@click.option("--image", "images", multiple=True,
              help="Attach an image file to this turn (repeatable). Vision models only.")
@click.option("-v", "--verbose", is_flag=True, help="Show debug logs.")
def chat(message, session, workspace, provider_name, model, yes, no_stream, show_thinking, no_markdown,
         report_path, memory_path, sandbox_level, verbose, images):'''

CLI_CALL_OLD = '''        code = asyncio.run(_chat(config, message, no_markdown, session, stream, thinking, report_path,
                                 memory_path))'''

CLI_CALL_NEW = '''        code = asyncio.run(_chat(config, message, no_markdown, session, stream, thinking, report_path,
                                 memory_path, images))'''

CLI_SIG_OLD = '''async def _chat(config: dict, message: str | None, plain: bool, session_id: str | None,
                stream: bool = False, show_thinking: bool = False, report_path: str | None = None,
                memory_path: str | None = None) -> int:
    from .loop import ToolEvent

    agent = _build_agent(config, memory_path)'''

CLI_SIG_NEW = '''async def _chat(config: dict, message: str | None, plain: bool, session_id: str | None,
                stream: bool = False, show_thinking: bool = False, report_path: str | None = None,
                memory_path: str | None = None, images: tuple[str, ...] = ()) -> int:
    from .loop import ToolEvent

    agent = _build_agent(config, memory_path)
    if images and agent.provider.name == "ollama":
        agent._images = [p for p in images if os.path.isfile(p)]'''

# ---------- loop.py ----------

LOOP_HELPER = '''def _attach_images(paths) -> list[str]:
    """--image 给的路径 → Ollama 认的 base64 列表。读不了就跳过。"""
    import base64
    import os

    out = []
    for path in paths or []:
        try:
            with open(os.path.expanduser(str(path)), "rb") as fh:
                out.append(base64.b64encode(fh.read()).decode())
        except OSError:
            continue
    return out


'''

LOOP_ANCHOR = "class AgentLoop:"

LOOP_MSG_OLD = '''        turn = _Turn(
            user_message=user_message,
            conversation=conversation,
            messages=[{"role": "system", "content": system}, *conversation, {"role": "user", "content": user_message}],
            tool_defs=self.tools.definitions(),
        )'''

LOOP_MSG_NEW = '''        user_msg = {"role": "user", "content": user_message}
        images = _attach_images(getattr(self, "_images", None))
        if images:
            user_msg["images"] = images
            self._images = None  # 只随这一轮发一次，后面几轮不再重复塞图
        turn = _Turn(
            user_message=user_message,
            conversation=conversation,
            messages=[{"role": "system", "content": system}, *conversation, user_msg],
            tool_defs=self.tools.definitions(),
        )'''


def find_dir() -> str | None:
    for pattern in CANDIDATES:
        for path in glob.glob(pattern):
            if os.path.isfile(os.path.join(path, "cli.py")) and os.path.isfile(os.path.join(path, "loop.py")):
                return path
    return None


def status(base: str) -> str:
    with open(os.path.join(base, "loop.py"), encoding="utf-8") as f:
        if MARK in f.read():
            return "已打补丁"
    with open(os.path.join(base, "cli.py"), encoding="utf-8") as f:
        src = f.read()
    if CLI_OPT_OLD in src and CLI_SIG_OLD in src:
        return "未打补丁"
    return "版本不匹配，跳过"


def _patch_file(path: str, pairs, insert=None) -> str:
    with open(path, encoding="utf-8") as f:
        src = f.read()
    backup = path + ".orig"
    if not os.path.exists(backup):
        with open(backup, "w", encoding="utf-8") as f:
            f.write(src)
    for old, new in pairs:
        if new.split("\n")[0] in src and old not in src:
            continue                                   # 已经替换过
        if old not in src:
            return "锚点没找到，跳过：%s" % os.path.basename(path)
        src = src.replace(old, new, 1)
    if insert:
        anchor, block = insert
        if anchor not in src:
            return "锚点没找到，跳过：%s" % os.path.basename(path)
        src = src.replace(anchor, block + anchor, 1)
    try:
        compile(src, path, "exec")
    except SyntaxError as e:
        return "补丁语法有误，已放弃：%s" % e
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(src)
    os.replace(tmp, path)
    return "ok"


def apply(base: str) -> str:
    if status(base) == "已打补丁":
        return "已打补丁"
    r = _patch_file(os.path.join(base, "cli.py"),
                    [(CLI_OPT_OLD, CLI_OPT_NEW), (CLI_CALL_OLD, CLI_CALL_NEW), (CLI_SIG_OLD, CLI_SIG_NEW)])
    if r != "ok":
        return r
    r = _patch_file(os.path.join(base, "loop.py"),
                    [(LOOP_MSG_OLD, LOOP_MSG_NEW)], insert=(LOOP_ANCHOR, LOOP_HELPER))
    if r != "ok":
        return r
    return "已打补丁"


def ensure() -> tuple[str | None, str]:
    base = find_dir()
    if not base:
        return None, "没找到 agent_mini 包"
    return base, apply(base)


if __name__ == "__main__":
    base = find_dir()
    if not base:
        print("没找到 agent_mini 包")
        raise SystemExit(1)
    print(base, "→", status(base) if "--check" in sys.argv else apply(base))
