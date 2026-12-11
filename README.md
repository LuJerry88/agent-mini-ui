# Agent Mini 图形界面

给本地命令行工具 `agent-mini` 套的一层网页外壳，交互对齐豆包办公模式：左侧会话列表 + 中间聊天区 + 模型选择 + 多对话切换。

## 启动

双击 `start.bat`，浏览器会自动打开 http://127.0.0.1:8765 （端口被占用时自动顺延到 8766、8767…）。

关闭那个黑窗口即停止服务。

也可以手动跑：

```powershell
python server.py
```

## 手机 / iPad 访问

默认只监听 `127.0.0.1`，手机连不上。要让同一 WiFi 的手机访问：

1. 用 `start.bat --lan` 启动（或命令行 `python server.py --lan`），这时监听 `0.0.0.0`，启动时会把局域网地址打印出来，例如 `http://192.168.0.24:8765`。
2. 首次需要在 Windows 防火墙放行端口：右键 `allow-lan-firewall.bat` →「以管理员身份运行」。只放行 8765 的 TCP 入站，且只对「专用网络」生效。
3. 手机浏览器打开启动时打印的那个地址。窄屏下侧栏自动变成抽屉，点左上角三条横线唤出对话列表。

安全：局域网是明文 HTTP，同一 WiFi 抓包能看到密码，**别在公共 WiFi 开 `--lan`**。账号隔离是后端强校验，别人连上也只看得到自己账号的对话。

## 账号

第一次打开会看到登录页，点「注册」建账号（用户名 2-20 位，密码至少 6 位），之后同一台机器记住 30 天。

- 每个账号只看到自己的对话：会话归属记在 `data/owners.json`，接口层逐个校验，别人的会话打开、删除、续聊一律返回 403。
- **改密码**：侧边栏底部账号栏点「改密」，输了原密码再设新密码即可。改完这个标签页自动续期，其它浏览器/标签页上的登录立刻失效。
- 附件按账号分目录：`workspace/uploads/<账号>/`，互相不可见。
- 密码用 PBKDF2-SHA256（20 万轮 + 随机盐）存 `data/users.json`，登录态是 HMAC 签名的 HttpOnly cookie，密钥在 `data/secret.key`。
- **第一个注册的账号会接管升级前的老对话**（那些文件没有归属人），所以建议先用你平时用的名字注册。
- 忘了密码：删掉 `data/users.json` 里该账号那一条，再用同名重新注册即可，原来的对话和附件目录都还在（归属按用户名匹配）。
- 想清空所有账号：删掉 `data/users.json`、`data/owners.json`、`data/secret.key` 三个文件。

## 功能

- **多对话**：左侧列表，新建 / 切换 / 删除，支持按标题搜索。
- **对话持久化**：直接复用 agent-mini 自己的会话文件 `%USERPROFILE%\.agent-mini\sessions\*.json`，所以在命令行里聊过的会话，界面里能看到、能接着聊，反之亦然。
- **模型选择**：从本地 Ollama（配置里的 `baseUrl`，当前是 `http://127.0.0.1:11435`）实时拉取模型列表，每个会话可以选不同模型。
- **技能**：技能库弹层里查看 / 安装 / 卸载，支持带脚本的技能包（详见下一节）。
  - **自动命中**：技能头部写 `keywords:`，输入框里出现触发词就自动挂上，提示语显示“自动命中”；手动改过之后不再自动顶掉，发完一条消息后解锁。
- **附件**：输入框左侧回形针、直接拖进输入框、或 Ctrl+V 粘贴图片都可以；文件保存到工作区 `uploads/`，消息里带上相对路径和绝对路径，模型用它原有的 `read_file` 去读。单个文件上限 100 MB。
- **流式执行**：模型思考、工具调用（写文件 / 跑命令）实时显示，工具以标签形式列出，点标签看参数。
- **运行统计**：每轮显示迭代次数、token 数、耗时。
- **中断**：执行中点「停止」直接 kill 进程树。
- **多会话并行**：每个会话有自己的运行状态，一个会话在跑时可以新建对话、切到别的会话继续发消息，互不打断；侧栏给运行中的会话标一个蓝点，切回去能接着看实时日志和工具调用，跑完自动刷新标题。只有「同一个会话」里不能并发发消息（避免两条命令抢同一个会话文件）。

## 技能

技能放在工作区 `skills/` 下，两种形态都认：

```
skills/
├─ pdf/                     ← 目录式技能包（推荐，能带脚本）
│  ├─ SKILL.md              ← 必需：frontmatter(name/description/keywords) + 正文
│  ├─ REFERENCE.md          ← 可选：按需展开的补充资料
│  └─ scripts/fill_form.py  ← 可选：可执行脚本，界面能直接运行
└─ 周报模板.md               ← 老式单文件技能，只有提示词，继续兼容
```

目录结构遵循 GitHub 上通行的 Agent Skills 约定（`SKILL.md` + `scripts/` + `references/`），
所以 [anthropics/skills](https://github.com/anthropics/skills) 这类仓库里的技能可以直接装。

**安装**（技能库右上角「安装技能」）

- **GitHub 仓库**：填 `https://github.com/anthropics/skills/tree/main/skills/pdf`，或 `owner/repo`、
  `owner/repo/子路径@分支`。下载走 `codeload.github.com` 的 zip，解压后把含 `SKILL.md` 的那层目录整个搬进
  `skills/`；仓库里有多个 `SKILL.md` 时会提示你用子路径指定。
- **上传 zip**：把技能目录压成 zip 传上来。
- **本地目录**：填本机路径，目录（或单个 `.md`）直接复制进 `skills/`。

**调用**：选「用于本条」后，发出去的消息里除了 `SKILL.md` 正文，还会自动追加一段「本机已有资源」清单，
列出技能目录的绝对路径和每个入口脚本的运行命令，模型据此用自己的 `shell` 工具去执行。

**直接运行**：技能详情页把 `scripts/` 下的入口脚本列出来，填参数点「运行」，
后端按扩展名选解释器（python / node / bash / powershell / cmd），工作目录设为技能目录，
超时 120 秒，stdout/stderr 和退出码回显在界面上。脚本报 `ModuleNotFoundError` 时会直接提示缺哪个库。

安全边界：运行只允许技能目录内的文件（`..` 越界直接拒），只认上表几种扩展名；
但脚本本身是真的在本机跑的，装来源不明的技能前自己看一眼脚本内容。

## 需要注意

- 网页没法回答命令行的交互式提问，所以默认勾选「自动批准工具调用」（等价于给 `agent-mini chat` 加 `-y`）。文件操作被限制在 agent-mini 的工作区 `%USERPROFILE%\.agent-mini\workspace` 内，但 shell 命令是真实执行的，让模型做删除类操作前自己确认一下。
- **附件只存不解析**：文本类文件（csv / md / json / 代码 / 日志）模型能直接读懂；图片、PDF、Word、Excel 需要配套的 `extract_text` 插件（见下）取文字，模型自己看不了图。
- 这台机器的 Ollama 用 `OLLAMA_KEEP_ALIVE=0s`，每轮对话都要重新加载模型，首字延迟会有 7 秒左右的额外开销。想快就把 keep-alive 调大，代价是常驻显存。

## 配套插件（可选，装在 agent-mini 侧，不是本界面的一部分）

`~/.agent-mini/plugins/extract_text.py`：把图片 / PDF / Word / Excel 里的文字取出来给模型。

- 图片、扫描页：走 Windows 自带 OCR（离线，`_lib/ocr.ps1`，需 powershell 5.1），实测约 1 秒/页
- PDF **逐页判断**：有文字层直接读，扫描页渲染后 OCR，整份读下来不限页数（6 页扫描件约 5.7 秒）
- 只想读部分页就传 `pages`，如 `1-5`、`3,7,9-12`
- xlsx 走一个装了 openpyxl 的独立 Python 3.10（store 版 Python 装不了库，所以放子进程）
- docx 直接解包读 XML，无需依赖；旧版 `.doc` / `.xls` 不支持
- 插件声明了 `x-readonly: True`，工作区只读模式下也能用
- agent-mini 的配置在 `%USERPROFILE%\.agent-mini\config.json`，改模型/地址改那里，界面顶部的模型下拉是临时覆盖。

## 文件

| 文件 | 作用 |
| --- | --- |
| `server.py` | 后端，纯标准库，包了一层 `agent-mini chat` 子进程 + 会话文件读写 |
| `index.html` | 前端单页，无构建、无依赖 |
| `start.bat` | 启动脚本（`--lan` 开放局域网，`--check` 自检） |
| `allow-lan-firewall.bat` | 一键放行 8765 入站，需右键以管理员身份运行 |
| `data/` | 会话标题/模型/分组等界面元数据（`meta.json`、`folders.json`）、账号（`users.json`）、会话归属（`owners.json`）、签名密钥（`secret.key`） |