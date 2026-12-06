---
name: 3top-cocheck
description: >-
  Run a single read-only analysis, review, or research task concurrently across
  Antigravity CLI (agy), Claude Code (claude), and Codex CLI (codex) using three
  configurable preset tiers (ext, pro, norm), then synthesize all outputs back
  into the main agent. Activate only when the user explicitly invokes
  `/3top-cocheck` or `$3top-cocheck`, or explicitly asks to run agy, claude,
  and codex in parallel.
---

# 3top-cocheck 三路只读交叉审查

本技能通过本地已登录的 `agy`、`claude` 与 `codex` 三个命令行工具并发执行只读任务，并将完整对话过程与最终输出归档至 `/tmp/3top-cocheck/<run_id>/`，由当前主 Agent 交叉比对后形成综合答复。
当本机 Rex 服务可用时，调度脚本默认在后台新建名为 `BG-<任务概要>` 的标签页（不抢占焦点，3 路采用左一右二上下分屏布局），窗格内实时展示各路可读执行过程并完整落盘原始事件流，全部运行结束或中断后自动关闭临时标签页；若 Rex 不可用则自动回退到本地子进程执行。

## 快捷参数解析

通过 `/3top-cocheck` 或 `$3top-cocheck` 触发时，主 Agent 按以下规则解析命令后紧跟的简写标记：

- 仅消费命令后开头连续的、空白分隔且完全匹配的标记，遇到首个非标记词即停止解析
- 档位标记最多接受一个，支持 `ext`、`pro`、`norm` 及 [presets.toml](./presets.toml) 中配置的别名，未提供时默认使用 `norm`
- 支持指定缺席的 Agent，开头可附带 `no-codex`、`no-claude`、`no-agy` 或 `-codex`、`-claude`、`-agy` 等标记（亦可在自然语言中说明如“codex 缺席”或“不含 codex”），主 Agent 解析后通过 `--exclude` 跳过对应 Agent；若全部被排除则先向用户确认
- 若出现冲突的多个档位标记，例如 `pro ext`，先向用户确认而非自行猜测
- 为兼容使用习惯，开头可选附带 `ro`、`readonly`、`read-only` 或 `只读`，本技能固定以只读模式执行，会忽略这些冗余标记
- 可使用 `--` 显式结束标记解析，避免任务正文开头的词与档位别名产生歧义
- 若标记后未附带任务文本，默认承接当前会话正在讨论的最近一项任务，上下文无明确任务时再向用户确认

## 档位与配置

所有模型、思考强度、别名与超时均保存在 [presets.toml](./presets.toml)，人工编辑该文件后立即生效，无需修改脚本或本文档。

| 档位 | 中文名 | 定位           |
| ---- | ------ | -------------- |
| ext  | 极致   | 本预设最高规格 |
| pro  | 高级   | 本预设次高规格 |
| norm | 普通   | 默认常规规格   |

如需查看当前生效的具体模型清单、别名与超时配置，运行 `tiers` 子命令：

```bash
uv run --script --python 3.13 ~/.agents/skills/3top-cocheck/scripts/run_agents.py tiers
```

## 只读权限边界

本技能不创建 Git worktree，直接在目标目录以只读方式运行。
三家工具的底层只读防线强度存在客观差异，主 Agent 应如实把握：

- `codex`：启用系统级只读沙盒 `-s read-only` 并关闭交互审批，由操作系统强制拦截写入
- `claude`：启用 `--permission-mode dontAsk`，配合只读工具与只读命令白名单、禁用写工具及 `--strict-mcp-config` 隔离外部 MCP 工具
- `agy`：启用 `--sandbox` 限制终端并附加只读提示词约束，因 CLI 暂无独立文件只读开关，调度器会在运行前后通过 `git status` 绊线校验工作区是否发生意外变更

调度器自身仅向权限为 `0700` 的 `/tmp/3top-cocheck/<run_id>/` 目录写入归档文件。

## 执行步骤

1. 按快捷参数规则解析档位与任务目标，将当前会话背景、审查范围、约束条件与期望输出整理为一份自包含的任务提示词
2. 通过 `--prompt-file -` 搭配 heredoc 传入提示词，避免固定临时文件名碰撞与命令行转义问题
3. 调用 [run_agents.py](./scripts/run_agents.py) 并发执行选中的 Agent

调用示例：

```bash
uv run --script --python 3.13 ~/.agents/skills/3top-cocheck/scripts/run_agents.py run \
  --tier pro \
  --cwd "$(pwd)" \
  --prompt-file - <<'EOF'
在这里编写自包含的任务描述、背景上下文与输出要求。
EOF
```

执行时注意两项环境要求：

- 若当前主 Agent 处于受限终端沙盒中，本地后端访问网络与登录凭据、或 Rex 后端连接本机 Rex 服务时均需申请放行外部执行权限
- 高档位任务单路可能超过 10 分钟，主 Agent 应以后台任务方式启动脚本或将工具超时设为高于对应档位超时，避免被宿主提前中断

常用可选参数：

- `--tier` 或 `-t`：指定档位名或配置别名，未传时取 [presets.toml](./presets.toml) 的 `default_tier`
- `--agents`：指定运行的 Agent 子集，逗号分隔，默认 `agy,claude,codex`
- `--exclude` 或 `-x`：指定本次缺席（跳过）的 Agent，支持逗号分隔或重复传入（例如 `--exclude codex`）
- `--runner`：指定执行后端，可选 `auto`、`rex` 或 `local`，默认 `auto`（Rex 可用时自动采用后台标签页左一右二布局调度）
- `--summary`：指定 Rex 后台标签页的任务概要，自动格式化为 `BG-<概要>`（未传时自动从任务首句提取）
- `--keep-rex-window`：通过 Rex 调度并在运行结束后保留临时审查标签页（默认无论成败均自动关闭）
- `--timeout`：覆盖单路超时秒数，必须为正整数
- `--dry-run`：仅打印解析后的命令与配置，不实际执行
- `--json`：以 JSON 格式输出汇总结果

## 结果归总与归档

每次运行的完整过程与结果均保留在 `/tmp/3top-cocheck/<run_id>/` 目录中：

- `summary.md` 与 `summary.json`：整体状态、绊线检查结果、各路耗时与归档索引
- `<agent>.md`：各 Agent 干净的最终输出正文
- `<agent>.transcript.md`：按步骤整理的可读对话过程，含思考过程、中间回复、工具调用与命令输出
- `<agent>.events.jsonl` 与 `<agent>.stderr.log`：原始字节级结构化事件流与错误日志

脚本结束后，主 Agent 按以下顺序向用户汇报：

1. 先核对整体状态、`tripwire_changes` 绊线告警、本次缺席的 Agent（如有）以及实际参与的各 Agent 状态与耗时
2. 若任意一路出现 `warn`、`failed`、`timeout` 或 `cancelled`，如实说明原因并附上对应错误日志或过程文件路径
3. 对超出内联上限的正文主动读取对应 `<agent>.md` 全文，必要时查阅 `<agent>.transcript.md` 核实推理依据
4. 提炼各路共识、关键分歧与单路独有发现，给出面向当前任务的综合判断
5. 在最终回复末尾列出本次临时运行目录路径以及各 Agent 的 `<agent>.transcript.md` 与 `<agent>.md` 路径，明确提醒用户完整过程与原始输出均已保留、可随时查阅
