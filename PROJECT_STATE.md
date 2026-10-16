# yeccsh 项目状态存档

## 基本信息
- 项目路径：`C:\Users\LFY13\yeccsh`
- 技术栈：Python 3.13.13 + PySide6 6.11.2 + APScheduler 3.11.3
- 虚拟环境：`.venv`（依赖锁定在 `requirements.txt`、`requirements-wechat.txt`）
- 启动：`启动.bat`（普通）、`以管理员身份运行.bat`（UAC 提权）、`python app.py --debug`（调试）
- 版本控制：git 仓库（2026-10-17 首次提交）

## 架构
`app.py`（入口：单实例 → 读配置 → 定位存储根 → 初始化日志 → 应用主题 → 构建服务与窗口）
→ `yeccsh/ui/`（main_window、settings_dialog、theme）
→ `yeccsh/services/`（backup、knowledge、extract、messages、models、scheduler、summarize、wechat、activity、fonts）
→ `yeccsh/paths.py`（数据/存储路径）+ `yeccsh/config.py`（配置）+ `yeccsh/logging_setup.py`（日志）

## 数据位置
- 配置 / 知识库 / 消息 / 备份：`%APPDATA%\yeccsh`
  - 消息：`data\messages.jsonl`（按会话分组，字段白名单）
  - 活动日志：`data\activity.jsonl`（超 8 MB 按月归档到 `data\archive`）
  - 知识库原件：`data\knowledge`；抽取的正文：`data\knowledge_text\<doc_id>.txt`
- 日志 / 图片：默认 `D:\yeccsh`，可在 设置 → 数据设置 修改；
  目录不可写时自动回退 `%APPDATA%\yeccsh\storage`（启动时托盘提示）
- 日志文件：`<存储根>\logs\yeccsh.log`（RotatingFileHandler 5 MB × 5）

## 已实现功能
- 主窗口：顶部项目菜单栏（logo / 项目切换 / 归类关键词 / 项目日志 / 时钟 / 设置）
- 主题：深色/浅色；字体：系统字体枚举、预览、字号 5–20 磅
- 设置页：显示 / 数据 / 模型 / 技能 / 工作台
- 数据：备份、恢复（恢复前安全备份）、保留 1–24 日历月、备份位置、存储位置、
  隐私开关、Markdown 导出（活动树 + 对话记录）、删除备份
- 模型：Ollama + OpenAI 兼容 API，多配置、★ 当前使用、测试连接、
  流式输出开关、历史轮数（0–50）
- Agent 对话：多轮上下文 + 流式逐字 + 知识库片段注入；失败显示在对话区与状态栏
- 话题/消息：JSONL 落盘、条数显示、清空、删除（含消息）、切换项目/重启后回填渲染
- 知识库：入库即抽正文建索引（pypdf / python-docx / openpyxl / python-pptx）、
  文件名 + 正文检索（token 拆分、对数加权、片段）、重新抽取、删除同步清理
- 定时任务：每日 18:00 / 每周日 18:30 / 每月末 19:00；技能开关实时增删任务；
  启动后补做错过的当日日志、本周周报、上月月报
- 备份：zip（配置中 API Key 打码为 `__REDACTED__`）、拒绝越界路径、
  恢复配置时自动回填现有密钥、按日历月清理
- 微信：消息监听（`GetNextNewMessage` 轮询）、图片显示、文件自动入库（跳过图片）、
  联系人按项目关键词归类、新联系人自动建话题、归类变化时话题迁移而非重建、
  连续失败会在界面显示「异常」而不是静默
- 隐私：活动日志正文记录可关闭；备份/导出不含明文密钥
- 日志：所有 `except` 都有明确记录（不再静默 pass）；未捕获异常进日志

## 当前配置（用户环境）
- 模型：`api.deepseek`（OpenAI 兼容，`https://api.deepseek.com`，模型 `deepseek-v4-pro`）
  —— 已通过 `/models` 接口核验该模型可用
- 微信：wxautox4 Plus 已激活，微信 PC 4.1.8.107；`wechat.enabled = true`（启动即监听）
- 存储根：`D:/yeccsh`；主题 light；字体 Microsoft YaHei 10 磅
- 话题 31 个（消息落盘功能是在此之后加入的，这些话题没有历史消息）

## 关键文件
- 入口：`app.py`
- UI：`yeccsh/ui/main_window.py`、`settings_dialog.py`、`theme.py`
- 服务：`services/wechat.py`、`knowledge.py`、`extract.py`、`messages.py`、`models.py`、
  `backup.py`、`scheduler.py`、`summarize.py`、`activity.py`、`fonts.py`
- 基础设施：`yeccsh/paths.py`、`config.py`、`logging_setup.py`
- 文档：`README.md`、`PROJECT_STATE.md`、`requirements-wechat.txt`

## 已知限制
- 扫描版 PDF 无法抽取正文 → 知识库标记「未索引」，可右键「重新抽取正文」
- 微信接入依赖 wxauto 与微信 PC 4.1.8.107；微信升级需等 wxauto 适配
- 微信主窗口必须保持打开可见；wxauto 的文档自动下载能力受其版本限制
- 消息检索是子串匹配，未做向量化（文档量大时检索质量有限）
- 对话未做工具调用/执行层，仍是「带知识库的问答」，不是能操作本地文件的 Agent

## 验证方式
- `python -m compileall -q yeccsh app.py` 编译检查
- 启动后看 `<存储根>\logs\yeccsh.log`，应出现「yeccsh 启动完成」且无 ERROR
- 交互自检：新建话题 → 发消息 → 重启应用 → 消息仍在；导入 PDF/DOCX → 内容检索能命中
