# yeccsh 项目状态存档

## 基本信息
- 项目路径：`C:\path\to\yeccsh`
- 技术栈：Python 3.13.13 + PySide6 6.11.2 + APScheduler 3.11.3
- 虚拟环境：`.venv`（运行依赖 `requirements.txt`，测试依赖 `requirements-dev.txt`）
- 启动：`启动.bat`（普通）、`以管理员身份运行.bat`（UAC 提权）、`python app.py --debug`（调试）
- 版本控制：git 仓库（`main` 分支）

## 架构
- 入口：`app.py`（单实例 → 读配置 → 定位存储根 → 初始化日志 → 主题 → 服务与窗口）
- UI：`yeccsh/ui/`（`main_window.py`、`settings_dialog.py`、`analysis_page.py`、`telegram_page.py`、
  `onboarding.py`、`theme.py`）
- 服务：`yeccsh/services/`
  - `messages.py` 话题消息落盘（按会话惰性缓存）
  - `knowledge.py` 知识库清单 + 索引 + 检索（中文 2-gram）
  - `extract.py` PDF/Word/Excel/PPT/文本正文抽取
  - `analyzer.py` 本地消息分析（只用本机/局域网模型，硬性拒绝云端）
  - `telegram.py` Telegram 消息同步（官方 MTProto 协议，走 Telethon；含 DPAPI 凭据存储）
  - `tools.py` Agent 工具执行层（路径沙箱、开关、跨线程确认）
  - `redact.py` 密钥识别与脱敏（凭据文件名、内容特征、URL 凭据）
  - `diagnostics.py` 诊断包导出（environment / 脱敏配置 / 脱敏日志 / manifest）
  - `clock.py` 时间校准（时间基准 / 启动核对 / 系统时钟校正）
  - `models.py` Ollama / OpenAI 兼容 API（流式 + tool_calls 解析）
  - `backup.py` 备份/恢复/清理/导出、`scheduler.py` 定时任务与补做
  - `summarize.py` 日报周报月报、`activity.py` 活动日志与按月归档
  - `wechat.py` 微信监听与文件入库、`fonts.py` 系统字体枚举
- 基础设施：`yeccsh/paths.py`、`config.py`、`logging_setup.py`，
  `secret_store.py`（DPAPI 加解密封装，落盘 `dpapi:<base64>` / 退回 `plain:<原文>`）
- 测试：`tests/`（588 个用例，`pytest.ini` 配置 `pythonpath=.`）

## 数据位置
- 配置 / 知识库 / 消息 / 备份：`%APPDATA%\yeccsh`
  - 消息：`data\messages.jsonl`（字段白名单，按会话分组）
  - 活动日志：`data\activity.jsonl`（超 8 MB 按月归档到 `data\archive`，归档去重幂等）
  - 知识库原件：`data\knowledge`；抽取正文：`data\knowledge_text\<doc_id>.txt`
  - 本地分析结果：`data\analysis\*.md`
- Telegram 登录凭据：`%APPDATA%\yeccsh\telegram.session.enc`（DPAPI 加密，**刻意放在 data/ 之外**，
  因此不会被备份或导出）
- 日志 / 图片：**默认 `%APPDATA%\yeccsh\storage`**（旧配置里显式写过 `storage.root` 的继续沿用旧值，
  不强制迁移），可在 设置 → 数据设置 修改；不可写自动回退到同一位置
- 日志文件：`<存储根>\logs\yeccsh.log`（RotatingFileHandler 5 MB × 5）

## 已实现功能
- 主窗口：项目菜单栏（切换/新建/重命名/删除/归类关键词/项目日志）、时钟、设置
- 主题（深/浅）与系统字体、字号
- 设置八页：显示 / 数据 / 模型 / 本地分析 / Telegram / Agent 工具 / 技能 / 工作台
- 首次向导（`ui/onboarding.py`）：未配模型时启动弹一次，填名称/接口地址/模型名/API Key +
  是否开只读工具；点「稍后配置」也记 `ui.onboarded=true`，不反复弹
- 诊断包（`services/diagnostics.py`）：设置 → 数据设置 → 导出诊断包，zip 含 `environment.txt`、
  `config.redacted.json`（密钥清空 + 二次脱敏）、脱敏后的 `logs/*.log`、`manifest.txt`；
  不含消息/知识库/备份/图片
- 窗口标题与托盘提示显示版本号（`0.1.0`）
- Agent 对话：多轮上下文 + 流式 + 知识库注入 + **工具调用循环**
- Agent 工具：
  - 只读（默认开）`list_dir` `read_file` `search_knowledge` `list_projects` `recent_activity`
  - 有副作用（默认关，逐次确认）`write_file` `run_command` `send_wechat_message`
  - 工作目录沙箱（默认 `%APPDATA%\yeccsh\agent_workdir`），越界拒绝；轮数上限默认 5
  - 工具过程以 `direction="tool"` 落盘，不进入发给模型的上下文
- 话题/消息：JSONL 落盘、条数显示、清空（流式重写磁盘）、删除、重启回填
- 知识库：入库即抽正文建索引、文件名+正文检索（中文 2-gram）、重新抽取、批量重建、清单损坏留档重建、旧条目自动迁移
- 定时任务：18:00 日报、18:05 自动备份、周日 18:30 周报、月末 19:00 月报；技能开关实时增删；
  启动后补做（含回溯 7 天缺失日报 + 刷新昨天日报以纳入晚间活动）
- 备份：zip（API Key 与 Telegram `api_hash` 打码 `__REDACTED__`）、`.part` 原子改名、拒绝 Zip Slip 变体（`..`/盘符/UNC/ADS/保留设备名/尾随点/控制字符）、恢复只接受 `data/` 与根部 `config.json`（大小写不敏感）、替换前暂存 + 失败回滚、条目数（10000）与解压总量（2 GB）上限、恢复报告、恢复后自动 reload
- 隐私：活动日志正文记录可关闭；`config.json` 里 API Key / `api_hash` 以 DPAPI 加密的
  `dpapi:<base64>` 落盘（内存中仍为明文，旧明文配置启动时自动加密写回）；日志/导出不含明文密钥
- 时间校准：软件内时间基准默认**跟随系统时间**（记录与系统时钟一致）；启动时后台读网络
  标准时间核对本机时钟，偏差超过阈值（默认 60 秒）就调用 Windows 时间服务校正系统时钟
  （需管理员权限）；校正失败自动退回网络时间偏移，保证记录与日报日期不出错；
  也可在设置里手动选「使用网络时间偏移」（完全不碰系统时钟）；
  设置 → 数据设置 → 时间校准 可查看基准/偏差/来源并手动核对
- 微信：`GetNextNewMessage` 轮询（兜底取尾部）、内容类型按类名判定、图片在监听线程下载、
  联系人按项目关键词归类（话题迁移而非重建）、失败状态在界面暴露、监听线程唯一性保护

## 安全修复（2026-10-18，复核后收紧）

1. 本地分析地址判定改为 **IP 字面量 + `ipaddress`**（`analyzer.py`）：此前用 `startswith("10.")` 之类前缀匹配，
   `http://10.evil.com/v1` 会被当成内网；现在域名一律拒绝，`::ffff:127.0.0.1` 先取 `ipv4_mapped`。
2. 恢复收紧到 `data/` 与根部 `config.json`（`backup.py`）：此前任意条目都落到 `%APPDATA%\yeccsh`，
   且 `Config.json` 可大小写绕过保护覆盖真实配置；同时补了替换失败回滚与条目/字节上限，
   并让 `_restore_secrets` 补回 Telegram `api_hash`。
3. 知识库清单的 `id`（8 位十六进制）与 `path`（必须在 `knowledge_dir` 内）开始校验
   （`knowledge.py`）：此前篡改 manifest 可任意读/删文件，配置全文可经索引 snippet 进入模型上下文。
4. Agent 工具补漏（`tools.py`）：`list_dir` 走凭据过滤；拒绝 NTFS 数据流（`文件:流`）；
   密钥内容扫描范围与可返回字节对齐（1 MB 内整份扫描）。
5. 界面与退出：补连 `_reindex_done` 信号（此前批量重建后永久卡在「请稍候」）；
   退出时依次停微信/Telegram/定时任务并等待后台线程；Telegram 登录不再在后台线程读控件；
   单实例服务端排空 `nextPendingConnection()`，监听失败改为明确报错而不是伪主实例。

## 稳健性修复（2026-10-18，第二轮）

6. 工具循环（`main_window.py` / `tools.py`）：判重键归一化路径与数字写法（`a.txt` 与 `./a.txt`
   算同一调用）；**预算用尽后一个工具都不再执行**（此前只是把结果截空，副作用已发生）；
   单轮最多 8 个调用（`MAX_TOOL_CALLS_PER_ROUND`），其余回填「已跳过」；话题被删后立即停手，不再弹确认。
7. 流式渲染：每轮工具开始清空「本轮流式文本」，多轮工具之后最后一段只渲染一次；
   生成中切走再切回会补渲染已流出的前缀；删话题后残余分片不再插入空视图；
   确认框挂到当前模态窗口并主动提到前台（避免后台白等 180 秒）。
8. Telegram（`telegram.py`）：`stop()` 收掉 asyncio 线程且幂等（可重复调用、不再白等 15 秒）；
   `forget_session()` 尽力调用服务端 `log_out()` 再删本地凭据，并清掉内存客户端。
9. 配置（`config.py`）：加载时校验已知段/列表的类型，类型错按损坏留档回退（不再让 `providers: 5`
   到 models 层才崩）；`save()` 加 `flush + fsync + os.replace`，失败清理 `.tmp`（避免残留明文密钥）。

## 第三轮：对照更早会话记录（2026-10-18）

复核历史会话里提到的全部问题后，补齐了遗留项，并修掉前两轮引入的两处回归：

10. **微信监听自愈**（`wechat.py`）：连续失败 5 次后重建 wxauto 客户端（30 秒冷却、防重入、
    重建失败不影响轮询继续），微信重启/掉线后不再需要手动关开监听。
11. **停止生成**（`main_window.py`）：请求令牌机制；生成中按钮变「停止」，点了立刻恢复界面、
    把已流出文字落盘并标注 `[已停止生成]`；迟到的回复按令牌丢弃；工具循环在取消后
    一个工具都不再执行。**HTTP 请求本身无法中断**，这是已知限制。
12. **Telegram 退出登录不阻塞界面**（`telegram_page.py`）：`stop()` + `forget_session()`
    移到后台线程，完成/失败都回 UI 线程恢复控件。
13. **配置回归**（`config.py`）：`skills` 里的历史脏字符串元素改为过滤 + 告警，
    不再把整份配置判坏（此前会让用户「设置全丢」）；其余列表仍严格校验。
14. **单实例竞态**（`instance.py`）：监听失败先释放名字、重试一次并确认对手是否已起来，
    总等待约 0.3 秒；仍失败才报错，避免同时双击时误弹「无法启动」。
15. 退出耗时收口：关 Telegram 监听最多等 5 秒（`app.py`），不再可能卡 15+3 秒。

## 第四轮：对照 2026-10-18 审计记录（本轮）

16. **单实例真正互斥**（`instance.py`）：Windows 命名互斥量（`CreateMutexW`）保证只有一个主实例，
    QLocalServer 只负责二次启动唤醒；跨进程测试覆盖。互斥量与进程同生共死，异常退出不留幽灵锁。
17. **凭据过滤收紧**（`tools.py` + 新增 `redact.py`）：补上 `.pgpass`/`.my.cnf`/`.vault-token`/
    `.envrc`/`passwords.txt`/`credentials.txt`/浏览器 `Login Data`/`Cookies`/
    `application_default_credentials.json`/`client_secret*.json` 等文件名；内容侧覆盖
    `gho_`/`GOCSPX-`/`hvs.`/`oauth_token:`/`password=`/URL 凭据/私钥块。
    **默认工作目录改为 `%APPDATA%\yeccsh\agent_workdir`**，不再默认整个用户主目录。
18. **UNC/网络盘先拒绝再访问**（`tools.py`）：`\\server\share`、根路径与网络映射驱动器在
    `resolve()` 之前拒绝，避免 SMB 连接泄露 NTLM 或卡住工具线程。
19. **微信入库边界**（`wechat.py`）：只有 `type == "file"` 的消息才入库；文本内容永远不当路径；
    拒绝 UNC/相对路径、符号链接、应用数据目录与超过 50 MB 的文件。
    回调模式新增会话自动补订阅；`SendMsg` 的 `WxResponse.is_success` 失败会如实报错。
20. **本地模型网络边界**（`analyzer.py` / `models.py`）：IPv6 只放行回环/链路本地/ULA，
    排除 6to4/Teredo/NAT64；指向本机/局域网的请求使用无系统代理、禁止 30x 重定向的 opener。
21. **界面线程去阻塞**：主窗口与设置页的 `w32tm /resync`、网络校准、Telegram 停止监听全部移到后台线程；
    微信客户端构造不再持有 `_lock`；设置页不再同步 import wxauto，消息条数改后台统计；
    验证码输入框超时自动关闭。
22. **数据完整性**：清空话题时读取失败会放弃重写并返回 -1（不再可能清空整份 messages.jsonl）；
    活动日志改为「原子轮转 + 后台按月归档」，归档期间写入不丢；摘要文件原子写；
    定时任务用 daemon 线程执行器（退出不再被进行中的请求拖住），补做与 cron 用任务锁防重入，
    月末补做不再用 `elif` 跳过本月。
23. **其他修复**：配置用 `utf-8-sig` 读取并修复标量类型（`font_size: "12pt"`、`retention_months: null`）；
    Telegram 代理改为 Telethon 需要的 6 元组并拒绝 https；代理凭据不进日志/备份；
    无 BOM UTF-16 中文可识别；消息/活动读取容忍尾部半截多字节字符；
    备份目录在 `data/` 内时不再自我打包；ZIP64 条目数预检；确认框强制纯文本；
    工具输出与活动记录脱敏；图片路径 HTML 转义；`test_clock` 两例补 `data_home` 隔离。
24. **Telegram 历史补同步**：实现了设置里承诺的「补同步最近消息」，用 `telegram.last_sync_at`
    水位线去重；监听协程重连前先摘掉旧 handler，避免消息重复入库。
25. **Telegram 代理依赖**（实测发现）：Telethon 1.45 只有在安装 `python-socks` 时才会真正使用
    `proxy` 参数，缺依赖时会打一条警告然后忽略代理。`requirements.txt` 补上 `python-socks==3.1.1`；
    `_ensure_client` 在配置了代理但缺依赖时直接报错。用本地假 SOCKS5 服务器验证了
    Telethon 确实经代理连到 `149.154.167.51:443`。

## 当前配置（示例环境）
- 模型：任意 OpenAI 兼容接口（示例 `https://api.example.com/v1` + 模型名，可用 `/models` 核验）；
  本地消息分析只允许本机/局域网模型（如 Ollama）
- 微信：wxautox4 Plus（需已激活）配合微信 PC 4.x；`wechat.enabled` 默认 `false`，在设置里开启后启动即监听
- 存储根：**默认 `%APPDATA%\yeccsh\storage`**（可在 设置 → 数据设置 改，例如 `D:\data\yeccsh`；
  旧配置里显式写过 `storage.root` 的继续沿用），不可写时回退到同一默认位置；
  主题与字体按系统默认
- 话题：首次启动为空，按需新建；消息落盘功能上线前创建的话题没有历史消息
- Agent 工具：默认只读开启、写类关闭

## 验证方式
1. `python -m compileall -q yeccsh app.py tests`
2. `python -m pytest`（588 项，全部隔离在临时目录与 offscreen Qt 平台）
3. 启动后看 `<存储根>\logs\yeccsh.log`：应看到「yeccsh 启动完成」与「时间已核对」且无 ERROR
4. 交互自检：新建话题 → 发消息 → 重启 → 消息仍在；导入 PDF/DOCX → 内容检索命中；
   开启 `read_file` 后让模型「读一下工作目录里的 xxx」

## 发行准备（2026-10-19）

- 许可证与第三方声明：`LICENSE`（MIT）、`THIRD_PARTY_NOTICES.md`、
  `third_party/`（LGPL-3.0 全文、其它许可证文本）
- `pyproject.toml`：元数据 / 依赖 / `yeccsh = "app:main"` 入口
- 打包：`build/yeccsh.spec`（PyInstaller onedir）、`build/version_info.txt`（exe 版本资源）、
  `build/build.ps1`（版本 → compileall → pytest → PyInstaller → portable zip → SHA256SUMS.txt）
- 安装包：`installer/yeccsh.iss`（Inno Setup 6，按用户安装到 `%LOCALAPPDATA%\Programs\yeccsh`，
  无需管理员权限，可选开机自启，卸载保留用户数据；中文语言文件 `installer/ChineseSimplified.isl`
  随仓库提供，因为 Inno Setup 6.7 起不再自带）
- 代码签名（可选）：`build/sign.ps1` + `build/build.ps1` 的签名参数 + Release workflow 的
  PFX / Azure Trusted Signing 步骤；怎么申请证书见 `docs/SIGNING.md`。**没有证书时全流程照常构建**，
  只是 exe/安装包没有 Authenticode 签名，SmartScreen 会提示未知发布者；证书需要你本人申请
- CI：`.github/workflows/ci.yml`（push / PR：compileall + ruff + pytest）；
  Release：`.github/workflows/release.yml`（`v*` tag：构建 + 安装包 + SHA256 + GitHub Release，
  tag 与 `__version__` 不一致直接失败）
- `requirements-build.txt`：PyInstaller（只在构建机 / CI 使用）
- 同期落地的改动：默认存储目录改为 `%APPDATA%\yeccsh\storage`、API Key / Telegram `api_hash`
  用 DPAPI 加密落盘（旧明文自动加密写回、备份仍打码）、诊断包导出、首次运行向导、
  窗口标题与托盘提示显示版本号、检查更新（GitHub Releases 版本比较，可选启动检查）
- 发行版**不含** wxauto4 / wxautox4（可选组件，Plus 版商业授权、不能随包分发）；
  PySide6 以 LGPL-3.0 动态链接方式使用
- **未做**：真实代码签名（脚本与 CI 已就绪，见 `docs/SIGNING.md`；证书需本人申请，
  exe 与安装包目前无 Authenticode 签名，SmartScreen 会提示未知发布者）

## 已知限制
- 扫描版 PDF 无法抽取正文 → 知识库标记「未索引」
- 超过 50 MB 的文档不做正文索引；无 BOM 的 UTF-16 文本按文本特征识别（极短/全生僻字样本
  仍可能标记「未索引」，宁可不索引也不存乱码）
- 微信接入依赖 wxauto 与微信 PC 4.1.8.107；微信升级需等 wxauto 适配
- 微信主窗口必须保持打开可见
- 开启工具的对话轮次不做逐字流式
- 检索是子串 + 2-gram 的朴素方案，未向量化（数千份文档时会变慢）
- 文件类工具的工作目录默认是 `%APPDATA%\yeccsh\agent_workdir`；凭据类文件、密钥目录与应用数据
  目录已被硬性拒绝，但「手工复制、看不出特征的密钥副本」仍可能被读到（工具默认只读，可整体关闭）
- 开启 `recent_activity` 等工具后，活动日志里的消息正文会进入云端模型上下文；
  可在隐私设置里关闭正文记录，或关闭对应工具
- `run_command` 是真正的命令执行，工作目录只是默认目录，不构成沙箱
- 时间核对需要联网（读取公开站点的 Date 头）；断网时直接使用系统时间
- 若选定「使用网络时间偏移」基准，软件记录的时间会与系统时钟显示不一致
  （那种情况本来就是因为系统时钟不准、又改不动）
- 校正系统时钟需要以管理员身份运行（`以管理员身份运行.bat`），否则会退回网络时间基准
- 在 offscreen / 无桌面会话的环境里，`import wxautox4` 可能长时间不返回（UIA 初始化），
  因此自动化测试不覆盖微信连接，改用假客户端测试业务逻辑
- 备份 zip 不加密（只对 API Key / Telegram `api_hash` 打码），消息正文与知识库原件在内；转发前请自行加密
- 未安装 `pywin32` 时 DPAPI 不可用，Telegram 凭据与配置里的 API Key 都会以明文保存（日志里告警）
- `config.json` 里的密钥用 DPAPI 加密，拷到别的 Windows 账户或另一台电脑上解不开，需要重新填写
- 恢复 API（`restore_config=True`）补回的密钥会短暂以明文写盘，直到下次 `Config` 加载/保存；
  UI 的恢复按钮不走这条路径
- 恢复会跳过 `data/` 之外的条目（含 `telegram.session.enc`），这是有意为之：凭据不进备份也不被恢复覆盖
- 「停止生成」只丢弃结果与后续工具调用，不能中断已发出的 HTTP 请求（请求会在后台自行结束）
- 本地消息分析结果只落盘/进日报，尚未接进 Agent 对话
- 检索仍是子串 + 2-gram，没有向量化或倒排索引
- lint 只在 CI 里跑最小安全集（`ruff check` 的 E9/F63/F7/F82，防语法/未定义名），
  本地可用 `.pre-commit-config.yaml`（ruff `check --fix` + 基础 hooks）：
  先 `pip install -r requirements-dev.txt` 再 `pre-commit install`
- 微信监听只在假客户端上验证过，**没有在真实微信上做端到端实测**；wxautox4 的授权状态也看不到
- 微信/Telegram 下载的图片不会自动清理（`<存储根>\images` 会持续增长）
