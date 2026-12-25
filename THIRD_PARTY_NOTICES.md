# 第三方组件与许可证（THIRD-PARTY NOTICES）

yeccsh 使用下列第三方组件。本文件随绿色版（`dist/yeccsh/`）与安装包一同分发。
许可证和版权声明位于 `third_party/` 目录。

## 运行时依赖

| 组件 | 版本 | 许可证 | 用途 |
| --- | --- | --- | --- |
| PySide6（含 shiboken6、Qt 6 运行时） | 6.11.2 | LGPL-3.0-only 或 GPL-2.0/3.0（本项目选择 **LGPL-3.0** 路径） | 图形界面、Qt 运行时 |
| APScheduler | 3.11.3 | MIT | 定时任务（日报、备份、周/月总结） |
| pypdf | 6.21.0 | BSD-3-Clause | PDF 正文抽取 |
| python-docx | 1.2.0 | MIT | Word 正文抽取 |
| openpyxl | 3.1.5 | MIT | Excel 正文抽取 |
| python-pptx | 1.0.2 | MIT | PowerPoint 正文抽取 |
| Telethon | 1.45.0 | MIT | Telegram MTProto 消息同步 |
| python-socks | 3.1.1 | Apache-2.0 | Telethon 的 SOCKS/HTTP 代理支持 |
| PySocks | 1.7.1 | BSD | 旧版 Telethon 的代理兼容回退 |
| pywin32 | 312 | PSF-2.0 | Windows DPAPI 凭据保护及 MCP 的 Windows 支持 |
| MCP Python SDK（mcp） | 1.30.0 | MIT | MCP 客户端与本机只读服务端 |
| HTTPX | 0.28.1 | BSD-3-Clause | 连接远程 MCP 服务器 |
| pyzipper | 0.4.0 | MIT，另附 Python 许可 | 读写 AES 加密 ZIP 备份 |
| PyCryptodome（pycryptodomex） | 3.24.2 | BSD-2-Clause 和公有领域 | 为 pyzipper 提供加密算法 |

## 许可证文件

- [LGPL-3.0](third_party/LGPL-3.0.txt) 包含 Qt 与 PySide6 适用的 LGPL 许可。
- [其他运行时许可](third_party/OTHER-LICENSES.txt) 包括 MIT、BSD、Apache-2.0 和 PSF 许可。
- [MCP 与备份依赖许可](third_party/MCP-BACKUP-LICENSES.txt) 汇总本机 Windows Python 3.13
  构建环境中 MCP、HTTPX、pyzipper 及其依赖的版本、许可证与作者声明。
  其中 pywin32 的许可已收录在上一个文件中。部分依赖可能未打入发行版，间接依赖版本随构建环境而异。

certifi 的根证书包按 [Mozilla 公共许可证 2.0](https://mozilla.org/MPL/2.0/) 分发。
其源码可从 [certifi 发布页](https://pypi.org/project/certifi/2026.7.22/#files) 下载。

## PySide6 / Qt 的 LGPL-3.0 合规说明

1. **使用方式**：本项目按 LGPL-3.0 的条款使用 PySide6 与 Qt 6，不按 GPL 路径分发，
   也未购买 Qt 商业许可。
2. **动态链接**：发行版为 PyInstaller **onedir** 形式，Qt 库（`Qt6Core.dll`、
   `Qt6Gui.dll`、`Qt6Widgets.dll` 等）与 PySide6 模块以独立 DLL/PYD 文件存在，
   应用通过动态链接调用它们，未做静态链接，也未对 Qt/PySide6 做任何修改。
3. **用户可替换 Qt 库**：安装目录（默认 `%LOCALAPPDATA%\Programs\yeccsh`）内不含任何
   完整性校验或签名强制。用户可以用自己编译或从 Qt/PySide6 官方获取的、ABI 兼容的
   Qt 库替换同目录下的对应 DLL，无需重新编译 yeccsh。
4. **源码获取**：PySide6 源码见 <https://code.qt.io/cgit/pyside/pyside-setup.git/>，
   Qt 源码见 <https://download.qt.io/official_releases/qt/>。如需本项目使用的
   PySide6 6.11.2 对应的确切源码包，可通过上述渠道获取相同版本。
5. **许可证全文**：LGPL-3.0 全文随包分发于 `third_party/LGPL-3.0.txt`；
   安装包会把它释放到安装目录，绿色版中它位于 `third_party/` 子目录。
6. 若你不能接受 LGPL-3.0 的条款，可向 Qt 公司购买商业许可后自行替换 Qt 库；
   本项目的 MIT 代码本身不受影响。

## 可选组件（不随包分发）

- **wxauto4**（免费版）与 **wxautox4**（Plus 版）是微信 UI 自动化的可选组件，
  **不在** `requirements.txt`、`pyproject.toml` 依赖或发行版产物中。需要微信接入的用户
  需自行安装，并自行遵守其许可证；Plus 版为商业授权，需向作者购买激活码。
  未安装时微信监听功能不可用，其余功能不受影响。
- 本地模型（Ollama / LM Studio / vLLM 等）与云端模型 API 均为用户自行配置的外部服务，
  不属于本发行版的一部分。
