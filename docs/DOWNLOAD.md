# 下载 / Download

最新版本请到 Releases 页面下载：

- **Windows 安装包**：`yeccsh-setup-<版本>.exe`（按用户安装，无需管理员权限）
- **绿色版**：`yeccsh-portable-<版本>.zip`（解压即用）
- 校验和：同目录的 `SHA256SUMS.txt`

Releases: https://github.com/YeChiChiSheng/yeccsh/releases/latest

便携版请完整解压，运行 `yeccsh.exe`。本机 MCP 客户端会按需启动 `yeccsh-mcp.exe`。两个程序共用同目录的 `_internal`。

代码签名取决于构建时是否配置证书。可通过文件属性中的「数字签名」检查。请用 `Get-FileHash -Algorithm SHA256` 核对下载文件与 `SHA256SUMS.txt`，校验不一致时请勿运行。校验文件中以 `yeccsh/` 开头的两项对应便携版解压目录中的两个程序。
