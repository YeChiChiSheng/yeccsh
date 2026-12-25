# yeccsh

yeccsh 是一款 Windows 桌面 AI 助手，可按项目管理对话、知识库和工作日志，接入微信、Telegram 以及 MCP 工具。

[下载 Windows 版](https://github.com/YeChiChiSheng/yeccsh/releases/latest) · [更新日志](CHANGELOG.md) · [隐私说明](docs/PRIVACY.md)

## 使用 MCP

打开「设置 → MCP 服务」。外部工具和本机共享分别授权，首次使用时都未启用。

**在聊天中调用外部工具**

1. 在「Agent 工具」中打开总开关，选择支持工具调用的模型。
2. 在「MCP 服务 → 外部服务器」添加服务器。stdio 选择可信的本机 .exe，每行输入一个参数。Streamable HTTP 填写 HTTPS 地址，令牌单独填写。本机回环地址也支持 HTTP。
3. 选择「测试连接并获取工具」。这一步会启动程序或访问所填地址。勾选需要的工具，启用聊天权限并保存。
4. 提问后，检查确认框中的服务、工具和参数。授权后参数会发给外部服务，结果可能发给当前模型。取消或超时后，先核实外部操作是否完成再重试。

**让其他客户端只读查询 yeccsh 知识库**

1. 在「技能」中启用知识库，进入「MCP 服务 → 本机共享」，勾选要共享的项目并开启共享。
2. 点击「复制客户端配置」，把 JSON 中的 yeccsh 项合并到客户端的 `mcpServers`。安装版和便携版由客户端启动 `yeccsh-mcp.exe`，请保留同目录的 `_internal`。源码运行需要客户端支持 `cwd` 或已在所用 Python 环境安装本项目。
3. 先调用 `list_projects` 获取已授权的项目 ID，再调用 `search_knowledge`。例如参数 `{"project_id":"work","query":"会议","limit":3}` 中的 `work` 要换成实际 ID。每次返回至多 10 条标题和摘录。

本机共享使用 stdio，不开放网络端口。服务不提供聊天历史、发送消息和写文件功能。同一 Windows 账户下的客户端可以读取已授权的项目，摘录可能被客户端发送到云端。需要停止共享时，请取消勾选项目或关闭共享开关。关闭桌面窗口仍会保留授权。

## 已实现

**界面与个性化**
- 顶部按工作项目组织的菜单栏（新建 / 切换 / 重命名 / 删除 / 设置归类关键词 / 生成本项目日志），
  左上角 logo `yeccsh`，实时时钟
- 深色 / 浅色主题；系统字体与字号（5–20 磅，下拉预览「你好 Hello」）
- 窗口标题与托盘提示都带版本号（当前 `0.2.1`）
- 设置九页：显示设置 / 数据设置 / 模型设置 / 本地分析 / Telegram / **Agent 工具** / MCP 服务 / 技能 / 工作台
- **检查更新**（设置 → 显示设置 → 更新）：默认仓库为 `YeChiChiSheng/yeccsh`（可改），可手动检查，
  也可设为启动时检查；只做版本比较并在托盘/弹窗里给出下载地址，**不会自动下载或安装**
- **首次运行向导**：还没配模型时启动弹一次，填名称 / 接口地址 / 模型名 / API Key，
  并可勾选是否开启只读工具；点「稍后配置」也会记下 `ui.onboarded=true`，不会反复弹

**Agent 对话**
- 多轮上下文（历史轮数可调 0–50）+ 流式逐字输出 + 按需引用当前项目的知识库摘录
- 生成过程中发送按钮变成「停止」：点了立刻停手（已流出的文字会落盘并标注），
  不会再执行工具；注意已经发出的 HTTP 请求无法中断，只是结果被丢弃
- **工具调用**：模型可主动查看你的本地文件、知识库与活动记录，多轮往返直到给出答案
- 话题与消息全部落盘，重启不丢；删除/清空前提示条数

**Agent 工具（可在设置里逐项开关）**
- 只读（默认开启）：`list_dir`、`read_file`、`search_knowledge`、`list_projects`、`recent_activity`
- 有副作用（默认**关闭**，开启后每次执行前弹窗确认，超时自动按拒绝处理）：
  `write_file`、`run_command`、`send_wechat_message`
- 文件类工具只能在工作目录内操作；**默认目录是 `%APPDATA%\yeccsh\agent_workdir`**
  （不再默认整个用户主目录，可在设置里改）；越界一律拒绝
- 路径检查先于文件系统访问：UNC（`\\server\share`）与网络映射驱动器直接拒绝，
  `Path.resolve()` 不会替我们发起 SMB 连接
- **不会交给模型的内容**：应用自身数据目录（配置/消息/知识库）、日志与图片目录、
  凭据类文件（`.env`/`.envrc`、私钥、`.pgpass`、`.my.cnf`、`.vault-token`、`.netrc`、
  `passwords.txt`、`credentials.txt`、浏览器 `Login Data`/`Cookies`、
  `application_default_credentials.json`、`client_secret*.json`、
  `.aws`/`.kube`/`.docker`/`.ssh`/`.config/gh` 等目录、`*.pem|*.key|*.p12|*.jks|*.kdbx|*.ovpn`…），
  以及内容里命中密钥形态（`sk-…`、`ghp_…`、`AKIA…`、`GOCSPX-…`、`hvs.…`、
  `oauth_token: …`、`password=…`、URL 里的 `user:pass@`、`-----BEGIN … PRIVATE KEY-----`）的文件
- `run_command` 的输出与工具活动记录会先做密钥脱敏，再交给模型 / 写入活动日志与备份
- `run_command` 是真正的命令执行：工作目录只是它的默认目录，**不构成沙箱**，确认框里会写明
- 工具调用过程以灰色小字留在对话记录里，但不进入发给模型的上下文
- 配额与成本控制：单次提问的工具轮数有上限（默认 5，0 表示不用工具）、单轮最多执行 8 个调用、
  相同参数的调用只执行一次（路径与数字写法会归一化）、工具输出总量有预算；
  轮数或预算用尽的那一轮**不再执行任何工具**（有副作用的也不例外）

**本地模型与本地分析**
- 支持 Ollama（`http://127.0.0.1:11434`）与任何 OpenAI 兼容接口（LM Studio、vLLM、
  llama.cpp server、局域网里的服务器…）：设置 → 模型设置 里「新建」，填 Base URL 与模型名，
  点「测试连接」；配了多个模型时用「设为当前使用」决定聊天走哪个
- **本地消息分析**（设置 → 本地分析）：用本机/局域网的模型总结消息，产出摘要、要点与待办，
  结果存到 `%APPDATA%\yeccsh\data\analysis\`，也可以设为每天生成工作日志时附带一份
- 隐私是硬限制而不是提示：**只有 127.0.0.1 / localhost / 10.x / 172.16-31.x / 192.168.x
  的模型会被用于分析**；云端接口（如 DeepSeek）即使被设为「当前使用」也拿不到消息内容；
  一个本地模型都没有时直接提示不可用，而不是悄悄降级到云端

**Telegram 消息同步**
- 走 Telegram **官方协议**（MTProto，用 Telethon）：不依赖客户端窗口，客户端升级也不会失效 ——
  这是和微信那条路（wxauto 走 UI 自动化）最大的区别
- 首次登录要在 [my.telegram.org](https://my.telegram.org) 申请 `api_id` / `api_hash`，
  填手机号收一次验证码（开了两步验证还要输密码）；登录凭据用 Windows DPAPI（`pywin32`）
  加密存放在 `%APPDATA%\yeccsh\telegram.session.enc`，刻意放在 `data/` 之外，
  **不会被备份或导出**；`pywin32` 缺失时会退回明文存储并在日志里告警
- 需要代理时填 `socks5://127.0.0.1:7897` / `socks4://…` / `http://…` 这类地址
  （大陆网络通常必须；Telethon 不支持 `https://` 代理）。代理依赖 `python-socks`
  （已包含在 `requirements.txt`；缺失时会明确报错，而不是让 Telethon 静默忽略代理）。
  代理地址里的用户名/密码不会写进日志，备份时整段打码，恢复时从当前配置补回
- 启动监听时会按设置里的「补同步最近消息」拉取每个会话最近 N 条（默认 100）；
  用 `telegram.last_sync_at` 水位线过滤，重启不会把旧消息重复入库
- 按平台和会话 ID 归档。微信缺少稳定 ID 时按会话名匹配，同平台重名仍可能合并。历史话题缺少平台信息时保留原记录。
- 设置 → Telegram：填凭据、登录 / 退出、开关监听、查看最近会话（用来确认能看到哪些内容）；
  「退出登录」会先尽力请求服务端吊销这次授权，再删除本地凭据（没网时只删本地，日志里告警）

**知识库**
- 桌面文档列表可查看全部项目。聊天自动引用与检索工具默认只查当前项目。可在「设置 → Agent 工具」关闭自动引用或允许跨项目检索。关闭工具总开关或知识库检索也会停止自动引用。活动记录工具只返回当前项目记录。
- PDF / Word / Excel / PPT / 文本入库时抽取正文并建索引；按文件名 + 正文检索
  （中文问句自动做 2-gram 拆分，整句提问也能命中）
- 不支持的格式会明确标记「未索引」，支持右键「重新抽取正文」和批量「重建全部未索引文档」

**自动化**
- 每日 18:00 工作日志、18:05 自动备份、每周日 18:30 周总结、每月末 19:00 月总结
- 全部受「技能」开关控制；关机/休眠错过的会在启动后补做（含刷新昨天的日报以纳入晚间活动）
- 微信：实时消息、图片显示、「我发给谁」、文件自动入库、按项目关键词归类联系人、新联系人自动建话题；
  轮询连续失败 5 次会尝试重建客户端（30 秒冷却），微信重启/掉线后不必手动关开监听

**数据与安全**
- **单实例**：Windows 命名互斥量（`CreateMutexW`）保证只有一个主实例；本地 socket 只负责
  「第二次双击时唤起已有窗口」。互斥量与进程同生共死，异常退出不会留下幽灵锁
- ZIP 备份可启用 AES-256，按日历月保留 1–24 个月。配置副本会遮盖模型密钥、微信激活码、Telegram API 哈希和含凭据的代理地址，并排除 MCP 设置和备份密码。
- 从界面恢复时先创建安全备份，覆盖对应数据文件，补回缺失的项目和话题，保留当前模型、设置和授权。删除项目会撤销它的本机共享，恢复项目后需重新勾选。
- 恢复只接受 `data/` 下的条目与根部的 `config.json`（比较大小写不敏感），其余条目一律跳过并写进报告；
  先解压到临时目录，替换前把原文件挪进 staging，替换失败时尝试回滚；
  解析中央目录之前先读 EOCD/ZIP64 的条目数，条目数与解压总量有上限（10000 个 / 2 GB），
  超限直接放弃且不动原数据
- 备份目录即使设在 `data/` 内，也不会把备份自己（含 `.part`）打包进去
- 存储位置可配置：日志/图片**默认 `%APPDATA%\yeccsh\storage`**（旧配置里显式写过 `storage.root`
  的继续沿用旧值，不强制迁移），目录不可写自动回退；想放别的盘就在设置里指定，例如 `D:\yeccsh`
- 设置 → 数据设置 → **导出诊断包…**：zip 里是 `environment.txt`、`config.redacted.json`
  （仅包含必要的排障字段）、脱敏日志与清单。不会附加消息库、知识库、备份与图片。日志仍可能包含个人信息，分享前请检查。
- 活动日志超 8 MB 时先原子轮转，再由后台线程按月归档：归档期间的写入不会丢，
  微信消息触发的归档也不会卡住界面
- 隐私开关：可关闭活动日志中的消息正文记录
- 统一日志 `<存储根>\logs\yeccsh.log`（5 MB × 5 轮转），未捕获异常也记录

**时间校准**
- 软件内的时间基准默认是**跟随系统时间**：记录、日报日期与系统时钟完全一致
- 默认启动时向百度、阿里云或微软发出 HTTPS HEAD 请求，读取网络标准时间（HTTP `Date` 头）核对本机时钟：偏差超过阈值
  （默认 60 秒，可调）时，会调用 Windows 时间服务（`w32tm /resync`）把系统时钟校正过来
  —— 需要管理员权限
- 校正不了时（没有管理员权限、时间服务被禁用等）会**自动退回网络时间偏移**，
  保证活动日志与日报的日期不出错，并在界面说明当前用的是哪种基准
- 也可以在设置里手动选「使用网络时间偏移」：软件内部按网络时间记录，完全不碰系统时钟
- 设置 → 数据设置 → 时间校准：查看基准 / 偏差 / 来源 / 上次核对时间，
  手动立即核对、校正系统时钟，或调整阈值
- 核对失败不影响运行（直接用系统时间）；定时任务的**触发时刻**始终由系统时钟决定

## 运行

首次安装（需要 Python 3.13）：

```bat
py -3.13 -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt
```

启动（后台驻留、无控制台窗口）：

```bat
双击 启动.bat
```

调试模式（带控制台日志）：

```bat
.venv\Scripts\python.exe app.py --debug
```

## 测试

```bat
.venv\Scripts\python -m pip install -r requirements-dev.txt
.venv\Scripts\python -m pytest
```

测试使用临时数据目录，**不会碰你的真实数据**（不读写 `%APPDATA%\yeccsh` 与
`%APPDATA%\yeccsh\storage`），Qt 部分跑在 offscreen 平台，不会弹窗。覆盖：配置损坏保护与 BOM/标量修复、
消息落盘与缓存一致性、知识库索引与中文检索（含清单被篡改时不得越界读/删）、备份脱敏与路径安全、
活动日志归档并发安全、定时任务补做与防重入、微信内容类型/归类/文件入库边界、
流式解析（含代理返回 HTML、重定向与整份 JSON 的错误路径）、工具层路径安全与确认
（含 UNC/网络盘、凭据文件、NTFS 数据流、密钥内容扫描与输出脱敏）、单实例互斥（含真实跨进程）、
MCP 本机 stdio 与 HTTP 联调、共享撤权、AES 加密备份与诊断包脱敏，以及主窗口的流式状态机、工具调用循环、批量重建索引状态机与退出清理。

## 打包与发行

仓库里已经带齐发行所需的文件：

- `LICENSE`（MIT）、`THIRD_PARTY_NOTICES.md`、`third_party/`（LGPL-3.0 全文等许可证文本）
- `pyproject.toml`：元数据、依赖与桌面端、MCP 服务端两个入口
- `build/yeccsh.spec`（PyInstaller onedir）、`build/version_info.txt`（exe 版本资源）、
  `build/build.ps1`（读版本 → compileall → pytest → PyInstaller → 便携版 zip → `SHA256SUMS.txt`）
- `build/sign.ps1` + `docs/SIGNING.md`：**可选**代码签名（证书指纹或 PFX，也支持 CI 里的
  Azure Trusted Signing）；没有证书时构建照常，只是 exe / 安装包未签名
- `installer/yeccsh.iss`：Inno Setup 6，按用户安装到 `%LOCALAPPDATA%\Programs\yeccsh`，
  不需要管理员权限，可选开机自启，卸载时保留用户数据（`%APPDATA%\yeccsh` 不动）；
  中文语言文件 `installer/ChineseSimplified.isl` 随仓库提供（Inno 6.7 起不再自带），
  本机装好 Inno Setup 6 后执行 `iscc installer\yeccsh.iss` 即可编译安装包
- `.github/workflows/ci.yml`：push / PR 跑 compileall + ruff + pytest；
  `.github/workflows/release.yml`：打 `v*` tag 时构建绿色版与安装包、生成校验和并发 GitHub Release
- `requirements-build.txt`：PyInstaller（只在构建机 / CI 用，运行应用不需要）

本地构建：

```bat
.venv\Scripts\python -m pip install -r requirements-build.txt
powershell -ExecutionPolicy Bypass -File build\build.ps1
```

产物在 `dist\`：`yeccsh\`（onedir 绿色版）、`yeccsh-portable-<版本>.zip`、`yeccsh-setup-<版本>.exe`
（由 ISCC 编译 `.iss` 得到）、`SHA256SUMS.txt`。CI 发版就是打 `v0.2.1` 这类 tag，
tag 与 `yeccsh/__init__.py` 的 `__version__` 对不上会直接失败。

发行版**不包含** wxauto4 / wxautox4：它们是可选组件，Plus 版需商业授权、不能随包分发，
需要时在自己的环境里 `pip install`。PySide6 以 LGPL-3.0 **动态链接**方式使用（未修改，DLL 可替换）。

## 微信接入

- 免费版：`pip install wxauto4`（微信 PC 4.1.8 及以下）
- Plus 版：`pip install wxautox4`，需到 [wxauto.org](https://wxauto.org) 购买激活码后
  执行 `wxautox4 auth activate 激活码`

安装并登录「微信 PC 版」后，在软件内点「启动微信监听」（没装时按钮会变成「重新检测 wxauto」，
装完不必重启）。详见 `requirements-wechat.txt`。

## 数据位置

| 内容 | 位置 |
| --- | --- |
| 配置 / 模型密钥 | `%APPDATA%\yeccsh\config.json`（API Key 与 `api_hash` 经 DPAPI 加密） |
| 话题消息 | `%APPDATA%\yeccsh\data\messages.jsonl` |
| 活动记录 | `%APPDATA%\yeccsh\data\activity.jsonl`（超 8 MB 按月归档到 `data\archive`） |
| 知识库原件 / 索引文本 | `%APPDATA%\yeccsh\data\knowledge`、`data\knowledge_text` |
| 备份 | `%APPDATA%\yeccsh\backups`（可在设置中改） |
| 日志 / 图片 | `%APPDATA%\yeccsh\storage\logs`、`storage\images`（默认，可在设置中改） |
| Telegram 登录凭据 | `%APPDATA%\yeccsh\telegram.session.enc`（DPAPI 加密，不进备份） |

## 权限与确认策略

- 普通操作（读取、保存、监听、备份等）**不询问**，静默执行。
- 删除类操作弹确认：删除项目、删除话题、清空对话记录、删除知识库文档、删除备份、恢复数据。
- Agent 的**有副作用工具**每次执行都单独弹确认（默认按钮是「否」）。
- 需要系统级权限时，双击 `以管理员身份运行.bat`（会弹一次 UAC）。

## 隐私说明

- 活动日志默认记录消息正文（用于生成日报/周报），可在 设置 → 数据设置 关闭，
  关闭后只记录联系人与字数。
- Windows DPAPI 保护模型密钥、Telegram API 哈希、登录凭据及微信激活码。系统加密不可用时，默认允许这些字段退回明文并告警。在「设置 → 数据设置 → 隐私」可禁止明文保存。备份密码、MCP 令牌和启动参数始终要求 DPAPI。Telegram 代理地址仍以明文保存在本机。
- 本地消息分析只接受 **IP 字面量**（`127.0.0.1`、`10.x`、`172.16–31.x`、`192.168.x`、`169.254.x`、
  `::1`、IPv6 ULA/链路本地）；`10.evil.com` 这类「前缀像内网」的域名一律拒绝，不做 DNS 解析。
  IPv6 的 6to4（`2002::/16`）与 Teredo（`2001::/32`）虽然 `is_private` 为真，但可以路由到公网，已明确排除。
- 指向本机/局域网的模型请求使用**无系统代理、禁止 30x 重定向**的 opener：
  本地分析结果不会经代理或重定向被带到外部地址。
- Agent 工具默认只有只读权限；`run_command` / `write_file` / `send_wechat_message` 需手动开启并逐次确认。
- **注意**：开启 `recent_activity` 等工具后，最近的活动记录（默认包含消息正文）会进入模型的上下文；
  当前模型是云端 API 时，这些正文会随请求发到云端。如果不希望如此，可在 设置 → 数据设置
  关闭「在活动日志中记录消息正文」，或关闭对应工具。知识库文档与微信/Telegram 收到的内容同样
  可能通过检索结果或工具输出进入上下文。

## 已知限制

- 扫描版（图片型）PDF 抽不出文字，会在知识库列表标记「未索引」，只能按文件名检索。
- 微信监听依赖 wxauto，且要求微信 PC 版本停留在 **4.1.8.107**；微信自动升级后监听会失效。
  微信主窗口必须保持打开可见（不能最小化到托盘），yeccsh 自身可最小化。
- wxauto 首次加载会初始化 Windows UI Automation，可能需要一两秒甚至更久（被安全软件拦截时更慢）。
  这段时间界面显示「微信监听：检测中…」但**不会卡住窗口**；超过 30 秒会提示超时，可稍后点「重新检测 wxauto」。
- 开启工具调用时，那一轮对话不逐字流式（多轮工具往返的原因）。
- 超过 50 MB 的文档不做正文索引（只按文件名检索），避免解析时吃光内存。
- 没有 BOM 的 UTF-16 文本会按「像不像正常文本」打分识别（中文/英文都能处理）；
  极短或全是生僻字的样本仍可能被判为无法识别，此时标记「未索引」而不是存乱码。
- 备份默认包含知识库原件，知识库很大时可在 数据设置 里关掉（清单与正文索引仍会备份）。
- 微信/Telegram 下载的图片不会自动清理，长期使用会占用磁盘；需要时手动清理 `<存储根>\images`。
- 文件类工具的工作目录默认是 `%APPDATA%\yeccsh\agent_workdir`（设置里可改）。
  凭据类文件、密钥目录与应用自身数据已被硬性拒绝，但「手工复制、文件名和内容都没有密钥特征」
  的副本仍可能被读到 —— 工具默认只读，也能在设置里整体关闭。
- 消息检索是「文件名 + 正文子串 + 中文 2-gram」的朴素方案，未做向量化；
  文档量很大（数千份）时检索会变慢。
- 「停止生成」不会中断已经发出的模型请求（HTTP 请求无法从界面取消），只保证不再渲染、
  不再执行工具；请求本身会在后台自行结束。
- 本地消息分析的结果目前只落盘和生成日报时附带，**没有**接进 Agent 对话（还不能「问 AI 我昨天聊了什么」）。
- ZIP 备份默认未加密。可在「设置 → 数据设置」开启 AES-256，仅加密新备份的文件内容，文件名仍可见。请另存每份备份的原密码，遗失后无法找回。
- 旧版备份及诊断包可能包含微信激活码。升级不会改变已有文件，请勿直接分享。
- 更换电脑或 Windows 账户后，DPAPI 保护的凭据可能需要重新填写。

## 自检

```bat
.venv\Scripts\python.exe -m compileall -q yeccsh app.py
.venv\Scripts\python.exe -m pytest
```

启动后检查 `<存储根>\logs\yeccsh.log`，正常启动会看到「yeccsh 启动完成」且没有 ERROR。
