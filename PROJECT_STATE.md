# yeccsh 项目状态

当前源码版本为 **0.2.1**，版本号取自 [yeccsh/__init__.py](yeccsh/__init__.py)。桌面端运行于 Windows，使用 Python 3.13、PySide6 和 APScheduler。

## 功能与入口

- **桌面端**　`python app.py` 启动单实例应用。支持首次配置向导、深浅主题、字体设置、系统托盘和更新检查。窗口、托盘和安装包共用应用图标。
- **对话与工作记录**　按项目和话题组织消息，可连接 Ollama 或 OpenAI 兼容接口。支持多轮历史、流式显示、停止生成、工具调用和 Markdown 导出。定时任务生成日报、周报、月报，并执行备份和清理。
- **知识库**　按文件名与正文检索 PDF、Office 文档和文本。聊天自动引用和知识库工具默认检索当前项目，可在「设置 → Agent 工具」调整检索范围或关闭自动引用。
- **消息接入**　微信和 Telegram 监听默认关闭。支持按项目关键词归类、Telegram 历史补同步及微信文件入库。「本地分析」只使用本机或局域网模型。
- **外部 MCP 工具**　在「设置 → MCP 服务」添加本地 stdio 程序或 Streamable HTTP 服务，测试连接后逐项授权。每次调用前需确认。网络地址要求 HTTPS，本机回环地址也可使用 HTTP。
- **本机 MCP 服务**　客户端可启动 `python -m yeccsh.mcp_server` 或打包后的 `yeccsh-mcp.exe`。共享默认关闭。启用知识库和本机共享、选定项目后，可通过 stdio 调用 `list_projects` 和 `search_knowledge`。服务逐次检查授权，仅提供已共享项目的名称、标识、文档标题与摘录。

## 数据与恢复

默认数据根目录为 `%APPDATA%\yeccsh`。`config.json` 保存设置，`data\` 保存消息、活动日志、知识库与分析结果。备份默认写入 `backups\`，日志和图片默认写入 `storage\`。两处位置均可在「设置 → 数据设置」修改。

- ZIP 备份默认未加密，可开启 AES-256。加密后文件名仍可见，旧备份仍需原密码。配置副本会移除 MCP 设置和备份密码，遮蔽模型密钥等凭据。Telegram 登录会话不进入备份。
- 从界面恢复时，程序先校验并暂存文件，再备份当前数据。恢复会覆盖备份中对应的数据文件，补回缺失项目与话题，保留本机模型、授权与偏好。替换失败时尝试回滚。
- Windows DPAPI 保护本机凭据。保存备份密码、MCP 令牌和启动参数必须能使用 DPAPI。其他凭据默认允许在系统加密不可用时退回明文，可在数据设置中禁止。更换 Windows 账户或电脑后可能需要重新填写凭据。
- 诊断包包含环境信息、脱敏配置、脱敏日志与清单，排除消息库、知识库、备份和图片。分享前仍应检查日志中的个人信息。

## 已知限制

- 扫描版 PDF 无 OCR，超过 50 MB 的文件跳过正文索引。检索使用关键词和中文二元分词，大型知识库的搜索耗时会随文档量增加。
- 普通对话使用云端模型时，知识库摘录和工具返回内容可能发给模型。写文件、执行命令和发送微信消息默认关闭，开启后逐次确认。命令可以访问工作目录之外的内容。
- 停止生成会丢弃迟到的回复，已发出的模型 HTTP 请求可能继续运行。取消等待或超时后，外部 MCP 操作可能已经执行，重试前应核实结果。
- 微信接入依赖另行安装的 wxauto 组件及兼容的微信 PC 客户端。模拟测试无法确认真实客户端版本和授权状态。监听下载的图片需自行清理。

## 验证入口

在仓库根目录使用已激活的 Python 3.13 虚拟环境，安装依赖并运行与 CI 对应的检查。

```powershell
python -m pip install -r requirements.txt -r requirements-dev.txt
python -m compileall -q yeccsh app.py tests
python -m ruff check .
python -m pytest -q
```

界面测试默认使用 Qt 离屏平台。可单独运行以下回归测试，覆盖对话、设置、数据恢复和 MCP 授权。

```powershell
python -m pytest tests/test_ui.py tests/test_backup.py tests/test_backup_ui.py
python -m pytest tests/test_mcp_client.py tests/test_mcp_server.py tests/test_knowledge.py
```

[构建脚本](build/build.ps1) 使用 PyInstaller 打包桌面端与 MCP 服务端。已有构建产物时，可用临时数据单独验证服务端握手、检索和撤销授权。

```powershell
python -B -X utf8 scripts/check_mcp_build.py dist/yeccsh/yeccsh-mcp.exe
```
