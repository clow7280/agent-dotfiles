---
name: rex-cowork
description: >-
  Orchestrate multi-agent collaboration inside Rex terminal using curated role
  presets (SS, SR1-3, OR1-2, GW, SDE, FD, EW, SW) across Antigravity, Claude
  Code, and Codex with depth limits, workspace isolation, and structured result
  handoff. Use when dispatching subtasks, parallel workers, or multi-model
  reviews inside Rex.
---

# rex-cowork 多 Agent 协同调度

本技能通过 Rex 终端编排多 Agent 协同工作，统一管理角色预设、权限边界、堆叠深度与结果回传。
所有预设参数统一维护在 [presets.toml](presets.toml)，`launch.py` 与 `~/.config/rex/init.lua` 均从该文件读取配置；修改 Codex 预设模型、思考强度或档位时需同步更新对应的 `~/.codex/rex-*.config.toml`，脚本启动前会自动校验一致性。

## 适用边界

以下场景优先使用本技能派发协作。

- 任务可拆解为文件边界清晰的并行子任务
- 需要跨模型独立审查设计方案、实现计划或大范围代码改动
- 需要由专职角色分别承担监督验收、高速实现、前端 UI/UX 设计或高质量写作

高度耦合的小改动、简单问答或单文件微调直接由当前 Agent 完成，不硬拆蜂群。

## 角色预设

主 Agent 默认由用户自行创建（Antigravity 搭配 `gemini-4-neon-xhigh`），本技能提供 11 个下级协作角色。

| 预设 | 定位             | CLI    | 模型                     | 思考强度与档位   | 权限         |
| ---- | ---------------- | ------ | ------------------------ | ---------------- | ------------ |
| SS   | Subtask 监督验收 | claude | claude-opus-5-5          | xhigh            | supervise    |
| SR1  | 高阶审查者       | agy    | gemini-4-carbon-high     | -                | readonly     |
| SR2  | 高阶审查者       | claude | claude-fable-5-2         | xhigh            | readonly     |
| SR3  | 高阶审查者       | codex  | gpt-6.2-astra            | max, priority    | readonly     |
| OR1  | 普通审查者       | agy    | gemini-4-neon-high       | -                | readonly     |
| OR2  | 普通审查者       | claude | claude-fable-5-2         | high             | readonly     |
| GW   | 通用工人         | claude | claude-opus-5-5          | high             | auto         |
| SDE  | 特殊开发工程师   | codex  | gpt-6.2-sol              | xhigh, ultrafast | auto         |
| FD   | 前端设计师       | agy    | gemini-4-neon-xhigh      | -                | accept-edits |
| EW   | 文字写作及编辑   | agy    | gemini-4-hydrogen-medium | -                | accept-edits |
| SW   | 高级作家         | agy    | gemini-4-carbon-high     | -                | accept-edits |

选型要点如下。

- SS 使用 `supervise` 权限（禁用文件写工具，仅放行 `launch.py` 与必要 Rex 观察/回收命令），负责接收完整子任务并完成拆解、派发与验收，不亲自修改业务代码
- GW 适合目标明确但需要全面权衡上下文的常规开发，对比 SDE 会考虑更加周全
- SDE 实现速度极快，调用者必须在任务 Brief 中钉死设计、接口与边界，预设已内建避免防御式编程的约束并使用自动审批审查器
- SR1 至 SR3 适合重要设计、计划与大规模代码审查，OR1 与 OR2 适合单目标小任务验收，需要自动回收结果的只读审查使用 `--mode print`，交互式只读角色用于人工陪审
- 若用户显式调用 `3top-cocheck`，则按该技能执行一键三路只读交叉审查，不由本技能擅自触发

## 协同纪律

多 Agent 编排必须遵守以下工程红线。

- 最多 3 级堆叠，层级为 Main（深度 0）至 Subtask（深度 1）至 Subsession（深度 2），脚本通过 `REX_COWORK_DEPTH` 与 `COCHECK_DEPTH` 硬性拦截越级派发
- Agent 间派发必须统一通过 `launch.py`，禁止绕过脚本直接调用 `rex run`、`rex split` 或 `rex do` 拉起 Agent
- 并行启动多个带写权限的角色（GW、SDE、FD）前，必须在任务 Brief 中划定互斥的文件或目录所有权，或为每个写手创建独立 `git worktree`
- 执行者与验证者分离，且尽量跨模型审查
- 后台任务标签页按 `BG-<任务概要>` 命名且不抢焦点，窗格内直接展示可读执行过程；一次性回收完成后自动关闭临时窗格
- 交互式窗格遵循谁拉起谁回收，验收结束后使用 `rex block close <block_id>` 关闭不再需要的窗格

并行写手需要隔离工作区时，先创建独立 `git worktree`，验收合并后再清理。

```bash
git worktree add ../repo-sde-task -b feat/sde-task
# 任务验收并合并后回收
git worktree remove ../repo-sde-task
```

## 调用方式

查看当前生效的所有预设。

```bash
uv run --script --python 3.13 ~/.agents/skills/rex-cowork/scripts/launch.py list
```

以一次性后台模式拉起并等待完成（默认在后台新开 `BG-<任务概要>` 标签页，实时展示输出并归档至 `/tmp/rex-cowork/<run_id>/result.md`，结束后自动关闭临时窗格）。

```bash
uv run --script --python 3.13 ~/.agents/skills/rex-cowork/scripts/launch.py spawn SR2 \
  -C "$(pwd)" \
  --mode print --wait --timeout 15m --summary "审查核心调度" --json \
  --prompt-file - <<'EOF'
在这里写明需要审查的范围、关注重点与输出格式。
EOF
```

以交互模式在右侧后台分屏拉起一个预设（适合需要多轮追问或人工随时接管的会话）。

```bash
uv run --script --python 3.13 ~/.agents/skills/rex-cowork/scripts/launch.py spawn SDE \
  -C "$(pwd)" \
  --layout split --split right \
  --prompt-file - <<'EOF'
在这里写明任务目标、接口契约、允许修改的文件范围与验收标准。
EOF
```

拉起交互式窗格后，用 `watch` 基于 `rex events` 事件驱动等待其完工或阻塞（可同时传入多个 `block_id`，零空转轮询）。

```bash
uv run --script --python 3.13 ~/.agents/skills/rex-cowork/scripts/launch.py watch <block_id> \
  --timeout 15m --json
```

收到 `watch` 唤醒后按事件类型分流处理。

- `event` 为 `done`、`settled_idle` 或 `exited`：读取结果文件或返回的末屏摘要进行验收，结束协作后关闭窗格
- `event` 为 `blocked` 且 `kind` 为 `question`：主 Agent 依据当前上下文能明确答复的，直接通过 `reply --watch` 回复并无缝衔接等待下一轮结果；涉及用户业务偏好的立即转问用户
- `event` 为 `blocked` 且 `kind` 为 `permission` 或 `auth`：仅对本次派发新建 `git worktree` 的首次目录信任弹窗或用户已明确授权的低风险操作可由主 Agent 处理；其余越权命令审批与登录认证必须第一时间将完整待批内容与窗格位置转报用户本人确认，禁止擅自放行

通过 `reply` 向交互窗格发送回复或按键序列（文本与回车之间自动留间隔防丢键，附带 `--watch` 可自动按发前时间戳去重并继续等待）。

```bash
# 发送文本并无缝继续等待下一轮结果
uv run --script --python 3.13 ~/.agents/skills/rex-cowork/scripts/launch.py reply <block_id> \
  --text "接口字段统一使用 snake_case，继续实现。" --watch --timeout 15m --json

# 发送菜单按键选择并继续等待（例如向下选第 2 项并确认，或按 escape 拒绝）
uv run --script --python 3.13 ~/.agents/skills/rex-cowork/scripts/launch.py reply <block_id> \
  --key down --key enter --watch --timeout 15m --json
```

执行与排障注意事项如下。

- 主 Agent 若运行在受限终端沙盒内，调用 `launch.py` 访问 Rex 服务需要放行外部执行权限
- 使用 `--mode print --wait` 执行长耗时任务时，应以后台任务方式启动或将宿主超时设为高于 `--timeout`，避免被宿主提前中断
- 完成后检查返回的 `wait_returncode` 与 `result_exists`，非 0 时查阅对应 `run_dir` 下的 `stderr.log`
- 交互式窗格验收完毕后执行 `rex block close <block_id>` 回收资源
- Rex 客户端命令面板中搜索“Cowork:”或运行 `rex do cowork_sde` 仅供人工快捷启动，Agent 间协同始终使用 `launch.py`
