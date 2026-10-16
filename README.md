# yeccsh

类 OpenClaw 的个人 AI Agent 桌面应用（Windows）：Agent 对话 + 本地工具调用 + 微信消息接入 + 知识库 + 工作日志。

## 已实现

**界面与个性化**
- 顶部按工作项目组织的菜单栏（新建 / 切换 / 重命名 / 删除 / 设置归类关键词 / 生成本项目日志），
  左上角 logo `yeccsh`，实时时钟
- 深色 / 浅色主题；系统字体与字号（5–20 磅，下拉预览「你好 Hello」）
- 设置六页：显示设置 / 数据设置 / 模型设置 / **Agent 工具** / 技能 / 工作台

**Agent 对话**
- 多轮上下文（历史轮数可调 0–50）+ 流式逐字输出 + 自动注入知识库检索结果
- **工具调用**：模型可主动查看你的本地文件、知识库与活动记录，多轮往返直到给出答案
- 话题与消息全部落盘，重启不丢；删除/清空前提示条数

**Agent 工具（可在设置里逐项开关）**
- 只读（默认开启）：`list_dir`、`read_file`、`search_knowledge`、`list_projects`、`recent_activity`
- 有副作用（默认**关闭**，开启后每次执行前弹窗确认）：`write_file`、`run_command`、`send_wechat_message`
- 文件类工具只能在工作目录内操作（默认用户主目录，可改），越界直接拒绝
- 工具调用过程以灰色小字留在对话记录里，但不进入发给模型的历史上下文

**知识库**
- PDF / Word / Excel / PPT / 文本入库时抽取正文并建索引；按文件名 + 正文检索
  （中文问句自动做 2-gram 拆分，整句提问也能命中）
- 不支持的格式会明确标记「未索引」，支持右键「重新抽取正文」和批量「重建全部未索引文档」

**自动化**
- 每日 18:00 工作日志、18:05 自动备份、每周日 18:30 周总结、每月末 19:00 月总结
- 全部受「技能」开关控制；关机/休眠错过的会在启动后补做（含刷新昨天的日报以纳入晚间活动）
- 微信：实时消息、图片显示、「我发给谁」、文件自动入库、按项目关键词归类联系人、新联系人自动建话题

**数据与安全**
- 备份 zip（配置里的 API Key 打码）、按日历月保留 1–24 个月、恢复前自动安全备份、
  拒绝越界路径（Zip Slip）、恢复后自动刷新界面
- 存储位置可配置：日志/图片默认 `D:\yeccsh`，目录不可写自动回退
- 隐私开关：可关闭活动日志中的消息正文记录
- 统一日志 `<存储根>\logs\yeccsh.log`（5 MB × 5 轮转），未捕获异常也记录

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

206 个用例，全部在临时目录里跑，**不会碰你的真实数据**（不读写 `%APPDATA%\yeccsh` 与 `D:\yeccsh`），
Qt 部分跑在 offscreen 平台，不会弹窗。覆盖：配置损坏保护、消息落盘与缓存一致性、
知识库索引与中文检索、备份脱敏与路径安全、活动日志归档幂等、定时任务补做、
微信内容类型与归类、流式解析（含代理返回 HTML 的错误路径）、工具层路径安全与确认、
以及主窗口的流式状态机与工具调用循环。

## 微信接入

- 免费版：`pip install wxauto4`（微信 PC 4.1.8 及以下）
- Plus 版：`pip install wxautox4`，需到 [wxauto.org](https://wxauto.org) 购买激活码后
  执行 `wxautox4 auth activate 激活码`

安装并登录「微信 PC 版」后，在软件内点「启动微信监听」（没装时按钮会变成「重新检测 wxauto」，
装完不必重启）。详见 `requirements-wechat.txt`。

## 数据位置

| 内容 | 位置 |
| --- | --- |
| 配置 / 模型密钥 | `%APPDATA%\yeccsh\config.json` |
| 话题消息 | `%APPDATA%\yeccsh\data\messages.jsonl` |
| 活动记录 | `%APPDATA%\yeccsh\data\activity.jsonl`（超 8 MB 按月归档到 `data\archive`） |
| 知识库原件 / 索引文本 | `%APPDATA%\yeccsh\data\knowledge`、`data\knowledge_text` |
| 备份 | `%APPDATA%\yeccsh\backups`（可在设置中改） |
| 日志 / 图片 | `D:\yeccsh\logs`、`D:\yeccsh\images`（可在设置中改） |

## 权限与确认策略

- 普通操作（读取、保存、监听、备份等）**不询问**，静默执行。
- 删除类操作弹确认：删除项目、删除话题、清空对话记录、删除知识库文档、删除备份、恢复数据。
- Agent 的**有副作用工具**每次执行都单独弹确认（默认按钮是「否」）。
- 需要系统级权限时，双击 `以管理员身份运行.bat`（会弹一次 UAC）。

## 隐私说明

- 活动日志默认记录消息正文（用于生成日报/周报），可在 设置 → 数据设置 关闭，
  关闭后只记录联系人与字数。
- 模型 API Key 以明文保存在本地 `config.json`，**备份与导出文件中不含明文密钥**。
- Agent 工具默认只有只读权限；`run_command` / `write_file` / `send_wechat_message` 需手动开启并逐次确认。

## 已知限制

- 扫描版（图片型）PDF 抽不出文字，会在知识库列表标记「未索引」，只能按文件名检索。
- 微信监听依赖 wxauto，且要求微信 PC 版本停留在 **4.1.8.107**；微信自动升级后监听会失效。
  微信主窗口必须保持打开可见（不能最小化到托盘），yeccsh 自身可最小化。
- wxauto 首次加载会初始化 Windows UI Automation，可能需要一两秒甚至更久（被安全软件拦截时更慢）。
  这段时间界面显示「微信监听：检测中…」但**不会卡住窗口**；超过 30 秒会提示超时，可稍后点「重新检测 wxauto」。
- 开启工具调用时，那一轮对话不逐字流式（多轮工具往返的原因）。
- 消息检索是「文件名 + 正文子串 + 中文 2-gram」的朴素方案，未做向量化；
  文档量很大（数千份）时检索会变慢。

## 自检

```bat
.venv\Scripts\python.exe -m compileall -q yeccsh app.py
.venv\Scripts\python.exe -m pytest
```

启动后检查 `<存储根>\logs\yeccsh.log`，正常启动会看到「yeccsh 启动完成」且没有 ERROR。
