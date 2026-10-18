# 下载 / Download

最新版本请到 Releases 页面下载：

- **Windows 安装包**：`yeccsh-setup-<版本>.exe`（按用户安装，无需管理员权限）
- **绿色版**：`yeccsh-portable-<版本>.zip`（解压即用）
- 校验和：同目录的 `SHA256SUMS.txt`

Releases: https://github.com/OWNER/yeccsh/releases/latest

> 把上面的 `OWNER` 换成实际 GitHub 用户名/组织名。

Windows 发行包由 **SignPath Foundation** 提供免费代码签名
（Windows builds are code-signed by the SignPath Foundation；申请审核中，通过后生效）。
安装包与 exe 的签名可用 `signtool verify /pa /v` 或文件属性 → 数字签名 检查。

如果 Windows SmartScreen 仍然提示「未知发布者」，请先核对下载文件的 SHA256 与
`SHA256SUMS.txt` 是否一致；不一致请不要运行。
