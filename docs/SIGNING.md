# 代码签名指南

yeccsh 的签名是**可选**步骤：有证书就签，没有证书构建照样成功，只是产物未签名。

- 本地：`build\build.ps1` / `build\sign.ps1`
- CI：`.github/workflows/release.yml`，没配签名 secret 时所有签名步骤自动跳过，release 不会因此失败

这份文档写给个人开发者和开源项目：证书怎么选、要花多少钱、拿到证书后怎么在 5 分钟内接上。

---

## 1. 代码签名解决什么，不解决什么

**能解决的：**

- **SmartScreen 警告**：未签名（或新证书签名）的 exe 下载后运行会弹「Windows 已保护你的电脑」。签名是消除这类警告的前提，EV 证书或云签名服务能立即建立信任。
- **防篡改**：签名覆盖文件内容，改动任何一个字节签名即失效。用户和 SmartScreen 都能看出「这个 exe 不是原作者发的」。
- **身份可追溯**：证书上的主体名（个人姓名或公司名）显示在 UAC 和文件属性的「数字签名」页里，中间人替换下载文件的成本和风险都变高。
- **部分杀软/企业的白名单策略**：不少 EDR 策略对「有有效签名的未知程序」放行更宽松。

**不能解决的：**

- **不能保证不被杀软误报**。PyInstaller 打包的 exe 本身是误报高发形态（自解压、加载 Python 运行时），签名不改变这一点；需要的话得向厂商逐个提交申诉。
- **OV 证书也需要积累信誉**。刚签发的 OV 证书没有下载量背书时，SmartScreen 仍可能提示「未知发布者」，通常要几百到几千次干净下载后才转好。只有 EV（或 Azure Trusted Signing 这类可信服务）能绕过这个爬坡期。
- **不能防作者自己作恶**，也不能让用户免于「你信任发布者」这个前提。

---

## 2. 证书类型与 2023 年后的硬性变化

| 类型 | 验证内容 | SmartScreen | 私钥形态 |
| --- | --- | --- | --- |
| OV（Organization Validation） | 组织或个人身份、电话/地址核验 | 需要积累信誉，起步可能仍告警 | 硬件令牌 / HSM / 云签名 |
| EV（Extended Validation） | OV + 更严格的实体核验（成立年限、面签等） | 通常立即信任 | 硬件令牌 / HSM / 云签名 |

**关键变化：2023-06 起，CA/B Forum 要求代码签名私钥必须存放在 FIPS 140-2 Level 2 及以上的硬件里**（USB 令牌、HSM 或云签名服务）。也就是说：

- 新签发的 OV/EV 证书**不再提供可以直接下载的 `.pfx` 文件**，你拿到的是一个 U 盘样子的令牌，或者一个云端签名账户。
- 老证书（2023-06 之前签发）在有效期内仍可继续用 PFX 方式，但续费换证后就没了。
- 因此本文档里 **PFX 方式主要是给「旧证书 / 云签名服务导出的临时凭据 / 内部测试」用的**，新证书大概率要走指纹（令牌插在本机）或云签名（Azure Trusted Signing）。脚本两种都支持，不用改代码。

---

## 3. 可行路径与大致成本/门槛（2026 年现状，价格以官方页面为准）

### 3.1 开源项目（首选这两条）

| 渠道 | 成本 | 门槛 | 备注 |
| --- | --- | --- | --- |
| **SignPath.io Foundation** | 对符合条件的 OSS **免费** | 项目开源、有公开仓库和维护记录，需申请审核 | 提供 GitHub Action，签名在云端完成，不需要你买令牌；签名主体显示 SignPath Foundation |
| **Certum Open Source Code Signing** | 便宜（几十欧/年量级） | 需提供 OSS 项目证明（仓库地址、LICENSE） | Certum 是 CA/B Forum 成员，证书 Windows 可识别；现在多为云签名或令牌交付 |
| **Azure Trusted Signing** | 按月计费（很低） | 需 Azure 订阅 + 身份/组织资质审核；个人身份要求有一定历史（具体以微软页面为准） | 微软自家服务，SmartScreen 信任度好；本仓库 CI 已内置这条路径 |

> Azure Trusted Signing 对个人开发者的资格条件（例如身份证明、账户历史）微软改过几次，申请前一定先看官方文档的当前要求，不要照搬旧教程。

### 3.2 商业/个人购买 OV / EV

Sectigo、DigiCert、SSL.com、GlobalSign 等都可以直接买：

- **OV 代码签名**：约 **$200–400/年**，需要营业执照（企业）或个人身份材料（个人开发者部分 CA 支持），交付形式是硬件令牌（邮寄）或云签名账户。
- **EV 代码签名**：更贵（通常 $300–600+/年），核验更严（可能要求视频面签、公司成立证明），换来的是一段时间内更好的 SmartScreen 表现。
- 令牌邮寄一般 3–10 个工作日，别等到发版前一周才买。

### 3.3 国内 CA / 代理商

国内有代理商转售代码签名证书，价格和发票都方便，但要注意：

- 确认是 **CA/B Forum 成员**签发的证书（Sectigo/DigiCert 等根证书 Windows 自带信任），否则用户机器上会显示「证书不受信任」。
- 分清「代码签名证书」和「SSL 证书」，也别买成「软件著作权登记」之类的周边服务。
- 警惕超低价「签名服务」：让你把 exe 上传给别人代签，等于把私钥使用权和发布身份交出去，不建议。

---

## 4. AI 不能代办的部分

证书申请这一段**只能你本人完成**，我（或任何自动化脚本）做不了：

- 需要提交身份/企业材料（营业执照、法人身份、个人证件）
- 需要人工核验：电话回访、视频面签、有时要求公章文件
- 需要付款和开票
- 硬件令牌要邮寄到你手上并做实名激活；云签名账户要实名认证并绑定支付方式

**我能做（也已经做好的）**：证书到手后 5 分钟内把脚本和 CI 接好——只需按第 5 节填 2–6 个值。

---

## 5. 拿到证书后怎么配

### 5.1 方式 A：证书指纹（令牌插在机器上 / 证书已导入个人存储）

1. 插上令牌，按厂商说明把证书导入到「当前用户 → 个人」存储（多数令牌有管理工具，会自动导入）。
2. 查指纹：

   ```powershell
   # 当前用户存储（不加 -user 是「本地计算机」存储，需要管理员）
   certutil -store -user My
   # 本地计算机存储
   certutil -store My
   # 或者更直观：
   Get-ChildItem Cert:\CurrentUser\My | Format-List Subject, Thumbprint, NotAfter
   ```

   指纹是一串 40 位十六进制，复制时把空格去掉不影响（脚本会自动清理并转大写）。

3. 本地构建时直接签：

   ```powershell
   pwsh build\build.ps1 -SkipTests -SignThumbprint 1A2B3C...   # 默认 CurrentUser 存储
   # 证书在「本地计算机\个人」时：
   pwsh build\sign.ps1 -Thumbprint 1A2B3C... -Store LocalMachine -Paths dist\yeccsh\yeccsh.exe -Verify
   ```

   也可以用环境变量：`YECCSH_SIGN_THUMBPRINT`。

4. CI：把指纹放进 secret 不方便直接用（release.yml 目前内置的是 PFX 和 Azure 两条路）。要用指纹，最简单的是在本地构建并签名后手动上传 release，或者给 workflow 加一条 `YECCSH_SIGN_THUMBPRINT` 的 secret + 自托管 runner（云端 runner 上没有你的令牌，指纹方式在 GitHub 托管 runner 上无法工作）。

### 5.2 方式 B：PFX 文件（旧证书 / 云签名导出的凭据 / 测试）

```powershell
pwsh build\build.ps1 -SkipTests -SignPfx C:\certs\yeccsh.pfx -SignPfxPassword "密码"
# 或对已有产物单独签（含安装包）
pwsh build\sign.ps1 -PfxPath C:\certs\yeccsh.pfx -PfxPassword "密码" -Paths dist\yeccsh-setup-0.1.0.exe -Verify
```

环境变量：`YECCSH_SIGN_PFX`、`YECCSH_SIGN_PFX_PASSWORD`。

**注意：PFX 等于私钥，绝对不要提交进仓库。** 本仓库 `.gitignore` 目前没有 `*.pfx` 规则，放证书目录时自己确认一下（例如放在 `C:\certs\`，别放仓库里）。

CI 用 PFX：在 GitHub 仓库 `Settings → Secrets and variables → Actions` 里加两个 secret：

| Secret | 内容 |
| --- | --- |
| `SIGNING_PFX_BASE64` | PFX 的 base64（见下） |
| `SIGNING_PFX_PASSWORD` | PFX 密码 |

生成 base64：

```powershell
[Convert]::ToBase64String([IO.File]::ReadAllBytes("C:\certs\yeccsh.pfx")) | Set-Clipboard
```

配好后打 tag（`git tag v0.1.1 && git push origin v0.1.1`）即可：workflow 会把 PFX 解码到 runner 的临时目录，构建时签 `dist\yeccsh\yeccsh.exe`（在打 zip 之前），编译完安装包后再签 `dist\yeccsh-setup-*.exe`，最后删除 PFX 并重新生成 SHA256SUMS。

### 5.3 方式 C：Azure Trusted Signing（云签名，推荐用于 CI）

CI 里用到的 6 个 secret：

| Secret | 内容 |
| --- | --- |
| `AZURE_TENANT_ID` | 服务主体所在租户 |
| `AZURE_CLIENT_ID` | 服务主体 App ID |
| `AZURE_CLIENT_SECRET` | 服务主体密码 |
| `TRUSTED_SIGNING_ENDPOINT` | 例如 `https://eus.codesigning.azure.net/`（区域以门户为准） |
| `TRUSTED_SIGNING_ACCOUNT` | Trusted Signing 账户名 |
| `TRUSTED_SIGNING_PROFILE` | 证书配置文件（Certificate Profile）名 |

服务主体需要被授予 Trusted Signing 的签名角色（如 `Trusted Signing Certificate Profile Signer`）。6 个 secret 齐了，workflow 会：

1. `dotnet tool install --global trusted-signing-cli`
2. 用 `trusted-signing-cli -e <endpoint> -a <account> -c <profile> -d <描述> <文件>` 签 `dist\yeccsh\yeccsh.exe`（在打 zip / 编译安装包之前），然后重打便携版 zip
3. 安装包编译后再签 `dist\yeccsh-setup-*.exe`
4. 最后重新生成 SHA256SUMS

PFX 和 Azure 两条路**只选其一**，都配会导致 exe 被签两次（第二次签名会覆盖第一次，通常不报错，但没必要）。

### 5.4 signtool 从哪来

`build\sign.ps1` 会自动找 `signtool.exe`：

1. 环境变量 `YECCSH_SIGNTOOL` 指向的路径（优先）
2. `C:\Program Files (x86)\Windows Kits\10\bin\*\x64\signtool.exe` 里版本号最高的那个

都没有时报错并提示安装 **Windows SDK**（勾选「Windows SDK 签名工具 / Signing Tools for Desktop Apps」）：
<https://developer.microsoft.com/windows/downloads/windows-sdk/>

---

## 6. 为什么时间戳是必须的

签名有两个有效期：**证书有效期**（1–3 年）和**时间戳**（证明「这个文件是在证书还有效的时候签的」）。

- 只签名、不加时间戳：证书一过期，所有旧签名全部变成「证书已过期」的无效签名，用户看到的警告跟你没签名时差不多，等于每 1–3 年就得重签所有历史版本。
- 加了时间戳：签名在证书过期后**依然有效**，只要签名时刻落在证书有效期内。

所以脚本里固定带了 `-tr http://timestamp.digicert.com -td sha256`（RFC 3161 时间戳，DigiCert 的免费公共时间戳）。签名失败若报「时间戳服务器无响应」，重跑一次通常就好；也可以用别的时间戳服务替换 `$TimestampUrl`。

---

## 7. 怎么验证签名成了

```powershell
# signtool 校验（脚本 -Verify 参数就是跑这个）
signtool verify /pa /v dist\yeccsh\yeccsh.exe

# 不想装 SDK 时用 PowerShell 自带命令
Get-AuthenticodeSignature dist\yeccsh\yeccsh.exe | Format-List Status, StatusMessage, SignerCertificate

# 安装包同样
signtool verify /pa /v dist\yeccsh-setup-0.1.0.exe
```

图形界面：右键 exe → 属性 → **数字签名** 选项卡，应能看到你的主体名；双击条目 → 「查看证书」→ 「详细信息」里能看到**时间戳**。

`Status = Valid` 才算成功；`NotSigned` = 没签；`HashMismatch` = 签名后被改动过；`UnknownError` 多半是根证书链问题（看证书是否被 Windows 信任，以及是否需要更新根证书）。

---

## 8. 常见问题

- **签完 zip 里的 hash 对不上？** 签名改变文件字节，校验和必须在签名**之后**算。`build.ps1` 的顺序是「签 exe → 打 zip → 算 SHA256」，workflow 里「生成校验和（签名之后）」也是最后一步，别手动改这个顺序。
- **`signtool` 报找不到证书？** 令牌没插、证书没导入、或 `-Store` 用了错的存储；用 `certutil -store My` / `-Store LocalMachine` 对应检查。
- **构建失败但我不想中断发版？** 不传任何签名参数即可，签名步骤自动跳过（`build\sign.ps1` 会打印「未提供签名证书，跳过」并返回 0）。
- **签名后 exe 反而被杀的更凶？** 少数杀软会把「新证书 + PyInstaller」当成可疑组合，短期内可能更敏感；向厂商提交误报申诉时附上签名信息和下载地址。
