# 本机私有词表配置指南（private-denylist）

`scripts/scan_public_content.py` **不在仓库或脚本中硬编码任何真实个人标识**。所有私人敏感词必须放在本机私有词表文件中，且严禁提交到任何 Git 仓库或同步到公开位置。

## 默认路径与环境变量

- **默认路径**：`%USERPROFILE%\.yq-privacy\denylist.txt`（类 Unix 系统为 `~/.yq-privacy/denylist.txt`）。
- **自定义路径**：设置环境变量 `YQ_PRIVACY_DENYLIST` 指向你的私有词表文件，或命令行传入 `--denylist <path>`。
- **Fail-closed 策略**：词表缺失、不可读、语法错误或不包含任何 `P0:/P1:/P2:` 条目时，扫描器以退出码 **`2`** 退出，门禁视为阻断。

## 文件格式

UTF-8 文本，每行一条规则，`#` 开头为注释，空行忽略：

```text
# 虚构示例 — 实际文件请填写你自己的真实信息
P0:示例真实姓名
P1:Shili Xingming
P1:Xingming Shi
P1:OldHandleExample
P1:Users\example_local_user
P1:示例同事姓名A
P2:示例公司全称
P2:ExampleCorp
P2:示例内部项目名
ALLOW:your-public-contact@example.com
ALLOW:12345678+yourhandle@users.noreply.github.com
```

### 支持的前缀

- `P0:`：零容忍标识（例如真实中文姓名）。扫描器会自动为含汉字的词条生成**精确匹配、字间分隔符/空格、`\uXXXX` 转义（大小写）、URL 编码与 UTF-16LE 字节**变体。
- `P1:`：高敏感标识（例如姓名拼音变体、关联副账号、旧邮箱前缀、本机用户名路径、同事/亲属姓名）。ASCII 词条默认忽略大小写（长度 ≤4 的纯字母数字词使用词边界匹配以减少误报）。
- `P2:`：间接关联标识（例如雇主全称/简称、内部项目代号、常用个人敏感域名）。
- `ALLOW:`：显式放行的公开字符串（例如用户确认公开的联系邮箱或 GitHub `noreply` 邮箱）。当某条 `P0/P1/P2` 命中或通用邮箱规则完全落在一个 `ALLOW:` 命中区间内时，自动抑制误报。

## 建议维护的类别清单

1. 本人真实中文姓名（`P0:`）。
2. 姓名拼音的正序/倒序/连写/带标点形式、历史账号 handle、本机操作系统用户名路径（`P1:`）。
3. 曾出现在本地协作文档、评论或历史提交中的同事、家人、朋友真实姓名（`P1:`）。
4. 当前与过往雇主中文/英文名、法人抬头、内部项目代号或内部培训营名称（`P2:`）。
5. 唯一允许公开的邮箱（如 GitHub `noreply` 与指定对外邮箱）写入 `ALLOW:`。

## 安全与权限建议

- **存放位置**：放在 OneDrive / iCloud / Dropbox 等同步目录及任何 Git 仓库**之外**（例如 Windows 上直接放在 `C:\Users\<local-user>\.yq-privacy\denylist.txt`）。
- **权限收紧**（Windows 示例，移除继承并仅保留当前用户访问）：
  ```powershell
  icacls "$env:USERPROFILE\.yq-privacy\denylist.txt" /inheritance:r /grant:r "${env:USERNAME}:(F)"
  ```
- **不要在对话或日志中打印词表内容**：本技能脚本保证绝不回显词表命中原文，仅输出 `[DENYLIST:Px]`。
- **换机提示**：私有词表不会随 `Skill-hub` 同步。在新机器安装本技能后，务必先创建本机私有词表，否则门禁会按 fail-closed 规则阻断所有公开操作。
