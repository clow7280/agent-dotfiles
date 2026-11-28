---
name: paper-pdf-download
description: 按 DOI 下载论文 PDF 供个人阅读，分两个阶段：先通过 Unpaywall API 获取开放获取版本，未获取到的再在 Ego Lite 浏览器中利用用户经 CARSI 机构登录得到的会话下载；遇到人机验证或需要机构登录时把浏览器交给用户人工处理。当用户明确要求下载、获取某些论文的全文或 PDF 时使用。不用于批量爬取、绕过验证码、识别验证码、Sci-Hub 等未授权来源，也不用于检索论文，检索使用 wos-paper-search。
compatibility: 需要 uv（PEP 723 单文件脚本，Python ≥3.10，首次运行从 PyPI 安装 requests）、已安装并运行的 Ego Lite 与 ego-browser CLI，以及 UNPAYWALL_EMAIL 环境变量。stage 2 依赖用户在 Ego Lite 中已有或可现场完成的 CARSI 登录。
---

# 论文 PDF 下载

以 DOI 为输入，依次尝试两个阶段，把 PDF 保存到当前项目的 `papers/` 目录。

- stage 1：查询 Unpaywall，按最佳开放获取位置优先的顺序直接下载 OA PDF
- stage 2：stage 1 未成功的 DOI 交给 Ego Lite，在用户的 CARSI 登录态下打开 DOI 落地页，读取 `citation_pdf_url` 等链接并下载

## 核心约束

- 只为用户个人阅读下载用户明确点名的论文，默认单次不超过 20 篇，超过时先说明数量并取得确认
- 网络请求顺序执行，stage 2 每篇之间默认间隔 5 秒，不并行、不调低间隔去追求速度
- 不识别、不破解、不绕过任何验证码或人机验证，检测到后只交给用户在 Ego Lite 窗口中人工完成
- 不代用户输入学校账号或密码，CARSI 登录始终由用户本人完成
- 不使用 Sci-Hub、LibGen 等未授权来源，两个阶段都失败时如实报告并给出 DOI 链接
- 只校验文件是否为有效 PDF，不声称已核对 PDF 内容与 DOI 一致

## 前置检查

1. 确认 `UNPAYWALL_EMAIL` 已设置，未设置时请用户提供邮箱并设置，不要自行填写用户邮箱
2. 确认 `ego-browser` 可用，不可用时按 ego-browser skill 的安装说明处理
3. 在 Claude 桌面 App 中也使用 Ego Lite，因为 stage 2 需要可被脚本驱动的持久登录态，内置浏览器不适用

## 运行

`$SKILL_DIR` 指本技能根目录，Claude Code 中即 `${CLAUDE_SKILL_DIR}`。
在用户的项目目录中执行，命令会在其中创建 `papers/`：

```bash
uv run "$SKILL_DIR/scripts/fetch_papers.py" 10.1002/ceat.202100127 https://doi.org/10.1007/s11664-021-09235-6
```

常用参数：

| 参数              | 作用                                     |
| ----------------- | ---------------------------------------- |
| `--doi-file`      | 每行一个 DOI 的文本文件，`#` 开头为注释  |
| `--out`           | 输出目录，默认 `./papers`                |
| `--stage`         | `all`、`1` 或 `2`，默认 `all`            |
| `--human-timeout` | 每次等待人工操作的秒数，默认 300         |
| `--delay`         | stage 2 每篇之间的间隔秒数，默认 5       |
| `--overwrite`     | 覆盖已存在的同 DOI 文件                  |

文件名为“首作者姓_年份_DOI 后缀.pdf”，例如 `Belhimria_2021_s11664-021-09235-6.pdf`。
输出目录中已有同 DOI 后缀的文件时跳过该 DOI。

stage 2 需要人工时会阻塞等待，预计总耗时可能超过数分钟。
代理应在后台运行命令，并在启动前告诉用户：出现提示时到 Ego Lite 窗口完成验证或登录，完成后在 Ego Lite 中交还控制权。

## 人工交接

脚本在以下两种情况下调用 `task.handOff()`，把 Ego Lite 窗口调到前台并发送 macOS 通知：

- `captcha`：页面出现 Cloudflare、reCAPTCHA、hCaptcha 等人机验证，脚本先等待约 12 秒看其能否自动通过
- `carsi_login`：落地页无验证但拿不到 PDF，通常是尚未通过机构登录获得该出版社的访问权限

用户在窗口中完成验证，或在出版社页面选择通过机构登录并经 CARSI 跳转本校 SSO，完成后交还控制权，脚本即继续当前论文。
用户若已在窗口中打开 PDF，脚本会直接保存。
通过一次验证或登录后，同一出版社后续论文通常无需再次人工处理。
单篇最多交接 3 次，仍失败则记为 `failed` 并继续下一篇。

等待超时时脚本立即结束，控制权仍留在用户手中，剩余 DOI 记为 `not_attempted`。
此时不要自行接管该 TaskSpace，向用户说明后，待用户要求再重新运行命令；已下载的文件会被跳过。
脚本始终只使用名为 `paper-pdf-download` 的一个 TaskSpace，重新运行时收回并复用它，正常结束时将其关闭，不要为探查或调试另开 TaskSpace。

## 已知限制

ScienceDirect、ACS、Wiley 在 Ego Lite 中稳定触发 Cloudflare 或同类人机验证，自动等待不会通过，人工交接后继续下载的流程尚未实测成功。
Springer 与 Unpaywall 开放获取下载已实测可用。
遇到上述出版社时，先告知用户需要人工过验证码，用户不便配合时直接给出 DOI 链接由用户自行下载。

## 结果

脚本向 stdout 输出 JSON 报告，进度与人工提示写入 stderr。
每个 DOI 的 `status` 取值如下：

| 状态                | 含义                                       |
| ------------------- | ------------------------------------------ |
| `downloaded`        | 已保存，`path` 为文件路径，`stage` 为来源  |
| `exists`            | 输出目录中已有该 DOI 的文件                |
| `human_timeout`     | 等待人工操作超时                           |
| `not_attempted`     | 因前一篇超时而未尝试                       |
| `failed`            | 多次人工交接后仍未取得 PDF                 |
| `invalid_pdf`       | 取得的文件不是有效 PDF                     |
| `navigation_failed` | DOI 无法解析或落地页打开失败               |
| `error`             | 脚本或 ego-browser 异常，见 `error`        |

向用户汇报时列出成功数量与保存位置，失败条目给出原因与 `https://doi.org/` 链接，便于用户手动获取。
需要把 PDF 转为 Markdown 时，交给 mineru-parse-pdf 技能处理。
