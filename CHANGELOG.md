# 更新日志

格式参考 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)，
版本号遵循[语义化版本](https://semver.org/lang/zh-CN/)。

## [0.1.0] - 2026-10-18

首个公开版本：Windows 桌面端个人 AI Agent（Agent 对话 + 本地工具调用 + 微信/Telegram
消息接入 + 知识库 + 工作日志）。

### 新增

- **界面**：按工作项目组织的菜单栏（新建 / 切换 / 重命名 / 删除 / 设置归类关键词 /
  生成本项目日志）、实时时钟、深色 / 浅色主题、可调系统字体与字号、八页设置
  （显示 / 数据 / 模型 / 本地分析 / Telegram / Agent 工具 / 技能 / 工作台）；
  窗口标题与托盘提示显示版本号（`0.1.0`）。
- **首次运行向导**：还没配置模型时启动弹一次，填名称 / 接口地址 / 模型名 / API Key，
  可选是否开启只读工具；点「稍后配置」也会记下 `ui.onboarded=true`，不再反复弹出。
- **诊断包导出**：设置 → 数据设置 → 「导出诊断包…」生成 zip，内含 `environment.txt`、
  `config.redacted.json`（密钥字段清空 + 二次脱敏）、脱敏后的 `logs/*.log` 与
  `manifest.txt`，不含消息、知识库、备份与图片。
- **检查更新**：设置 → 显示设置 → 更新，填 GitHub 仓库后可手动检查，
  也可设启动时检查；只比较版本并提示下载地址，不自动下载/安装。
- **Agent 对话**：多轮上下文、流式逐字输出、停止生成、自动注入知识库检索结果；
  话题与消息全部落盘，重启不丢，删除/清空前提示条数。
- **Agent 工具**：只读工具默认开启（`list_dir`、`read_file`、`search_knowledge`、
  `list_projects`、`recent_activity`）；有副作用工具默认关闭并逐次弹窗确认
  （`write_file`、`run_command`、`send_wechat_message`）；工具轮数、单轮调用数、
  重复调用与输出总量都有配额；工具输出与活动记录先做密钥脱敏。
- **本地模型**：支持 Ollama 与任意 OpenAI 兼容接口（LM Studio、vLLM、llama.cpp server、
  局域网服务器），可配置多个模型并切换当前模型，支持「测试连接」。
- **本地消息分析**：用本机 / 局域网模型生成摘要、要点与待办，结果存到
  `%APPDATA%\yeccsh\data\analysis\`，可随每日工作日志附带生成。
- **Telegram 同步**：走官方 MTProto（Telethon），首次登录填 `api_id` / `api_hash`，
  支持 SOCKS5 / SOCKS4 / HTTP 代理、补同步最近 N 条、按水位线去重。
- **微信接入（可选）**：基于 wxauto 的实时消息、图片显示、文件自动入库、
  按项目关键词归类联系人、新联系人自动建话题，轮询失败自动重建客户端。
- **知识库**：PDF / Word / Excel / PPT / 文本入库时抽取正文建索引，
  按文件名 + 正文检索（中文问句自动 2-gram 拆分），不支持或超限的文档标记「未索引」，
  支持单篇重新抽取与批量重建。
- **自动化**：每日 18:00 工作日志、18:05 自动备份、每周日 18:30 周总结、
  每月末 19:00 月总结；受「技能」开关控制，错过的任务在启动后补做。
- **数据与备份**：备份 zip 包含配置、消息、知识库清单与正文索引，可选包含知识库原件；
  清单与活动日志中的 API Key、Telegram `api_hash`、代理凭据会自动打码。
- **发行**：提供 PyInstaller onedir 绿色版、Inno Setup 按用户安装包（无需管理员权限）、
  `SHA256SUMS.txt` 校验和、GitHub Actions 的 CI 与 tag 发布流程；
  可选代码签名（`build/sign.ps1`，支持 PFX 指纹与 Azure Trusted Signing，
  证书申请见 `docs/SIGNING.md`）。

### 安全

- Telegram 登录凭据使用 Windows DPAPI（`pywin32`）加密存放在
  `%APPDATA%\yeccsh\telegram.session.enc`，不在 `data/` 下，不参与备份与导出；
  `pywin32` 缺失时退回明文存储并在日志中告警。
- 配置里的模型 API Key 与 Telegram `api_hash` 也用 DPAPI 落盘（新增 `yeccsh/secret_store.py`）：
  `config.json` 中是 `dpapi:<base64>`（绑定当前 Windows 用户），内存里仍是明文，调用方不变；
  `Config` 启动时把旧明文配置自动加密写回；`pywin32` 缺失时退回 `plain:<原文>` 并告警一次。
  备份 zip 里这些字段仍然是 `__REDACTED__` 打码。
- 本地消息分析只允许 `127.0.0.1` / `localhost` / `10.x` / `172.16-31.x` / `192.168.x`
  的模型；云端接口即使被设为「当前使用」也拿不到消息正文。
- Agent 文件工具限制在工作目录内，先做路径检查再访问文件系统：UNC 路径与网络映射
  驱动器直接拒绝，越界一律拒绝。
- 不交给模型的内容：应用自身数据目录、日志与图片目录、凭据类文件
  （`.env`、私钥、`.pgpass`、`.netrc`、浏览器 `Login Data`/`Cookies`、
  `.ssh`/`.aws`/`.kube` 等目录、`*.pem|*.key|*.p12|*.kdbx`…），
  以及内容命中密钥形态的文件。
- 有副作用的工具默认关闭，开启后每次执行前弹窗确认，超时按拒绝处理；
  `run_command` 不是沙箱，确认框会明确写出这一点。
- 代理地址中的用户名/密码不写入日志，备份时整段打码、恢复时从当前配置补回。
- 发行版不包含 wxauto4 / wxautox4；PySide6 以 LGPL-3.0 动态链接方式使用，
  详见 `THIRD_PARTY_NOTICES.md`。

### 已知限制

- 扫描版（图片型）PDF 抽不出文字，标记「未索引」，只能按文件名检索。
- 微信监听依赖 wxauto，且要求微信 PC 版本停留在 4.1.8.107；微信自动升级后监听会失效。
  微信主窗口必须保持打开可见，yeccsh 自身可最小化到托盘。
- wxauto 首次加载会初始化 Windows UI Automation，可能耗时一两秒甚至更久
  （被安全软件拦截时更慢），超过 30 秒会提示超时，可手动「重新检测 wxauto」。
- 开启工具调用时，那一轮对话不逐字流式（多轮工具往返所致）。
- 超过 50 MB 的文档不做正文索引（只按文件名检索），避免解析时吃光内存。
- 消息检索是「文件名 + 正文子串 + 中文 2-gram」的朴素方案，未做向量化，
  文档量很大（数千份）时检索会变慢。
- 本地消息分析的结果目前只落盘和生成日报时附带，**没有**接进 Agent 对话。
- 备份 zip 本身**不加密**：只对 API Key / Telegram `api_hash` / 代理凭据打码，
  消息正文与知识库原件都在里面，转发前请自行加密。
- 「停止生成」不会中断已经发出的模型请求，只保证不再渲染、不再执行工具。
- 未安装 `pywin32` 时 DPAPI 不可用，Telegram 凭据与配置里的 API Key 都会以明文保存（日志里有告警）。
- `config.json` 里的密钥用 DPAPI 加密，**拷到别的 Windows 账户或另一台电脑上解不开**，需要重新填写。
- 恢复 API（`restore_config=True`）补回的密钥会短暂以明文写盘，直到下次 `Config` 加载/保存
  才重新加密；UI 的恢复按钮不走这条路径。
