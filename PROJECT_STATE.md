# yeccsh 项目状态存档

## 基本信息
- 项目路径：`C:\Users\LFY13\yeccsh`
- 技术栈：Python 3.13.13 + PySide6 6.11.2 + APScheduler 3.11.3
- 虚拟环境：`.venv`（运行依赖 `requirements.txt`，测试依赖 `requirements-dev.txt`）
- 启动：`启动.bat`（普通）、`以管理员身份运行.bat`（UAC 提权）、`python app.py --debug`（调试）
- 版本控制：git 仓库（`main` 分支）

## 架构
- 入口：`app.py`（单实例 → 读配置 → 定位存储根 → 初始化日志 → 主题 → 服务与窗口）
- UI：`yeccsh/ui/`（`main_window.py`、`settings_dialog.py`、`analysis_page.py`、`telegram_page.py`、`theme.py`）
- 服务：`yeccsh/services/`
  - `messages.py` 话题消息落盘（按会话惰性缓存）
  - `knowledge.py` 知识库清单 + 索引 + 检索（中文 2-gram）
  - `extract.py` PDF/Word/Excel/PPT/文本正文抽取
  - `analyzer.py` 本地消息分析（只用本机/局域网模型，硬性拒绝云端）
  - `telegram.py` Telegram 消息同步（官方 MTProto 协议，走 Telethon；含 DPAPI 凭据存储）
  - `tools.py` Agent 工具执行层（路径沙箱、开关、跨线程确认）
  - `clock.py` 时间校准（时间基准 / 启动核对 / 系统时钟校正）
  - `models.py` Ollama / OpenAI 兼容 API（流式 + tool_calls 解析）
  - `backup.py` 备份/恢复/清理/导出、`scheduler.py` 定时任务与补做
  - `summarize.py` 日报周报月报、`activity.py` 活动日志与按月归档
  - `wechat.py` 微信监听与文件入库、`fonts.py` 系统字体枚举
- 基础设施：`yeccsh/paths.py`、`config.py`、`logging_setup.py`
- 测试：`tests/`（381 个用例，`pytest.ini` 配置 `pythonpath=.`）

## 数据位置
- 配置 / 知识库 / 消息 / 备份：`%APPDATA%\yeccsh`
  - 消息：`data\messages.jsonl`（字段白名单，按会话分组）
  - 活动日志：`data\activity.jsonl`（超 8 MB 按月归档到 `data\archive`，归档去重幂等）
  - 知识库原件：`data\knowledge`；抽取正文：`data\knowledge_text\<doc_id>.txt`
  - 本地分析结果：`data\analysis\*.md`
- Telegram 登录凭据：`%APPDATA%\yeccsh\telegram.session.enc`（DPAPI 加密，**刻意放在 data/ 之外**，
  因此不会被备份或导出）
- 日志 / 图片：默认 `D:\yeccsh`，可在 设置 → 数据设置 修改；不可写自动回退 `%APPDATA%\yeccsh\storage`
- 日志文件：`<存储根>\logs\yeccsh.log`（RotatingFileHandler 5 MB × 5）

## 已实现功能
- 主窗口：项目菜单栏（切换/新建/重命名/删除/归类关键词/项目日志）、时钟、设置
- 主题（深/浅）与系统字体、字号
- 设置六页：显示 / 数据 / 模型 / Agent 工具 / 技能 / 工作台
- Agent 对话：多轮上下文 + 流式 + 知识库注入 + **工具调用循环**
- Agent 工具：
  - 只读（默认开）`list_dir` `read_file` `search_knowledge` `list_projects` `recent_activity`
  - 有副作用（默认关，逐次确认）`write_file` `run_command` `send_wechat_message`
  - 工作目录沙箱（默认用户主目录），越界拒绝；轮数上限默认 5
  - 工具过程以 `direction="tool"` 落盘，不进入发给模型的上下文
- 话题/消息：JSONL 落盘、条数显示、清空（流式重写磁盘）、删除、重启回填
- 知识库：入库即抽正文建索引、文件名+正文检索（中文 2-gram）、重新抽取、批量重建、清单损坏留档重建、旧条目自动迁移
- 定时任务：18:00 日报、18:05 自动备份、周日 18:30 周报、月末 19:00 月报；技能开关实时增删；
  启动后补做（含回溯 7 天缺失日报 + 刷新昨天日报以纳入晚间活动）
- 备份：zip（API Key 打码 `__REDACTED__`）、`.part` 原子改名、拒绝 Zip Slip 变体（`..`/盘符/UNC/ADS/保留设备名/尾随点/控制字符）、恢复报告、恢复后自动 reload
- 隐私：活动日志正文记录可关闭；日志/导出不含明文密钥
- 时间校准：软件内时间基准默认**跟随系统时间**（记录与系统时钟一致）；启动时后台读网络
  标准时间核对本机时钟，偏差超过阈值（默认 60 秒）就调用 Windows 时间服务校正系统时钟
  （需管理员权限）；校正失败自动退回网络时间偏移，保证记录与日报日期不出错；
  也可在设置里手动选「使用网络时间偏移」（完全不碰系统时钟）；
  设置 → 数据设置 → 时间校准 可查看基准/偏差/来源并手动核对
- 微信：`GetNextNewMessage` 轮询（兜底取尾部）、内容类型按类名判定、图片在监听线程下载、
  联系人按项目关键词归类（话题迁移而非重建）、失败状态在界面暴露、监听线程唯一性保护

## 当前配置（用户环境）
- 模型：`api.deepseek`（`https://api.deepseek.com`，模型 `deepseek-v4-pro`，已通过 `/models` 核验可用）
- 微信：wxautox4 Plus 已激活，微信 PC 4.1.8.107；`wechat.enabled = true`（启动即监听）
- 存储根：`D:/yeccsh`；主题 light；字体 Microsoft YaHei 10 磅
- 话题 31 个（这些是消息落盘功能之前创建的，没有历史消息）
- Agent 工具：默认只读开启、写类关闭

## 验证方式
1. `python -m compileall -q yeccsh app.py tests`
2. `python -m pytest`（338 项，全部隔离在临时目录与 offscreen Qt 平台）
3. 启动后看 `<存储根>\logs\yeccsh.log`：应看到「yeccsh 启动完成」与「时间已核对」且无 ERROR
4. 交互自检：新建话题 → 发消息 → 重启 → 消息仍在；导入 PDF/DOCX → 内容检索命中；
   开启 `read_file` 后让模型「读一下工作目录里的 xxx」

## 已知限制
- 扫描版 PDF 无法抽取正文 → 知识库标记「未索引」
- 超过 50 MB 的文档不做正文索引；无 BOM 的 UTF-16 文本无法识别编码（同样标记「未索引」）
- 微信接入依赖 wxauto 与微信 PC 4.1.8.107；微信升级需等 wxauto 适配
- 微信主窗口必须保持打开可见
- 开启工具的对话轮次不做逐字流式
- 检索是子串 + 2-gram 的朴素方案，未向量化（数千份文档时会变慢）
- 文件类工具的工作目录默认是用户主目录；凭据类文件、密钥目录与应用数据目录已被硬性拒绝，
  但「手工复制、看不出特征的密钥副本」仍可能被读到（工具默认只读，可整体关闭）
- `run_command` 是真正的命令执行，工作目录只是默认目录，不构成沙箱
- 时间核对需要联网（读取公开站点的 Date 头）；断网时直接使用系统时间
- 若选定「使用网络时间偏移」基准，软件记录的时间会与系统时钟显示不一致
  （那种情况本来就是因为系统时钟不准、又改不动）
- 校正系统时钟需要以管理员身份运行（`以管理员身份运行.bat`），否则会退回网络时间基准
- 在 offscreen / 无桌面会话的环境里，`import wxautox4` 可能长时间不返回（UIA 初始化），
  因此自动化测试不覆盖微信连接，改用假客户端测试业务逻辑
