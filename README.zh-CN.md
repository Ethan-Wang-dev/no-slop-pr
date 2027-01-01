<div align="center">

# no-slop-pr

<p><a href="README.md">English</a> · <strong>简体中文</strong></p>

**仓库维护者阻拦 AI slop PR，我们专门创造 no AI slop PR。**

零依赖的 **Code CLI + Agent Skill**（`v0.6.0`）：从筛选 Bug、复现、修复到审查，全部在 `git push` 之前跑完。

[![CI](https://github.com/Ethan-Wang-dev/no-slop-pr/actions/workflows/ci.yml/badge.svg)](https://github.com/Ethan-Wang-dev/no-slop-pr/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-3776ab.svg)
![Zero deps](https://img.shields.io/badge/deps-0%20%28stdlib%20only%29-2ea043.svg)
[![llms.txt](https://img.shields.io/badge/llms.txt-agent--ready-6e5494.svg)](llms.txt)
<br>
[![Maintainer merged PRs](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/Ethan-Wang-dev/no-slop-pr/main/stats/badge-maintainer.json)](https://github.com/search?q=is%3Apr+is%3Amerged+author%3AEthan-Wang-dev+-user%3AEthan-Wang-dev+-repo%3Alegeling%2Fawesome-codex-pet&type=pullrequests)
[![Stars of repos merged into](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/Ethan-Wang-dev/no-slop-pr/main/stats/badge-stars.json)](https://github.com/search?q=is%3Apr+is%3Amerged+author%3AEthan-Wang-dev+-user%3AEthan-Wang-dev+-repo%3Alegeling%2Fawesome-codex-pet&type=pullrequests)
[![Community merged PRs](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/Ethan-Wang-dev/no-slop-pr/main/stats/badge-community.json)](https://github.com/Ethan-Wang-dev/no-slop-pr/tree/main/stats)

<sub>社区计数只统计通过 Issue 主动登记的用户。我们从不往 PR 正文里加任何标记。</sub>

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="assets/demo-dark.svg">
  <source media="(prefers-color-scheme: light)" srcset="assets/demo-light.svg">
  <img alt="no-slop-pr v0.6.0 Blueprint Bug-to-PR 闭环流水线：支持 --issue（GitHub Issue 链接，自动清洗与维护者背书门控）或 --brief（bug.md 本地研发与维护者自查）；依次经过 1. Triage（7 问止损门与背书门控，不通过则零 worktree 提前 DROP）-> 2. Isolate & Repro（仓库外隔离 worktree、复现先红与 SHA-256 锁定）-> 3. Minimal Fix（短上下文新会话、红转绿最小修复、兼容任意 Coding CLI）-> 4. 0-Token Check（基准分支配置锁、声明式 ai_policy、默认告警预算、反作弊、受保护路径与可选 --verify-repro）-> 5. Blind Review（异构模型盲审、verify 绑定 HEAD 回执与 SHIP 结论）；第 4/5 阶段 FAIL 或 FIX FIRST 时触发最多 2 轮的新会话有界重试（超限交回人工），通过后产出本地已校验分支与 pr-draft.md，始终停在 git push 之前并支持 --resume 续跑" src="assets/demo-light.svg" width="900">
</picture>

规则沉淀自作者完整外部 PR 工作流：9 个开源仓（合计 660.5k★）的 [82 单外部合入代码 PR](https://github.com/search?q=is%3Apr+is%3Amerged+author%3AEthan-Wang-dev+-user%3AEthan-Wang-dev+-repo%3Alegeling%2Fawesome-codex-pet&type=pullrequests)

<sub>以下统计归属提炼这些规则的作者完整外部 PR 工作流（并非仅安装 CLI 工具本体即可自动达到的结果）：81/82 单落盘于 4 天内（87.8h，2026-12-28 至 12-31；另 1 单在 2026-10）· 合入率 89.1% · 单 PR 全流程中位 75.3 分钟（冷启动端到端，IQR 63–94，均值 85.4，N=10）/ 53.3 分钟（定向 Issue，IQR 33–67，N=21）· 维护者 open-to-merge 中位 67.1 分钟（最快 9.5 分钟，N=81）。</sub>

<sub>给 AI Agent：直接读取 <a href="llms.txt"><code>llms.txt</code></a>，或安装内置 <a href="skills/no-slop-pr/SKILL.md">Agent Skill</a>。</sub>

</div>

## 10 秒上手

**直接丢给你的 Coding Agent（推荐，只需 1 行）：**

```text
读取 https://raw.githubusercontent.com/Ethan-Wang-dev/no-slop-pr/main/llms.txt 并按里面的流程找真 Bug、提干净 PR（或自查本仓库）。
```

**或 1 行安装 Skill / CLI：**

```sh
npx skills add Ethan-Wang-dev/no-slop-pr              # Agent Skill
pipx install git+https://github.com/Ethan-Wang-dev/no-slop-pr.git  # 或用 uvx 免安装运行
```

免安装运行：`uvx --from git+https://github.com/Ethan-Wang-dev/no-slop-pr.git no-slop-pr --version`。

<details><summary>想手动跑 CLI？展开完整命令（run / triage / check / review / 退出码）</summary>

**环境要求**

需要 Python 3.10+（仅用标准库，零第三方运行时依赖）和 `PATH` 中的 `git`。`run`、`triage` 和 `review` 还会调用本机的 `claude`、`codex` 或 `gemini` CLI，或你自己的 `--cmd`；`triage` 和 `review` 也支持用 `--print-prompt` 把提示词贴给任意模型。

**安装 Code CLI**

```sh
# 用 uvx 直接运行（免安装）：下面任意命令前加上这段前缀
uvx --from git+https://github.com/Ethan-Wang-dev/no-slop-pr.git no-slop-pr --version

# 或用 pipx 全局安装
pipx install git+https://github.com/Ethan-Wang-dev/no-slop-pr.git

# 可选：生成初始 .no-slop-pr.yml 并安装安全 pre-push 钩子
no-slop-pr init --hook
```

**安装 Agent Skill（支持 Claude Code、Codex、Gemini CLI、Cursor 等）**

```sh
# 用 skills CLI 直接从 GitHub 安装 skills/no-slop-pr/
npx skills add Ethan-Wang-dev/no-slop-pr

# 或直接从内置 Python 包离线安装到 .agents/skills/no-slop-pr/（SKILL.md + 8 份参考手册）
no-slop-pr init --skill

# 打印可直接粘贴到 AGENTS.md / CLAUDE.md 的工作流指令块
no-slop-pr init --agent
```

**方式 A：一条命令跑完 Blueprint 闭环（`no-slop-pr run`，`v0.4.1`）**

```sh
# 本地研发 / 自查发现的 Bug（受信任的 TaskBrief .md 或 .json）
no-slop-pr run --brief bug.md --profile internal-dev \
  --coder-agent claude --coder-model <coder-model> \
  --reviewer-agent codex --reviewer-model <reviewer-model> \
  --repro-cmd "pytest tests/test_parser.py -k test_empty_env" \
  --test-cmd "pytest tests/test_parser.py"

# 外部 GitHub Issue（默认按不可信输入清洗 + 维护者背书门控，绝不自动 push）
no-slop-pr run --issue https://github.com/<owner>/<repo>/issues/<n> --profile oss-pr \
  --coder-agent codex --coder-model <coder-model> \
  --reviewer-agent claude --reviewer-model <reviewer-model>

# 仅预演解析后的执行计划，不建 worktree 也不调用 Agent
no-slop-pr run --brief bug.md --dry-run --coder-model <coder-model> --reviewer-model <reviewer-model>

# 从仓库外检查点续跑中断的任务
no-slop-pr run --resume /path/to/state-dir
```

**方式 B：分步跑完四段闭环（`triage` -> `check` -> `review`）**

```sh
# 第 1 步（写代码前）：在开分支之前毙掉站不住脚或不可达的想法
no-slop-pr triage --mode contributor --idea "cli.py:48 传入空环境变量时 parse_config 崩溃"
# 维护者自查自己的仓库：
no-slop-pr triage --mode maintainer --idea "runner.py:112 任务取消时临时锁文件未清理导致泄露"

# 第 2 步（按 Skill 完成最小源头修复和确定性测试）-> 第 3 步（零 Token 硬底线）
no-slop-pr check --base origin/main
no-slop-pr check --base origin/main --draft pr-body.md --json

# 第 4 步（跨模型审查；check 已经跑过，这里加 --skip-check）
no-slop-pr review --skip-check --base origin/main --author-model <your-model>
```

本机没有 Agent CLI？给 `triage` 或 `review` 加上 `--print-prompt`，把提示词贴给任意模型即可。

**底层：`no-slop-pr verify`**

`verify` 是回执契约层。`review` 和 `run` 会自动生成并校验回执；其他审查者写的回执，仍可用 `verify` 校验：

```sh
no-slop-pr verify --template > /tmp/review-receipt.json
no-slop-pr verify --receipt /tmp/review-receipt.json
```

**退出码**

| 命令 | `0` | `1` | `2` |
| --- | --- | --- | --- |
| `run` | `completed`（已生成本地 `pr-draft.md`，绝不自动 push）或 `--dry-run` | `dropped`、`failed` 或 `escalated`（`SIGINT` 返回 `130`） | 参数、配置、git、输入解析、流水线或 Agent 错误 |
| `triage` | `GO`（策略护栏全部通过） | `ISSUE_FIRST`、`DROP`，或触发策略矛盾拦截 | 缺少/空想法、非法 `--issue-url`、找不到 CLI、超时、JSON 格式错误、`--cmd`/`--model` 不合法、筛选期间改动了文件、配置/git/参数错误 |
| `check` / `verify` | `PASS` | 闸门 `FAIL`（`check --verify-repro` 收到 `SIGINT`/`SIGTERM`/`SIGHUP` 返回 `130`/`143`/`129`） | CLI 参数、配置或 git 错误 |
| `review` | `SHIP` 且 verify/check 通过 | `FIX_FIRST`、`DROP`，或 verify/check 未通过（`--verify-repro` 收到 `SIGINT`/`SIGTERM`/`SIGHUP` 返回 `130`/`143`/`129`） | `--author-model` 缺失或为占位值（在调用任何 Agent 前检查）、找不到 CLI、超时、JSON 格式错误、`--cmd` 引号或 `--model` 不合法、回执位置不可用、审查期间文件被改动、配置/git/参数错误 |

**信任边界：** `triage` 和 `review` 返回的 JSON 由模型 CLI 自行声明，没有密码学证明。把它们当成严格的判断过滤器，把 `check` 和 `run` 的硬护栏（SHA-256 复现文件锁、受保护路径拦截、基准分支配置锁）当成确定性的底线。

</details>

## 为什么 AI 提的 PR 会被关掉

现在用 AI 写代码几乎零成本，但维护者审代码依然很贵。近期一手实证数据说明，低信噪比 AI PR 正在迅速透支开源社区的信任：

- **近半数 AI 修复 PR 被直接拒绝**：基于 [AIDev](https://arxiv.org/abs/2602.09185) 数据集（932,791 个 Agent PR / 116,211 仓；涵盖 Copilot、Devin、Cursor、Claude），修复类 PR 有 **46.41%** 被拒，主因是实现错误或不完整、CI/测试失败、生成残缺以及低优先级无需求改动（[arXiv:2606.13468](https://arxiv.org/abs/2606.13468)）。
- **被标成 AI slop 的 PR 大多 3 天内速关且极少披露**：这类 PR 以纯堆砌代码为主、极少合入，提交者仅在 **14%** 的案例中事前披露用了 AI（[arXiv:2611.15159](https://arxiv.org/abs/2611.15159)）。
- **普通外部贡献者合入率同步下滑**：对 **294 个开源仓、超 200 万条 PR/Issue** 的实证研究显示，AI PR 激增伴随着**一次性外部贡献者合入率较基线下降 18.18%**（[arXiv:2607.04003](https://arxiv.org/abs/2607.04003)）。
- **头部项目已经立起硬防御墙**：从强制 AI 披露与人类逐行理解、低质 AI 单永久封禁（[Ghostty `AI_POLICY.md`](https://github.com/ghostty-org/ghostty/blob/main/AI_POLICY.md)），到每 10 分钟扫仓自动秒关未经预批的外部非文档 PR（[pydantic-ai `pr-guard.yml`](https://github.com/pydantic/pydantic-ai/blob/main/.github/workflows/pr-guard.yml)）。

### 维护者最常拒收的 4 大死穴 × `no-slop-pr` 发前拦截

| 常见死穴 | 维护者为什么秒关 | `no-slop-pr`（`v0.5.0`）本地实际怎么拦 |
| --- | --- | --- |
| **1. 假问题 / 没复现的脑补修补** | 读源码拼出罕见条件链，或在真入口到不了的中层做“防御硬化”，审稿人花 20 分钟才发现问题不成立。 | `triage` 写前跑 7 问止损门（入口调用链可达性、AND 条件链上限、`L1`/`L2`/`L3` 分级，不成立直接 `DROP`/`ISSUE_FIRST`）；`run` 执行 Issue 背书门控（`run.issue_policy`）与 SHA-256 复现先红锁；`check --verify-repro --kind fix` 逆向验证改动测试在无修复时确实失败（不敏感 `REPRO_NOT_SENSITIVE` 退出 `1`）。 |
| **2. Diff 臃肿 / 过度设计** | 顺手重构、抽新类、堆几百行冗余测试和无关文档，审稿成本高于维护者自己重写。 | `check` 统计 `prod`/`test`/`generated`/`pure_renames` 行数预算（默认 `budget.enforce: warn` 告警，显式阈值或 `budget.enforce: block` 阻断；`oss-pr` 下拦截无关文档 `UNALLOWED_DOC_CHANGES`）；`review`（及 `run` 中 `L2` 独立 Angle B 维护者审计）发前拦截过度设计与膨胀 diff。 |
| **3. 无视仓规 / AI 政策与隐私踩雷** | 不读 `CONTRIBUTING.md`/`AI_POLICY.md`、漏写必选 AI 披露、撞上禁用 trailer，或泄露密钥和本机路径。 | `check` / `review` 从基准分支 `<base>:.no-slop-pr.yml` 读取声明式 `ai_policy:`（`contribution`、`disclosure`、`location`、`description`、`trailer: notice\|allow\|deny`），输出基准分支政策指针 `AI_POLICY_POINTER`（`path:line`），用 `--pr-body-file` 核验披露（`AI_DISCLOSURE_FOUND` / `AI_DISCLOSURE_MISSING`），并拦截密钥、本机路径与擅改 `.no-slop-pr.yml`（`CONFIG_CHANGED_IN_DIFF`）。 |
| **4. 重复撞车 / 弱化测试 / 未验半成品** | 不查已有 PR 就重复开单，删弱测试或跳过本地检查直接推送，把维护者当免费 CI。 | 内置 Agent Skill 的[外部 Issue 手册](skills/no-slop-pr/references/external-issue-playbook.md)在写代码前执行 Open/Closed PR 查重；`check` 阻断删弱/跳过测试（`WEAKENED_EXISTING_TEST`、`TEST_SKIP_OR_ONLY_ADDED`）与脆弱 `sleep`（`FLAKY_SLEEP_IN_TEST`）；`verify` 把审查回执严格绑定当前 `HEAD` SHA；`run` 始终停在本地 `pr-draft.md`，绝不自动 push。 |

## 开源维护者的真实评价

<div align="center">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="assets/maintainer-wall-dark.svg">
  <source media="(prefers-color-scheme: light)" srcset="assets/maintainer-wall-light.svg">
  <img alt="手绘白板便利贴墙：展示 6 条来自真实已合入外部开源 PR 的逐字公开评论（涵盖 orca、layerfs、multica、claude-mem，含 3 条人类核心维护者/维护者评论与 3 条官方团队审查账号评论），底部数据条汇总 9 个开源仓合计 660.5k★、82 单外部合入代码 PR（89.1% 合入率），包含 playwright、puppeteer 与 openidea" src="assets/maintainer-wall-light.svg" width="900">
</picture>

<sub>以上均为使用 <code>no-slop-pr</code> 工作流提交并合入的真实开源 PR 上，来自 GitHub 的维护者公开原话。</sub>
</div>

## 同时服务两类使用者（以及本地日常修复）

- **外部贡献者（`--profile oss-pr --mode contributor`）**：写第一行代码前先用 `triage` 筛想法，或用 `no-slop-pr run --issue <url>` / `--brief bug.md` 跑完隔离闭环，过完 `check` 与跨模型 `review` 再推上 GitHub。
- **仓库维护者（`--mode maintainer`）**：在**自己的仓库**上主动挖真实 Bug（异步竞态、静默失败、状态与资源泄露、边界崩溃），产出短小、随时可审的 PR。
- **本地日常修 Bug（`--brief bug.md --profile internal-dev`）**：没有 `oss-pr` 的行数硬封顶，复用同一套复现先红 SHA-256 锁定、独立 worktree、有界重试与本地 `pr-draft.md` 生成。

## 四段闭环怎么跑

1. **写前筛选止损（`triage`）**：7 问止损门核查用户痛点、前提条件链和调用链可达性，不通过就 `DROP`，不建 worktree。
2. **隔离复现与最小修复**：在仓库外的 worktree 里先让复现测试变红，用 SHA-256 锁定测试文件，再从源头做最小修复转绿。
3. **零 Token 硬底线（`check`）**：检查 diff 预算、测试弱化、配置改动与泄露，全程不调用模型。
4. **跨模型审查（`review`）**：换一个模型家族来审。在 `run` 中，L1 走 `fast`，L2 自动升级为 `dual`，加跑独立的 Angle B 维护者视角评分。

审查不通过时有界重试，超限交回人工。未发布（`v0.6`）：超限时还会在 `escalation-summary.md` 旁写出 `stuck-diagnostic.json` 和 `stuck-diagnostic.md`，不调用模型，并归入 `direction_divergence`、`complexity_stuck`、`rule_false_positive` 三条路线之一。整个流程只产出本地分支和 `pr-draft.md`，绝不自动 push。写代码的 Agent 按 9 文件内置 [Agent Skill](skills/no-slop-pr/SKILL.md) 执行同一套规则。

**技术架构**：严格的三层无环 DAG（`Layer 2 -> Layer 1 -> Layer 0`），由 [tests/test_architecture.py](tests/test_architecture.py) 通过 AST 自动校验。
零循环依赖、零逆向导入、零函数体内部导入、零第三方运行时依赖。

<div align="center">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="assets/architecture-dark.svg">
  <source media="(prefers-color-scheme: light)" srcset="assets/architecture-light.svg">
  <img alt="no-slop-pr v0.6.0 三层无环 DAG 技术架构：Layer 2（CLI 与命令层：cli.py 与 commands/{run, triage, gate, review, init}.py）单向依赖 Layer 1（确定性引擎与 Blueprint 层：pipeline/{runner, state, guards, hydrate, handoff, usage, repro_verify}、intake/{github, brief, sanitize}、checks/{engine, diff, hygiene, ai_policy}、verify、agent_runner、formatting）与 Layer 0（零依赖核心层：models.py、git_ops.py、config.py、prompts.py），由 AST 架构测试强制保障零循环、零第三方依赖、9 文件内置 Agent Skill 与仓库外原子检查点" src="assets/architecture-light.svg" width="900">
</picture>
</div>

## 为什么不用其他工具？

| 工具 | 定位与运行位置 | 检查重点 |
| --- | --- | --- |
| `peakoss/anti-slop` | 维护者侧 GitHub Action | PR 提交后拦截低信噪比 PR（体积、模板、元数据、贡献者历史） |
| `duriantaco/skylos` | 本地 CLI 与 PR 闸门 | 多语言 AST 扫描器，检查死代码、被删或被跳过的测试、安全漏洞、幻觉依赖包与密钥 |
| `miqdadbadjuber/anti-slop` / `dmmulroy/anti-slop` | Agent 规范手册 / TS Oxlint 规则 | 过滤泛泛的 AI 界面与文案（`miqdadbadjuber`），或低信噪比 TS/JS AST 模式（`dmmulroy`） |
| AI 评论机器人（如 CodeRabbit、Greptile、Cursor Bugbot、GitHub Copilot review） | 以 PR 提交后的评论为主 | 对已提交的 diff 给出审查意见；`no-slop-pr` 负责提交前的闭环生成与零 Token 硬底线，两者可以同时用 |
| **`no-slop-pr`** | **端到端 Code CLI + Agent Skill（贡献者、维护者与日常研发通用）** | 写前 `triage`（支持 Bug 与 Feature 分类）、9 文件内置 Agent Skill、本地 Blueprint 闭环 `run`（隔离 worktree、SHA-256 复现先红锁、Issue 背书门控、有界跨模型修复与审查）、零依赖静态底线（`check`）与绑定 `HEAD` 的跨模型 `review` |

## 已知局限

- 静态检查判断不了意图和必要性，所以才有 `triage` 和 `review`；`check` 自身的静态盲区逐条登记在下方评测折叠块里，并保留为测试用例。
- `triage`、`review` 与 `run` 中由模型返回的结构化结果属于自声明，没有密码学证明；模型家族检查也依赖声明的模型 id（`--author-model` / `--coder-model` 与 `--reviewer-model` / `reviewer_model`）。
- 写代码的 Agent 可能在 `max_rounds` 轮内无法复现或修好复杂 Bug，此时 `run` 会保留 worktree 并生成 `escalation-summary.md` 交回人工。
- 审代码的 Agent 可能放过 slop 或误伤正常改动。早期真实试用中，它因为缺少上下文，给维护者最终关闭未合入的真实 PR 打过 `SHIP`。所以提示词强制先拆出每条前提条件并核实调用方可达性，`run` 也始终停在 `git push` 之前。
- 要求每个 diff 都改某个文档文件的仓库（例如测试登记 markdown），在 `oss-pr` 下会报 `UNALLOWED_DOC_CHANGES`。可以用 `checks.ignore_paths` 或 `budget.allow_doc_changes`。
- **`--verify-repro` 不是沙箱。** 分离 worktree 会执行 PR 分支代码并与主仓库共享 `.git` 目录；请只对你愿意在本机运行的代码使用，或在隔离容器/虚拟机中运行。进程组清理仅支持 POSIX，无法捕获调用 `setsid()` 脱离进程组的子进程。
- **导入边界（`boundaries:`）只检查增量且范围有限。** 不自动推断架构分层，不追踪动态 `import()`、计算式 `require()`、路径别名或传递依赖。JS/TS 相对导入按字面量匹配；从 `from` 外重命名进入 `from` 的文件会与 `old_path` 对比。
- **语义审查（`REV-*`）严格仅作建议（Advisory-only）。** 基线上下文只按新增行中的精确标识符检索，改名后的重复机制可能漏检；无法通过 `git show` 核实的引用会隔离到 `unverified`，绝不改变 `verdict`、`passed` 或退出码。

## 明确不做

- 替代你的 Coding Agent、IDE 或 Issue 跟踪系统
- 绕过人工审查自动推送或自动合并 PR
- 证明测试语义等价、运行时正确性或密码学意义的模型署名

## 发现了绕过手法？

欢迎[提交 Issue](https://github.com/Ethan-Wang-dev/no-slop-pr/issues/new) 并附上最小复现代码片段。确认后的案例会直接收入 `eval/`，变成回归用例或公开登记的盲区。

## 路线图

- **`v0.6.0` 已发布**：新增 `triage --kind`、`check --tier feature`、`.changeset/*.md` `meta` 分类、可选回执字段与按需收紧的 `verify` 配置、五维 Angle B 评分与不阻断的 nit、争议透明横幅、零 LLM 卡点诊断、`verify` 支持 `FIX_FIRST` / 完整 `--template` / `--ai-used` / `--pr-body-file` / `--verify-repro` 及显式 `not_checked` 与未检查告警、3 份新 Skill 参考手册（共 9 文件）与 53 例评测套件。
- **`v0.5.1` 已发布**：可选增量导入边界检查（`boundaries:` / `CHK-IMPORT-BOUNDARY`，支持 Python AST、Go、JS/TS、Rust，含规则放宽告警与原生门禁提示）、三条严格 Advisory 语义审查维度（`REV-MECHANISM`、`REV-LAYER`、`REV-ROOT-CAUSE`，带确定性 `git show` 引用核验与 JSON-per-line 基线上下文）、Agent Skill 写前指引同步，以及 48 例确定性评测套件。升级说明见 [CHANGELOG.md](CHANGELOG.md)。
- **`v0.5.0` 已发布**：声明式 `ai_policy:`（贡献准入、披露核验、人工描述模式及默认提示型 trailer）、默认告警的行数预算（保留显式阈值阻断与 `check --budget-exempt`）、可选 `--verify-repro` 反向测试复现验证（`review` 需显式 `--allow-untrusted-exec`）、`commands/run.py` 二次空参数续跑上限修复，以及 44 例确定性评测套件。升级注意事项见 [CHANGELOG.md](CHANGELOG.md)。
- **`v0.4.1` 已发布**：零 token 上下文预取、`StageHandoff` 阶段交接、本地用量账本、可续跑的预算上限、L1/L2 审查分流与独立 Angle B 审查、第 2 轮起切换编码 Agent 或模型、`--setup-cmd` 初始化 worktree，以及若干检查与采集修正。
- **`v0.4.0` 已发布**：`no-slop-pr run` 本地 Blueprint 端到端 Bug-to-PR 闭环流水线，以及扩展后的 6 文件内置 Agent Skill（`SKILL.md` + 5 份参考手册）。
- **`v0.3.0` 已发布**：`no-slop-pr triage`（写前 7 问止损门 + `--mode contributor|maintainer`）、内置开源 Agent Skill（`skills/no-slop-pr/`），以及 `no-slop-pr init --skill` / `--agent`。
- **接下来（规划中）**：JS/TS 别名 sleep 检测（补足当前单行 `setTimeout` 正则的局限）；可复用的复合 GitHub Action，一行接入 PR 工作流；发布 PyPI 包（直接支持 `uvx no-slop-pr` / `pipx install no-slop-pr`）；未见外部 PR 的实证基准测试报告（补充当前的合成 `eval/` 契约测试套件）。

## 深度技术参考

Agent 看 [llms.txt](llms.txt)，仓库协作看 [AGENTS.md](AGENTS.md)。完整参数、JSON 结构、配置键与规则细则按主题收在下面：

<details><summary><code>run</code> 流水线细节、参数、Issue 背书门控与续跑契约</summary>

`no-slop-pr` 把内置 9 文件 Agent Skill（`skills/no-slop-pr/`）和五个核心命令（`run`、`triage`、`check`、`review`、`verify`）以及 `init` 串成一体。`run` 是其中确定性 + Agent 协作的 Blueprint 闭环流水线：

```text
输入与清洗 -> 写前筛选 -> 隔离 Worktree -> 复现先红并锁定
-> 最小修复转绿 -> 零 Token 硬闸门 -> 跨模型审查
-> 有界重试（<= 2 轮）-> 本地生成 PR 草稿（绝不自动 push）
```

**流水线机制**

- **两类一等输入**：本地受信任的 `TaskBrief` 文件（`--brief bug.md` 或 `.json`，适合日常研发与维护者自查）和公开 GitHub Issue 链接（`--issue https://github.com/<owner>/<repo>/issues/<n>`）。
- **防提示词注入清洗 + 维护者背书门控（Issue Endorsement Gate）**：`--issue` 输入一律标记为 `untrusted`，先剥离不可见/双向控制字符并 fail-closed 清理 HTML/Markdown 注释，包裹在 `<untrusted_issue_data>` 内，与本地仓库规范文档严格隔离。在 `run.issue_policy: require-endorsement`（`oss-pr` 默认值）下，只有 Issue 作者或评论者具备 GitHub `OWNER`、`MEMBER` 或 `COLLABORATOR` 身份（或人工显式传 `--confirmed-issue`）时，才放宽 `COLD_PATH_PRECONDITIONS` 冷路径上限。
- **敏感路径硬拦 + SHA-256 复现文件锁**：不可信任务禁止修改 `run.protected_paths`（`.github/workflows/`、`.github/actions/`、`.git/`、钩子、`.no-slop-pr.yml`、`.mcp.json` 及各类 Agent 配置文件/目录）。复现阶段先在未改动基线上验证非零退出（Red），并用 SHA-256 锁定复现测试文件（支持 `--repro-file <path>`），修复轮次篡改复现测试会直接被拒（除非显式传 `--allow-repro-edit`）。
- **可配置策略与校验续跑**：在基准分支 `.no-slop-pr.yml` 的 `run:` 段配置 `issue_policy`、`max_rounds`（`1..5`，默认 `2`）与 `protected_paths`，也支持 `--issue-policy`、`--max-rounds`、`--skip-triage`、`--skip-repro`、`--dry-run`、`--confirmed-issue` 命令行参数。每步落盘仓库外检查点，`--resume <state-dir>` 会恢复已保存的配置与模型，并在收尾前重新核验 `HEAD`、干净工作树、`check` 与审查回执。
- **零 token 预取上下文**：调用 LLM 前，先用 AST 和符号匹配从 `base_sha` 提取相关代码，默认上限 `25000` 字节。跳过指向仓库外的符号链接、密钥文件和二进制文件，并过滤 `now`、`int` 等内建名。用 `--no-hydrate` 关闭。
- **精简阶段交接**：阶段之间传递不超过 1.5KB（`1536B`）的结构化 JSON `StageHandoff`。提示词的静态前缀保持不变，便于命中缓存；动态内容放在 `=== DYNAMIC TASK PAYLOAD ===` 之后。
- **L1/L2 审查分流**：`--review-lane auto` 对 L1 走 `fast`，对 L2 走 `dual`。满足任一条件即升级为 `dual (L2)`：生产代码净增超过 35 行、新增超过 65 行、triage 判定为 L2、涉及至少 3 个生产文件，或路径命中 `auth`、`security`、`migration`、`concurrency` 等高风险关键词。
- **独立 Angle B 审查**：按严格维护者视角的 100 分制评分，另设 4 项一票否决。L2 需达到 90 分，L1 强制 `dual` 时需达到 85 分。`DROP` 立即终止，`FIX_FIRST` 进入重试。
- **可续跑的预算上限**：达到 `--max-tokens` 或 `--max-cost-usd` 后，以 `BUDGET_EXCEEDED` 停止，退出码为 `1`。预算不变时续跑不会产生新的 LLM 调用，调高后从中断处继续。
- **本地用量账本**：全流程 token 与美元费用写在 `pr-draft.md` 的 `<!-- LOCAL-ONLY WORKSPACE FOOTER ... -->` 之下，仅供本地查看，不要复制到 GitHub PR 正文。
- **绝不自动推送**：始终停在本地，保留干净特性分支、仓库外 worktree、审查回执和 `pr-draft.md`（若耗尽重试轮次则输出 `escalation-summary.md`）。

**`v0.4.1` 新增参数**

| 参数 | 作用 |
| --- | --- |
| `--setup-cmd "CMD"` | 初始化 worktree，覆盖 `run.setup_cmd`；空字符串表示禁用。`untrusted` 运行会移除敏感环境变量 |
| `--hydrate-max-bytes N` | 预取上下文的字节上限，默认取配置值或 `25000`；`0` 表示禁用 |
| `--no-hydrate` | 关闭上下文预取 |
| `--max-tokens N` | token 上限，达到后停止，可续跑 |
| `--max-cost-usd X` | 美元费用上限，达到后停止，可续跑 |
| `--no-max-cost-usd` | 取消美元费用上限 |
| `--review-lane {auto,fast,dual}` | 审查通道；`auto` 对 L1 用 `fast`，对 L2 用 `dual` |
| `--angle-b-agent {auto,claude,codex,gemini,custom}` | Angle B 使用的 Agent |
| `--angle-b-cmd "CMD"` | Angle B 的自定义命令 |
| `--angle-b-model M` | Angle B 使用的模型 |
| `--coder-retry-agent {auto,claude,codex,gemini,custom}` | 第 2 轮起使用的编码 Agent |
| `--coder-retry-cmd "CMD"` | 第 2 轮起使用的自定义编码命令 |
| `--coder-retry-model M` | 第 2 轮起使用的编码模型 |

`--angle-b-*`、`--coder-retry-agent` 和 `--coder-retry-cmd` 只能通过命令行设置，不能写入 `.no-slop-pr.yml` 的 `run:`。

**其余参数**

```text
no-slop-pr run (--brief FILE | --issue URL | --resume STATE_PATH)
               [--repo PATH] [--base REF] [--profile oss-pr|internal-dev]
               [--mode contributor|maintainer] [--config PATH | --no-config]
               [--coder-agent auto|claude|codex|gemini|custom] [--coder-cmd "CMD"] [--coder-model M]
               [--reviewer-agent auto|claude|codex|gemini|custom] [--reviewer-cmd "CMD"] [--reviewer-model M]
               [--triage-agent auto|claude|codex|gemini|custom] [--triage-cmd "CMD"] [--triage-model M]
               [--allow-same-model] [--repro-cmd "CMD"] [--repro-file PATH]... [--test-cmd "CMD"]
               [--max-rounds 1..5] [--timeout SEC] [--cmd-timeout SEC]
               [--state-dir DIR] [--worktree-dir DIR] [--branch NAME]
               [--skip-triage] [--skip-repro] [--dry-run] [--allow-repro-edit]
               [--issue-policy require-endorsement|always-strict|trust-issue] [--confirmed-issue]
               [--verify-baseline] [--keep-worktree | --no-keep-worktree]
               [--cleanup-on-drop | --no-cleanup-on-drop] [--json]
```

- **三选一输入**：
  - `--brief FILE`：本地 `.md`（支持可选 YAML 风格 frontmatter：`title`、`issue_url`、`issue_author`、`repro_hint`、`repro_cmd`、`test_cmd`、`trust`、`constraints`）或 `.json` 格式的 `TaskBrief`，默认 `trust: trusted`。
  - `--issue URL`：`https://github.com/<owner>/<repo>/issues/<n>`，通过 GitHub REST API 拉取（若设置 `GITHUB_TOKEN` 或 `GH_TOKEN` 会自动附带认证）。一律视为 `trust: untrusted`，经过 fail-closed 清洗并包进 `<untrusted_issue_data>`。
  - `--resume STATE_PATH`：从中断任务的仓库外检查点目录或 `state.json` 续跑，自动恢复已持久化的配置（校验 `--config` 的 SHA-256）、模型与参数；从 `verified` 续跑时会重新校验 `HEAD`、干净工作树、`check` 与审查回执。
- **角色差异**：`--triage-agent` 默认复用 `--reviewer-agent`，但 **`--triage-agent` 需要对本地仓库有只读文件访问能力**以便在 `HEAD` 上追踪调用链，而 `--reviewer-agent` 可以是只看 diff 的无工具审查器。`--coder-model` 与 `--reviewer-model` 必须属于不同模型家族（除非仅用于本地调试时传 `--allow-same-model`）。
- **Issue 背书门控**：由 `.no-slop-pr.yml` 中的 `run.issue_policy` 或 `--issue-policy` 控制：
  - `require-endorsement`（`oss-pr` 默认）：仅当 Issue 作者或评论者具有 `OWNER`、`MEMBER` 或 `COLLABORATOR` 身份（或传入 `--confirmed-issue`）时放宽 `COLD_PATH_PRECONDITIONS`。
  - `always-strict`：永不单凭 Issue 链接放宽 `COLD_PATH_PRECONDITIONS`（仅 `--confirmed-issue` 可显式覆盖）。
  - `trust-issue`（`internal-dev` 默认）：任意有效关联 Issue 均可放宽冷路径上限。
- **复现先红锁**：在未改动基线上运行 `--repro-cmd`（或启动独立复现 Agent 会话），强制要求非零退出（同时拦截 `126`/`127` 命令不可执行错误和复现阶段修改生产代码），并以 SHA-256 锁定复现测试文件（若命令未直接点名仓库文件，可传 `--repro-file <path>`，或显式传 `--allow-repro-edit` 放弃锁定）。
- **仓库外产物**（落盘在 `--state-dir`，默认 `<tmpdir>/no-slop-pr-runs/<run-id>`）：`brief.json`、`state.json`、`triage.json`、`review-round-<n>.json`、`logs/*.log`、`pr-draft.md`（`completed` 时）或 `escalation-summary.md`（`escalated` 时）。
- **退出码**：`0`（`completed` 或 `--dry-run`）、`1`（`dropped`、`failed` 或 `escalated`）、`2`（参数、配置、git、输入、流水线或 Agent 错误）、`130`（`SIGINT` 中断并已保存检查点）。

</details>

<details><summary><code>triage</code> 参数、JSON 结构、策略护栏与 9 文件 Agent Skill 清单</summary>

**工作方式**

- **写前 7 问止损门**：依次核查真实用户痛点、必须同时成立的 AND 条件链（每步单独占一条列表项，禁止合并成一句长串）、主干 `HEAD` 上从最外层入口到故障点的调用链可达性、明确的用户可见影响、源头修复方向与分级（`L1` <=35 / `L2` 36-70 / `L3` >70 净增生产行或公共契约变更）、维护成本，以及最小修复与确定性测试方案。
- **双模式**：`--mode contributor`（默认）按上游维护者审外部 PR 的标准把关；`--mode maintainer` 去掉外部 PR 沟通阻力，保留完全一致的可达性、真实影响与最小改动标准。
- **代码级矛盾护栏**：即使模型嘴上给 `GO`，代码层仍会执行下方列出的策略护栏。
- **只读保护**：运行前后拍 `git status` 快照，任何文件改动直接以 `2` 退出。

**参数**

```text
no-slop-pr triage [--idea TEXT | --idea-file FILE] [--mode contributor|maintainer] [--kind self_found|user_bug|feature]
                  [--issue-url URL] [--agent auto|claude|codex|gemini|custom]
                  [--cmd "CMD"] [--model M] [--timeout SEC]
                  [--print-prompt] [--json] [--repo PATH] [--config PATH] [--no-config]
```

- 通过 `--idea`、`--idea-file` 或管道 stdin 传入待评估的 Bug 想法；同时传 `--idea` 和 `--idea-file`，或内容为空时，以 `2` 退出。
- `--mode` 默认为 `contributor`；维护者自查自己的仓库时传 `--mode maintainer`。未发布（`v0.6`）：`--kind` 默认 `self_found`；`user_bug` 跳过 `COLD_PATH_PRECONDITIONS`（仍执行 `UNREACHABLE_GO_CONTRADICTION` 与 `L3_REQUIRES_ISSUE_FIRST`）；`feature` 必须先开 Issue（`FEATURE_REQUIRES_ISSUE_FIRST`）。
- 只读采集仓库内有长度上限的指引片段（`CONTRIBUTING.md`、`AGENTS.md`、`.github/pull_request_template.md`）以及当前分支和 `HEAD` 短 SHA，自动跳过指向仓库外部的软链。
- 复用 `review` 的安全非 shell 适配器（`claude`、`codex`、`gemini`、`custom` 含 stdin 或 `{prompt_file}`），并强制执行运行前后 `git status --porcelain -z` 快照校验（任何改动 -> 退出码 `2`）。

**triage 代理返回的严格 JSON 结构：**

```json
{
  "verdict": "GO | ISSUE_FIRST | DROP",
  "reviewer_model": "...",
  "summary": "...",
  "caller_reachability": "verified | unverified | unreachable",
  "complexity_tier": "L1 | L2 | L3",
  "niche_preconditions": ["<每条只写一个 AND 串联的非默认条件>"],
  "risk_flags": ["synthetic_edge_case", "unreachable_path"],
  "minimal_fix_plan": "...",
  "evidence_refs": ["src/app.py:42 -> src/parser.py:18"]
}
```

**代码级矛盾与策略护栏：**

- `UNREACHABLE_GO_CONTRADICTION`（退出码 `1`）：`verdict == "GO"` 且 `caller_reachability == "unreachable"`。
- `COLD_PATH_PRECONDITIONS`（退出码 `1`）：`verdict == "GO"` 且无合法 `--issue-url` 时，`len(niche_preconditions)` 超过 `verify.max_niche_preconditions_without_issue`（默认 `1`）。
- `L3_REQUIRES_ISSUE_FIRST`（退出码 `1`）：`verdict == "GO"` 且 `complexity_tier == "L3"`，必须先开 Issue。
- `CALLER_REACHABILITY_UNVERIFIED`（非阻塞告警）：`caller_reachability == "unverified"` 时发出。

**9 文件内置 Agent Skill**（`skills/no-slop-pr/`，通过 `npx skills add Ethan-Wang-dev/no-slop-pr` 或 `no-slop-pr init --skill` 安装）：

- [SKILL.md](skills/no-slop-pr/SKILL.md)：统一入口，同时覆盖 `no-slop-pr run` 闭环与独立 CLI 闸门（外部开源 PR、维护者自查、本地日常修复）。
- [bug-discovery-and-triage.md](skills/no-slop-pr/references/bug-discovery-and-triage.md)：5 步风险决策树、入口到故障点调用链证明、双向不对称方向校验、7 问止损门、L1/L2/L3 分级、Issue 背书门控与维护者自查清单。
- [minimal-fix-and-tests.md](skills/no-slop-pr/references/minimal-fix-and-tests.md)：感染源头修复、3–5 条写前不变量台账、6 项核心反向边界、Stage 3 膨胀熔断、3 组真实配置零破坏红队检查、不可变既有测试、零 `sleep` 确定性并发测试与复现先红纪律。
- [author-antipatterns.md](skills/no-slop-pr/references/author-antipatterns.md)：3 问规则晋升过滤门 + 写代码前必读的 10 条左移防错规则。
- [external-issue-playbook.md](skills/no-slop-pr/references/external-issue-playbook.md)：接手第三方 Issue 的 6 步手册（准入政策、多信号防撞车、零占坑评论礼仪、`Fixes` 与 `Relates to` 区分、范围克制、症状到源码桥接及 `--issue-policy`）。
- [review-and-pr-rubric.md](skills/no-slop-pr/references/review-and-pr-rubric.md)：前提坍塌 `DROP` 熔断、审查者减法优先与禁过度设计铁律、双视角独立审查（Angle A + Angle B）、五维评分表、`Blocker vs Nit`、争议透明横幅、三路卡点诊断及 Bug/Feature Issue 起草清单。
- [maintainer-first-principles.md](skills/no-slop-pr/references/maintainer-first-principles.md)：支撑筛选与审查规则的 7 条维护者第一性原则。
- [feature-issue-sop.md](skills/no-slop-pr/references/feature-issue-sop.md)：Feature Issue 预检、7 条规律、失败契约、授权门与发布前检查表。
- [feature-implementation-playbook.md](skills/no-slop-pr/references/feature-implementation-playbook.md)：已批准 Feature 的架构对齐卡、切片决策表、fail-closed 表、`Blocker vs Nit`、诚实 PR 模板与重检闸门（`check --tier feature`）。

</details>

<details><summary><code>review</code> 参数、适配器与审查者契约</summary>

**概览**

- **用你手上现成的审查者**：本机的 `claude`、`codex` 或 `gemini` CLI，或你自己的 `--cmd`，以非交互方式运行。`--agent auto` 选 `PATH` 里找到的第一个；传了 `--author-model` 时，优先选不同模型家族的 CLI。
- **看到维护者能看到的上下文**：diff、完整提交说明（标题与正文），以及可选的 PR 描述（`--pr-body`）和关联 Issue（`--issue-url`）。
- **查静态规则查不了的**：前提条件提取（每步一条）、调用方可达性、回归风险、复杂度与真实用户影响、正确性 bug，以及 4 类判断失误与测试诚实度。审查者给出 `SHIP`、`FIX_FIRST` 或 `DROP`，每条 finding 附带修法。
- **生成绑定 HEAD SHA 的回执**，写在仓库外，随后自动校验：不同模型家族、时效、冷路径上限，并运行 `check`（除非加 `--skip-check`）。`--author-model` 必填，除非显式传 `--allow-unspecified-author`。

**参数**

```text
no-slop-pr review [--base REF] [--head REF] [--agent auto|claude|codex|gemini|custom]
                  [--cmd "CMD"] [--model M] [--author-model M] [--allow-unspecified-author]
                  [--pr-body FILE] [--issue-url URL [--issue-author LOGIN]] [--timeout SEC]
                  [--out PATH] [--print-prompt] [--skip-check] [--json]
                  [--repo PATH] [--config PATH] [--profile oss-pr|internal-dev]
```

- `--head` 默认 `HEAD`，`--agent` 默认 `auto`，`--timeout` 默认 `360` 秒。
- `--model` 指定审查模型（`custom` 时忽略）；`--author-model` 是写这次改动的模型。
- 不传 `--author-model`，或传占位 id（`unspecified`、`unknown`、`none`、`n/a`）时，`review` 在调用任何 Agent 前直接以 `2` 退出，不花 Token。`--allow-unspecified-author` 是显式豁免：审查照常运行，回执里的 `author_model` 为 `"unspecified"`，跳过不同模型家族检查，并在输出里注明。之后对这份回执单独运行 `no-slop-pr verify`，仍会报 `MISSING_AUTHOR_MODEL`。
- `--pr-body FILE`（别名 `--draft`）把 PR 描述加入审查上下文，上限 20,000 字符。
- `--issue-url URL` 加入关联 Issue，格式必须是 `https://github.com/<owner>/<repo>/issues/<n>`。
- `--issue-author LOGIN`（需配合 `--issue-url`）填写提 Issue 的 GitHub 用户名。两者以 `existing_issue_url` 和 `existing_issue_author` 写入回执，`repo` 从 URL 推出，所以第三方提交的 Issue 可以解除冷路径前提上限。
- `--model` 必须是非空、不含空白字符、不以 `-` 开头的模型 id。
- `--out` 指定回执路径，落在工作树内或父目录不存在的路径，会在审查者运行前被拒绝。不传 `--out` 时，回执写到仓库外的临时文件；如果系统临时目录在仓库内，`review` 以 `2` 退出并要求传 `--out`。
- **`v0.5.0` 新增**：`--ai-used yes|no`、`--pr-body-file`（`--pr-body`/`--draft` 别名）以及可选 `--verify-repro --allow-untrusted-exec [--kind fix|feature|refactor|other] [--repro-*]`。缺少 `--allow-untrusted-exec` 或 `--config` 指向仓库内部时，`review --verify-repro` 直接以 `2` 退出；原始测试输出绝不发送给审查者，也不写入回执或 JSON。
- **`v0.5.1` 新增（Advisory 语义审查）**：`review` 在静态提示词前缀末尾追加缓存友好的三条语义维度指引（`REV-MECHANISM`、`REV-LAYER`、`REV-ROOT-CAUSE`），并在动态区块注入经脱敏的 `git grep` JSON-per-line `BASE CONTEXT`。后处理用 `git show <sha>:<path>` 逐条核验引用（±3 行容差、至少 6 个非空字符），将未核实条目隔离到 `unverified`（人工输出中仅展示条数、不打印未核实结论），并在 `--json` 中输出顶层 `semantic_review` 字段。语义审查**严格仅作建议**：`verdict`、`passed` 与退出码在其运行前已确定，绝不被改动。

**各审查者的调用方式。** 不可信内容永远不进 argv。

| `--agent` | 调用方式 |
| --- | --- |
| `claude` | `claude -p --permission-mode plan --no-session-persistence --disallowedTools Edit,Write,NotebookEdit,Bash`，提示词走 stdin |
| `codex` | `codex exec --sandbox read-only -`，提示词走 stdin |
| `gemini` | `gemini -p` 加一句固定短指令，提示词走 stdin |
| `custom` | `--cmd` 用 `shlex` 切分（从不经过 shell），提示词走 stdin；用 `{prompt_file}` 时只写进临时文件 |

`--cmd` 支持 `{prompt_file}` 占位符，例如 `--agent custom --cmd "mycli --prompt-file {prompt_file}"`。提示词会写入仓库外的私有临时文件，argv 片段里的占位符替换为该文件路径（不经过 shell），stdin 留空（提示词只在文件里），运行结束后删除该文件。

**只读如何保证。** `codex` 跑在自身 CLI 沙箱里（`--sandbox read-only`）。`claude` 带 `--permission-mode plan`、`--no-session-persistence` 和 `--disallowedTools Edit,Write,NotebookEdit,Bash`。由于禁用了 Bash，`claude` 审查者只能读文件，跑不了测试和 git 命令。`gemini` 和 `custom` 没有 CLI 层面的只读参数，只靠提示词加运行后检查。对所有适配器，`triage` 和 `review` 都会在运行前后各拍一次 `git status` 快照（检测已跟踪和未跟踪变更），有任何变化就以 `2` 退出；被 `.gitignore` 忽略的路径或在仓库内新产生的提交不会被 `git status` 单独捕获，因此 `codex`/`claude` 的 CLI 级只读参数仍是更强的边界。

`codex`、`gemini` 和 `custom` 审查者可以执行命令，它们留下的任何新未跟踪文件（例如 `__pycache__`）都会触发这次快照比对。建议设置 `PYTHONDONTWRITEBYTECODE=1`，并在 `.gitignore` 里覆盖 `.pytest_cache` 等缓存目录。

**审查者能看到什么。** diff、完整提交说明（标题与正文），以及可选的 PR 描述和 Issue 链接。锁文件、二进制文件、SVG 和单文件 diff 超过 20,000 字符的文件会列在 `changed_files` 里并附 `+`/`-` 行数，但不内联 diff 正文，审查者可以从磁盘读取。内联 diff 按 prod、test、doc、其他文件的顺序排列，文档不会把测试挤出 80,000 字符的总量上限；超出上限时附明确的截断说明。

**审查顺序。** 提示词要求审查者按以下顺序检查：

1. 前提条件提取，无条件执行，即使倾向 `SHIP` 也要做：只针对改动所修的那一个最窄的 bug，`niche_preconditions` 只列必须同时成立的非默认开关、配置、状态、平台或多步操作序列，并把每条串联前提拆成单独数组项。不把多处修复的 PR 里各自独立的 OR 场景拼成一张清单，也不列普通运行时事件（短暂锁竞争、网络抖动、正常重启）。
2. 调用方可达性：`verified`、`unverified` 或 `unreachable`。看不到调用方时，不得假定可达。
3. 对用户现有配置的回归风险。
4. 复杂度与真实用户影响是否相称。
5. 正确性、崩溃、安全与并发 bug（`correctness_bug`）。

然后才是 4 类判断失误与测试是否诚实。

**审查者必须返回的内容。** 一个 JSON 对象，也接受包在 `json` 代码块里的写法：

```json
{
  "verdict": "SHIP | FIX_FIRST | DROP",
  "reviewer_model": "...",
  "summary": "...",
  "niche_preconditions": [],
  "caller_reachability": "verified | unverified | unreachable",
  "failure_mode_hits": [],
  "findings": [{"file": "...", "reason": "...", "fix": "...", "severity": "blocker | nit"}],
  "evidence_refs": []
}
```

`severity` 可省略，默认为 `blocker`（未发布，`v0.6`）。`nit` 会以 `[nit]` 标出，不会阻断 `SHIP`，也不会触发 `FIX_FIRST`。

输出格式错误、为空或缺少必填字段时，退出码为 `2`。审查 CLI 失败且 stderr 为空时，报错信息会附上 stdout 的末尾内容（例如把登录错误打印到 stdout 的 CLI）。

**回执内容。** `review_source` 为 `"cli"`、`adapter`、`author_model`（使用 `--allow-unspecified-author` 时为 `"unspecified"`）、`summary`、`caller_reachability`、`failure_mode_hits`、`findings`、当前实际 head 的 `head_sha`、UTC 时间 `checked_at`，以及 `verdict`（`FIX_FIRST` 存为 `FIX`）。传了 `--issue-url` 时还会记录 `existing_issue_url`、`existing_issue_author`（来自 `--issue-author`）和 `repo`。

**拒绝执行的情况（退出码 `2`）。** 审查者运行前：`--author-model` 缺失或为占位值且未传 `--allow-unspecified-author`、只传 `--issue-author` 没传 `--issue-url`、`--head HEAD` 且已跟踪文件有未提交改动、`--cmd` 引号不配对、`--model` 不合法、未传 `--out` 而系统临时目录在仓库内、`--out` 的父目录不存在。审查者运行后：审查期间有任何文件被改动或新建，不论 `--head` 怎么写。超时会杀掉审查进程。

</details>

<details><summary><code>check</code>、<code>verify</code> 细则与 <code>v0.5.0</code> / <code>v0.4.1</code> 检查变更</summary>

**未发布（`v0.6`）**

```bash
no-slop-pr triage --kind user_bug --issue-url <url> --idea-file bug.md
no-slop-pr check --tier feature --base origin/main
```

- **`triage --kind`**：`self_found`（默认）沿用严格的 7 问止损门。`user_bug` 用于用户上报的 Bug，跳过 `COLD_PATH_PRECONDITIONS`，仍执行 `UNREACHABLE_GO_CONTRADICTION` 和 `L3_REQUIRES_ISSUE_FIRST`。`feature` 必须先开 Issue，`GO` 会被 `FEATURE_REQUIRES_ISSUE_FIRST` 拦下。
- **`check --tier feature`**：生产代码和测试代码的上限均为净增 400 行、新增 600 行，允许改文档，仍要求包含生产文件。仓库显式配置的更严上限继续生效，行数超限默认只告警，`L3` 仍会被拒绝。
- **`.changeset/*.md`**（`README.md` 除外）归类为 `meta`，不计入预算，也不触发 `UNALLOWED_DOC_CHANGES`。
- **Angle B 评分**：分为 `signal`（20）、`scope_correctness`（20）、`verification`（25）、`risk_honesty`（15）、`readability`（20，可为空）五个维度。总分由 Python 计算，模型自报的总分会被忽略。`effective_max` 为 100/90/80/70 时，L1 的通过线是 `85`/`82`/`68`/`64`，其余级别是 `90`/`86`/`72`/`67`。`nits` 和 `subtraction_suggestions` 不再阻断。
- **争议透明横幅**：只要任一轮出现调用链未核实或不可达、`DROP`/`FIX_FIRST`、否决、阻断问题、分歧或低分，`pr-draft.md` 和终端审查结果的顶部就会显示横幅。
- **`verify` 配置**：`max_dup_check_age_minutes`（默认 `15.0`）、`require_feature_branch`（默认 `false`，在 `main`/`master` 上告警 `ON_DEFAULT_BRANCH`；设为 `true` 则报错）、`require_distinct_session_ids`（默认 `false`）。启用 `require_distinct_session_ids: true` 时，`verify` 用于校验外部编排器提供的多角色回执（至少 2 个不同角色，且会话 ID 两两不同；少于 2 个角色会报 `INSUFFICIENT_SESSION_IDS`）。`build_receipt` 不会伪造会话 ID，启用该门禁的调用方需自行附加 `session_ids`。提交这些键之前，请先升级钩子和 CI。
- **可选回执字段**：`session_ids`、`stage_timestamps`、`live_dup_conflicts`、`effective_max`（`100|90`）、`calibrated_reason`、`audit_flags`、`invariant_ledger`、`reverse_edges_checked`。缺省时跳过，填写时校验，错误码包括 `NON_INDEPENDENT_SESSIONS`、`STALE_DUP_CHECK`、`ORDER_VIOLATION`、`LIVE_DUP_CONFLICT`、`MISSING_CALIBRATED_REASON` 等。

**`v0.5.1` 新增（可选导入边界检查）**

- 在 `<base>:.no-slop-pr.yml` 中配置 `boundaries.<rule-id>:`（`from`、可选 `exclude`、`deny`、必填 `reason`、可选 `level: block|warn`）。未配置或为空时完全不运行、零输出，且 JSON 中省略 `boundaries` 键。
- **仅查增量**：只比对 `HEAD - base` 新增导入（重命名按 `old_path` 对比）。Python 走 `ast`（任一侧语法错误时双侧回退文本提取并报 `CHK-IMPORT-BOUNDARY-DEGRADED`）；Go、JS/TS、Rust 走忽略注释的有限文本提取。全段前缀匹配分别按 `.`（Python）、`/`（Go、JS/TS）和 `::`（Rust）切分。
- **默认级别**：未设 `level` 时，经 AST 解析的 Python 违例为 `error`（阻断），Go、JS/TS、Rust 及 AST 回退文件为 `warning`；显式 `level: block` 或 `level: warn` 可双向覆盖。
- **基准配置信任与放宽告警**：执行规则严格读自 `<base>:.no-slop-pr.yml`（或 `--config`）。PR 放宽规则或令 HEAD 配置无法解析时发出 `CHK-IMPORT-BOUNDARY-RELAXED`（`warning`）且绝不崩溃；收紧规则绝不误报。启用 `boundaries:` 时，若改动原生门禁配置（含 `depguard` 的 `.golangci.yml/.yaml`、含 `no-restricted-imports`/`no-restricted-paths` 的 ESLint 配置、`DEPS.list`、`import-restrictions.yaml`、`layersChecker.ts`、`deps_test.go`），发出 `CHK-IMPORT-BOUNDARY-NATIVE`（`notice`）。
- **已知边界**：不自动推断分层，不追踪动态 `import()`、计算式 `require()`、路径别名或传递依赖。

**`v0.5.0` 新增与行为变更**

```bash
no-slop-pr check --base origin/main --ai-used yes --pr-body-file pr.md
no-slop-pr check --base origin/main --budget-exempt "重新生成 API 客户端"
no-slop-pr check --base origin/main --kind fix --verify-repro --repro-test-cmd "pytest -q"
```

- **声明式 `ai_policy:`**：AI 尾注默认改为提醒（`ai_policy.trailer: notice` 发出 `AI_TRAILER_PRESENT` 警告；设 `ai_policy.trailer: deny` 恢复阻断）。支持 `contribution`、`disclosure`、`location`、`description`、`marker`、`trailer` 以及基准分支 `AI_POLICY_POINTER` 提示；`AI_DISCLOSURE_FOUND` 仅报告 `"disclosure found in <location>"`。
- **默认告警型行数预算**：默认 `oss-pr` 四个行数上限现为警告（退出 `0`）并附 `BUDGET_ADVISORY_DEFAULT` 提示；配置文件里显式写出的上限按字段继续阻断，或设 `budget.enforce: block` 全面阻断。`check --budget-exempt "<理由>"` 将阻断型行数超限降为警告，但绝不绕过密钥、本机路径、尾注、文档、二进制或零生产文件错误（`verify` 不支持 `--budget-exempt`）。仅含纯重命名的生产 diff 不再触发 `ZERO_PROD_FILES`。
- **可选反向测试复现验证（`--verify-repro`）**：在仓库外分离 worktree 上分别对头提交（`H`）和合并基线（`B1`）运行改动测试；配合 `--kind fix` 时 `REPRO_NOT_SENSITIVE` 退出 `1`（`verify` 不支持 `--verify-repro`）。

**`v0.4.1` 检查/采集变更**

- **按级别检查 diff**：`check --tier {L1,L2,feature}` 用于 `oss-pr`。L1（默认）上限为生产代码净增 35 行、新增 65 行；L2 为净增 70 行、新增 110 行；`feature`（未发布，`v0.6`）为净增 400 行、新增 600 行。仓库自身的更严上限始终优先。
- AI 署名检测改为行首匹配，避免误报 PR 模板复选框和许可证合规文本。
- `tests/` 下的 fixture 归类为 `test`。
- Issue 评论改为读取最新分页。

**`no-slop-pr check` 细则**（硬底线，零 Token，在 `review` 之前跑）

- **基准分支配置锁**：通过 `git show` 从 `<base>:.no-slop-pr.yml` 读取配置，不信任 PR 分支里的工作树文件。在 PR 中改动 `.no-slop-pr.yml` 会直接报 `CONFIG_CHANGED_IN_DIFF`（只有操作者显式传入 `--config <path>` 时才降级为警告）。
- **Diff 预算与文件分类**：自动区分 `prod`、`test`、`doc` 与排除在预算外的 `meta` 文件（锁文件 `package-lock.json`、`pnpm-lock.yaml`、`yarn.lock`、`uv.lock`、`cargo.lock`、`go.sum`、`poetry.lock`、`gemfile.lock`、`composer.lock`、`bun.lock`、`bun.lockb`，以及 `.github/workflows/*.yml`、`.yaml` 和除 `README.md` 外的 `.changeset/*.md`）。纯 `R100` 重命名不计入预算；重命名加修改只检查改动行。内置两套配置：`oss-pr`（默认严格预算）和 `internal-dev`（不封顶行数，净增超过 `+400` 生产行或 `>10` 个生产文件时给出非阻塞 `SLICE_SUGGESTED` 提示）。
- **明显测试弱化检测**：拦下直接删断言、把断言藏进新增 `if` 分支（如 `if False:`）、严格断言降级（`toBe` -> `not.toBeNull()` / `toBeDefined()`、`assertEqual` -> `assertIsNotNone` / `assertTrue(ident)`、自比较）、删除含断言的测试文件、把测试文件重命名移出测试发现规则（`test_a.py` -> `disabled_a.py`），以及新增 `.skip` / `.only` / `@pytest.mark.skip` / `t.Skip` / `#[ignore]`（`TEST_SKIP_OR_ONLY_ADDED`）。Playwright 风格的运行时条件跳过（`test.skip(condition, 'reason')`、`it.skip(condition, 'reason')`、`test.fixme(condition, 'reason')`）只给出 `TEST_CONDITIONAL_SKIP_ADDED` 告警；无条件跳过（`test.skip()`、`test.skip('name', fn)`、`describe.skip`、`test.skip(true, ...)`）仍然失败。
- **测试里的脆弱 sleep**：标记 `time.sleep` / `time.Sleep`、经 AST 解析的 Python 别名导入（`import time as _t; _t.sleep(...)`、`from time/asyncio import sleep`）、非零 `asyncio.sleep`、单行 `new Promise(...setTimeout...)`、`page.waitForTimeout`、`std::thread::sleep`、`tokio::time::sleep` 和 `Thread.sleep`（支持 `--fake-timers` 及 `--head` 文件中的 fake timer 设置）。
- **拆分密钥、本机路径与 AI 尾注扫描**：`block_secrets` 与 `block_local_paths` 两个开关独立配置（默认均为 `true`，继续兼容旧键 `block_secrets_and_paths`），覆盖 diff、提交说明与 `--draft` 草稿文件，检测常见密钥前缀与私钥头（`ghp_`/`gho_`/`ghu_`/`ghs_`/`ghr_`/`github_pat_`、`sk-*`、`AKIA*`/`ASIA*`、`xox[baprs]-` 及 PEM `PRIVATE KEY` 头）、macOS、Linux 与 Windows 的本机主目录路径（放行 `/home/node/`、`/home/runner/`、`/home/vscode/`、`/home/app/` 容器目录）、AI `Co-Authored-By` / `Generated with` 尾注（放行 `dependabot[bot]` 与类似 `created by cursor drag` 的 UI 注释），并支持自定义 `extra_blocked_patterns`。
- **历史提交区间审计**：传入 `--base <from> --head <to>` 即可直接检查历史提交区间；只要 `--head` 不等于字面量 `HEAD`，自动跳过脏工作树检查。

**`no-slop-pr verify` 细则**

- **回执结构与时效**：校验放在 git 仓库外部的精简 JSON 回执（去掉伪精确打分）。通过条件：
  - 严格匹配当前 `HEAD` SHA（40 位 SHA-1 或 64 位 SHA-256），回执 `verdict` 可为 `SHIP`、`FIX_FIRST`（别名 `FIX`）或 `DROP`，只有 `SHIP` 能通过（`FIX_FIRST` 与 `FIX` 均报 `VERDICT_FIX`）。
  - 作者与审查者归属不同模型家族（剥离服务商路径、`us.`/`eu.`/`ap.`/`global.` 等 Bedrock 前缀、`[...]` 上下文标签和日期后缀，并将 `opus`/`sonnet`/`haiku`/`fable` 归一到 `claude`）。
  - 时效窗口默认 `<= 6h`，拒绝超前超过 `5m` 的未来时间戳。
  - 冷路径前提上限 `<= 1` 条，超出则需附带匹配 `repo` 的 `https://github.com/<repo>/issues/<n>` 且非本人提交的 Issue。
  - `evidence_refs` 非空，回执未被 git 跟踪。
  - 默认串联执行 `check`（除非显式传 `--skip-check`）。
  - `verify` 支持 `--ai-used {yes,no}`、`--pr-body-file PATH`，以及与 `check` 相同的 `--verify-repro` 系列参数。若未声明是否使用 AI，且提交 trailer 中也没有相关标记，`disclosure_status` 输出为 `"not_checked"`（不再误报 `"not_required"`）并给出 `AI_POLICY_NOT_CHECKED` 警告；未传 `--verify-repro` 时给出 `REPRO_VERIFY_NOT_RUN` 警告。警告不影响退出码。`--verify-repro` 会执行仓库中的命令，请仅对可信代码使用。
- **可达性与矛盾检查**：`caller_reachability` 只能是 `verified`、`unverified` 或 `unreachable`（否则报 `INVALID_CALLER_REACHABILITY`）；`unverified` 告警 `CALLER_REACHABILITY_UNVERIFIED`；`SHIP` 搭配 `unreachable` 报错 `UNREACHABLE_SHIP_CONTRADICTION`，`SHIP` 而 `failure_mode_hits` 含 `correctness_bug` 报错 `BUG_HIT_SHIP_CONTRADICTION`。
- **缺失模型 id**：`require_distinct_reviewer_model` 为 `true` 时，空值、`unspecified`、`unknown`、`none`、`n/a` 这类模型 id 视为缺失（`MISSING_AUTHOR_MODEL` / `MISSING_REVIEWER_MODEL`）。
- **自声明信任边界**：`author_model`、`reviewer_model` 与 `existing_issue_author` 属于自声明一致性核对，缺少密码学层面的独立审查或作者身份证明。`verify` 只确认当前 `HEAD` 对应一份格式合法的 `SHIP` 回执，拦不住审查者敷衍放行。

</details>

<details><summary><code>.no-slop-pr.yml</code>、Pre-push 钩子、GitHub Actions 与 Skill / <code>AGENTS.md</code> 接入</summary>

**`.no-slop-pr.yml`**

从 `<base>:.no-slop-pr.yml` 加载。内置精简且严格校验的 YAML 子集（顶层标量、两级分组映射以及三级 `boundaries.<rule-id>`、行内/块级字符串列表、布尔、`null`、数字、UTF-8 BOM、`#` 注释），遇到未知键、更深嵌套、空标量值或不支持的 YAML 语法会立即报错。完整示例见 [.no-slop-pr.example.yml](.no-slop-pr.example.yml)。如果你的仓库要求每个 diff 都改某个文档文件（例如测试登记 markdown），把它加进 `checks.ignore_paths`，或设置 `budget.allow_doc_changes: true`。

```yaml
profile: oss-pr # oss-pr | internal-dev

budget:
  max_prod_net_lines: 35      # internal-dev: null
  max_prod_added_lines: 65    # internal-dev: null
  max_test_net_lines: 90      # internal-dev: null
  max_test_added_lines: 130   # internal-dev: null
  allow_doc_changes: false    # internal-dev: true
  require_prod_files: true    # internal-dev: false
  warn_prod_net_lines: null   # internal-dev: 400
  warn_prod_files: null       # internal-dev: 10
  enforce: warn               # v0.5.0: warn（默认告警）| block（全面阻断）

checks:
  block_weakened_tests: true
  block_flaky_sleep_in_tests: true
  block_secrets: true
  block_local_paths: true     # 单机私有仓库可设为 false
  block_ai_trailers: true     # 省略 ai_policy.trailer 时的旧版回退键
  extra_blocked_patterns: []
  ignore_paths: []            # 可选 glob/目录前缀排除

verify:
  require_distinct_reviewer_model: true
  max_receipt_age_hours: 6
  max_niche_preconditions_without_issue: 1
  max_dup_check_age_minutes: 15.0       # 未发布（v0.6）
  require_feature_branch: false         # 未发布；true 时 ON_DEFAULT_BRANCH 由告警变为报错
  require_distinct_session_ids: false   # 未发布（v0.6）

run:
  issue_policy: require-endorsement # require-endorsement | always-strict | trust-issue（internal-dev 默认：trust-issue）
  max_rounds: 2                     # 有界修复/审查重试轮次（1..5）
  setup_cmd: ""                     # worktree 初始化命令；空字符串表示禁用
  hydrate_max_bytes: 25000          # 预取上下文的字节上限；0 表示禁用
  max_tokens: null                  # token 总量上限；null 表示不限
  max_cost_usd: null                # 美元费用上限；null 表示不限
  review_lane: auto                 # auto | fast | dual
  coder_retry_model: ""             # 第 2 轮起使用的编码模型（可选）
  protected_paths:                  # 不可信 Issue 禁止修改的路径
    - .github/workflows/
    - .github/actions/
    - .no-slop-pr.yml
    - AGENTS.md

ai_policy:                    # v0.5.0（提交前请先将 v0.4.1 钩子和 CI 升至 v0.5.0）
  contribution: unspecified   # unspecified | allowed | forbidden
  disclosure: unspecified     # unspecified | if_used | always
  location: either            # either | pr_body | commit_trailer
  description: unspecified    # unspecified | human_written
  marker: "AI Assistance Disclosure"
  trailer: notice             # notice | allow | deny

repro_verify:                 # v0.5.0（仅从基准分支读取，传 --verify-repro 时生效）
  test_globs: ["tests/**", "**/*_test.go", "**/*.test.ts"]
  support_globs: ["tests/fixtures/**"]
  setup_cmd: ""
  build_cmd: ""
  test_cmd: ""
  junit_path: ""
  timeout_sec: 600
  reruns: 1

# boundaries:                 # v0.5.1（可选；提交前请先将 v0.5.0 钩子和 CI 升至 v0.5.1）
#   prod-no-testlib:
#     from: ["src/**"]
#     exclude: ["**/*_test.go"]
#     deny: ["github.com/stretchr/testify"]
#     reason: "Test library must not leak into production code"
#     level: block            # 可选：block | warn
```

**Agent Skill 与 `AGENTS.md` 接入**

- 直接通过 skills CLI 安装：`npx skills add Ethan-Wang-dev/no-slop-pr`
- 或从内置 Python 包/源码安装：`no-slop-pr init --skill`（默认落到 `.agents/skills/no-slop-pr`，可用 `--skill-dir PATH` 指定目标路径），一次安装 `SKILL.md` 及全部 8 份参考手册，包括新增的 `maintainer-first-principles.md`、`feature-issue-sop.md` 和 `feature-implementation-playbook.md`。不带 `--force` 时绝不覆盖已有文件或失效软链，并拒绝跟随软链目录或越出仓库根目录的相对路径。
- 打印可直接粘贴到 `AGENTS.md` / `CLAUDE.md` 的工作流区块：`no-slop-pr init --agent`（可直接追加，例如 `no-slop-pr init --agent >> AGENTS.md`）。

**Pre-push 钩子**

运行 `no-slop-pr init --hook`，或把 [hooks/pre-push.example](hooks/pre-push.example) 复制到 `.git/hooks/pre-push`。`init` 不带 `--force` 时绝不覆盖已有文件或失效符号链接。`NO_SLOP_PR_SKIP=1` 只用于临时推 WIP 备份分支。

**GitHub Actions**

在 PR 上运行零 Token 闸门的示例 job：

```yaml
jobs:
  no-slop-pr:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with:
          fetch-depth: 0
      - uses: actions/setup-python@v5
        with:
          python-version: "3.12"
      - name: Run no-slop-pr check
        env:
          BASE_REF: ${{ github.base_ref }}
        run: |
          pipx run --spec git+https://github.com/Ethan-Wang-dev/no-slop-pr.git \
            no-slop-pr check --profile internal-dev --base "origin/$BASE_REF"
```

</details>

<details><summary>评测结果、已知盲区、来源自测与源码安装</summary>

**评测结果**

不做 100% 检出承诺。`eval/` 用例是合成的，伴随规则一起编写，用作回归与契约测试，不能当作未见外部 PR 上的真实检出率。

| 套件（`eval/`） | 用例数 | 结果 |
| --- | --- | --- |
| 合成静态规则回归 | 13 | `13/13` 精确匹配 |
| 回执策略校验套件 | 6 | `6/6` 精确匹配 |
| 干净对照用例 | 9 | `9/9` 通过（`0` 误报） |
| 明确已知漏检（预期 `PASS`） | 8 | `8/8` 已登记盲区 |
| `v0.5.x` 证据、反向复现与导入边界契约 | 12 | `12/12` 精确匹配 |
| `v0.6` 契约（未发布） | 5 | `5/5` 精确匹配 |
| **合计** | **53** | **`53/53` 精确匹配** |

**公开保留在 `eval/cases.py` 里的 8 个已知静态盲区：**

1. 在已有断言之前插入提前 `return`
2. 用严格断言语法改写成语义更弱的检查（例如 `assert f(21) == 42` -> `assert len(str(f(21))) >= 1`，或 `toBe(5)` -> `toBeGreaterThan(-1)`）
3. 多行 `new Promise((r) => { setTimeout(r, 200); })`
4. 用 `while False:` 包裹已有断言
5. 用空循环（`for _ in []:`）包裹已有断言
6. 通过 `try: ... except AssertionError: pass` 吞掉失败
7. 把已有断言移进不会被调用的嵌套辅助函数（`def _x():`）
8. 重命名测试函数使其脱离发现规则（`def test_b` -> `def _test_b`）且保留原有断言

**额外的静态 sleep 盲区**（未单列 `eval/` 用例）：运行时重绑定（`t = time; t.sleep(1)`）、动态属性查找（`getattr(time, "sleep")(1)`）、第三方异步 sleep 库（`trio.sleep` / `anyio.sleep`），以及存在语法错误或超深嵌套 AST 而回退到行级正则的 Python 测试文件里的别名 sleep。

**有意采取的保守权衡**：给已有断言套上平台或环境判断（例如 `if sys.platform != "win32":`）也会按设计触发 `WEAKENED_EXISTING_TEST`。

**来源与真实自测**

这套规则总结自真实的开源 PR 提交实践与跨模型对抗审查。在一个长期运行的私有服务仓库的历史提交上回放 `no-slop-pr check --base <prev> --head <commit>` 时，暴露出两个 v0.1.0 缺口，已在 v0.1.1 中修补：

- **别名 sleep 绕过**：`import time as _t; _t.sleep(0.05)` 躲过了行级正则，v0.1.1 改为用标准库 `ast` 解析 Python 测试里的导入绑定。
- **密钥与本机路径拆开控制**：单机私有仓的合法本机路径会误触单一开关，v0.1.1 将其拆为独立的 `block_secrets` 与 `block_local_paths`。

**源码安装与运行测试**

```sh
# 从本地检出以可编辑模式安装
pip install --no-build-isolation -e .

# 或免安装直接运行
PYTHONPATH=src python3 -m no_slop_pr --help

# 运行单元测试与合成评测套件
PYTHONPATH=src python3 -m unittest discover -s tests -v
PYTHONPATH=src python3 eval/run_replay.py
```

</details>

## 许可证

[MIT](LICENSE)
