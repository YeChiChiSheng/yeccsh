# yeccsh

类 OpenClaw 的个人 AI Agent 桌面应用（Windows）。

## 已实现

- 顶部按工作项目组织的菜单栏（新建 / 切换 / 重命名 / 删除 / **设置归类关键词** / 生成本项目日志），
  左上角 logo `yeccsh`，实时时钟
- 深色 / 浅色主题切换；字体设置（读取系统已安装字体、下拉预览「你好 Hello」、字号 5–20 磅）
- 设置二级菜单：**显示设置 / 数据设置 / 模型设置 / 技能 / 工作台**
- **Agent 对话**：多轮上下文（可设历史轮数）+ 流式逐字输出 + 自动注入知识库检索结果
- **话题与消息落盘**：所有对话与微信消息写入本地 JSONL，重启不丢；删除/清空前提示条数
- **知识库**：PDF / Word / Excel / PPT / 文本入库时抽取正文并建索引，按文件名 + 正文检索，
  支持「重新抽取正文」；不支持的格式会明确标记为「未索引」
- **定时任务**：每日 18:00 工作日志、每周日 18:30 总结、每月末 19:00 总结；
  受技能开关控制；关机/休眠错过会在启动后自动补做一次
- **备份**：zip 备份（配置里的 API Key 打码）、按日历月保留 1–24 个月、恢复前自动安全备份、
  拒绝备份包里的越界路径（Zip Slip）
- **数据导出**：Markdown（项目→分类活动树 + 话题对话记录，可关闭后者）
- **存储位置可配置**：日志/图片默认 `D:\yeccsh`，目录不可写时自动回退到 `%APPDATA%\yeccsh\storage`
- **隐私开关**：可关闭活动日志中的消息正文记录
- **统一日志**：`<存储根>\logs\yeccsh.log`（5 MB 轮转、保留 5 份），未捕获异常也会记录
- 系统托盘驻留、单实例运行
- 本地模型接入：Ollama；厂商接入：OpenAI 兼容 API；可配置多个模型并指定当前使用

## 微信接入

微信消息实时读取、图片显示、「我发给谁」、文档自动入库、联系人按项目归类（按项目关键词）、
新联系人自动建话题。

- 免费版：`pip install wxauto4`（微信 PC 4.1.8 及以下）
- Plus 版：`pip install wxautox4`，需到 [wxauto.org](https://wxauto.org) 购买激活码后
  执行 `wxautox4 auth activate 激活码`

安装并登录「微信 PC 版」后，在软件内点「启动微信监听」。详见 `requirements-wechat.txt`。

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
- 仅**删除类操作**弹确认：删除项目、删除话题、清空对话记录、删除知识库文档、删除备份、恢复数据。
- 需要系统级权限时，双击 `以管理员身份运行.bat`（会弹一次 UAC）。

## 隐私说明

- 活动日志默认记录消息正文（用于生成日报/周报），可在 设置 → 数据设置 关闭，
  关闭后只记录联系人与字数。
- 模型 API Key 以明文保存在本地 `config.json`，**备份与导出文件中不含明文密钥**。

## 已知限制

- 扫描版（图片型）PDF 抽不出文字，会在知识库列表标记「未索引」，只能按文件名检索。
- 微信监听依赖 wxauto，且要求微信 PC 版本停留在 **4.1.8.107**；微信自动升级后监听会失效。
  微信主窗口必须保持打开可见（不能最小化到托盘），yeccsh 自身可最小化。
- 旧版本（消息落盘之前）已存在的话题没有历史消息记录，只有新消息会入库。

## 自检

```bat
.venv\Scripts\python.exe -m compileall -q yeccsh app.py
```

启动后检查 `<存储根>\logs\yeccsh.log`，正常启动会看到「yeccsh 启动完成」且没有 ERROR。
