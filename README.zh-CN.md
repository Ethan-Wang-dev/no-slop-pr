<div align="center">

# no-slop-pr

<p><a href="README.md">English</a> · <strong>简体中文</strong></p>

**仓库维护者阻拦 AI slop PR，我们专门创造 no AI slop PR。**

[![CI](https://github.com/Ethan-Wang-dev/no-slop-pr/actions/workflows/ci.yml/badge.svg)](https://github.com/Ethan-Wang-dev/no-slop-pr/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-3776ab.svg)
![Zero deps](https://img.shields.io/badge/deps-0%20%28stdlib%20only%29-2ea043.svg)
[![llms.txt](https://img.shields.io/badge/llms.txt-agent--ready-6e5494.svg)](llms.txt)

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="assets/demo-dark.svg">
  <source media="(prefers-color-scheme: light)" srcset="assets/demo-light.svg">
  <img alt="no-slop-pr 工作流程：AI Coding Agent -> no-slop-pr check（零 Token：diff 预算、测试与不稳定 sleep、密钥与泄露，不通过则本地修复）-> no-slop-pr verify（跨模型：绑定 HEAD SHA、不同审查模型、拦截冷门前提，不通过则放弃或重做）-> 干净可合入的 Clean PR 推上 GitHub" src="assets/demo-light.svg" width="820">
</picture>

<sub>给 AI Agent：直接读取 <a href="llms.txt"><code>llms.txt</code></a> 获取完整参数、配置键、退出码与信任边界。</sub>

</div>

## 快速开始

需要 Python 3.10+（仅用标准库，零第三方运行时依赖）和 `PATH` 中的 `git`。

```sh
# 用 uvx 直接运行（免安装）
uvx --from git+https://github.com/Ethan-Wang-dev/no-slop-pr.git no-slop-pr check

# 或用 pipx 全局安装
pipx install git+https://github.com/Ethan-Wang-dev/no-slop-pr.git

# 生成初始 .no-slop-pr.yml 并安装安全 pre-push 钩子
no-slop-pr init --hook
no-slop-pr check
no-slop-pr check --draft pr-body.md --json
no-slop-pr check --base <from-ref> --head <to-ref>
```

退出码：`0` = `PASS`，`1` = 闸门 `FAIL`，`2` = CLI 参数、配置或 git 错误。

**或直接贴给你的 Coding Agent：**

```text
先读：https://raw.githubusercontent.com/Ethan-Wang-dev/no-slop-pr/main/llms.txt
在 push 或提 PR 之前，运行：
  uvx --from git+https://github.com/Ethan-Wang-dev/no-slop-pr.git no-slop-pr check
所有报错都在代码、测试、commit 或 PR 草稿里修掉。禁止为了消音去改 `.no-slop-pr.yml`、
加 `--no-config` 或设置 `NO_SLOP_PR_SKIP=1`。
```

## 为什么 AI 提的 PR 会被关掉

在真实开源仓库里，AI 写的 PR 很少栽在语法上，通常死在四类判断失误上：

- **读源码拼出罕见条件链** — 串联 3–4 个几乎没人撞到的开关或故障态，还要往业务里塞重写复杂度。
- **把 1 行修复改肥** — 既有监听器加一个条件就能解，AI 偏要新增字段、抽方法、耦合构造函数（有时连审稿模型也会反向建议这么改）。
- **真入口到不了的“防御硬化”** — 只盯着中层函数收紧校验，应用实际走不到，反而可能弄坏用户现有的软链或本地配置。
- **低体感补洞与冗余测试** — 修用户根本看不到的缺口，顺手改动共享语义契约，或堆一堆拖慢 CI 的重复用例。

**代价谁来扛：**
- **开源维护者**：花时间审那些乍看像样、实际只加复杂度的补丁，最后只能关单、收紧队列，甚至拒收外部 PR。
- **提交者自己**：透支维护者信任，关单记录越积越多，以后真挖到好 Bug 也更难合入。

**`no-slop-pr` 改变了什么（按分工讲清楚）：**

| 受益方 | 实际结果 |
| --- | --- |
| **PR 本身** | 靠 `check` 在 `git push` 前守住最小 diff、诚实测试和零泄露的硬底线 |
| **维护者** | 队列更干净，少收罕见拼凑、过度设计和夹带私货的补丁 |
| **提交者** | 靠 `verify` 在提上 GitHub 前拦住冷门前提和敷衍自审；这套做法沉淀自 [9 个开源仓库的 80 单外部合入代码 PR](https://github.com/search?q=is%3Apr+is%3Amerged+author%3AEthan-Wang-dev+-user%3AEthan-Wang-dev+-repo%3Alegeling%2Fawesome-codex-pet&type=pullrequests)（2026-12-30 核验） |

## 为什么不用其他工具？

| 工具 | 定位与运行位置 | 检查重点 |
| --- | --- | --- |
| `peakoss/anti-slop` | 维护者侧 GitHub Action | PR 提交后拦截低信噪比 PR（体积、模板、元数据、贡献者历史） |
| `duriantaco/skylos` | 本地 CLI 与 PR 闸门 | 多语言 AST 扫描器，检查死代码、被删或被跳过的测试、安全漏洞、幻觉依赖包与密钥 |
| `miqdadbadjuber/anti-slop` / `dmmulroy/anti-slop` | Agent 规范手册 / TS Oxlint 规则 | 过滤泛泛的 AI 界面与文案（`miqdadbadjuber`），或低信噪比 TS/JS AST 模式（`dmmulroy`） |
| **`no-slop-pr`** | **提交者侧 pre-push 闸门** | 零第三方依赖（仅 Python 标准库）；diff 预算、测试弱化 / 别名 sleep / 泄露检测、基准分支配置锁定，以及可选的绑定 `HEAD` 的跨模型审查回执 |

## 核心工作流：硬闸门 + 跨模型审查回执

### 1. `no-slop-pr check` — 硬闸门（客观、零 Token、默认启用）

- **基准分支配置锁**：只从 `<base>` 读取规则，拦下在 PR 里修改 `.no-slop-pr.yml` 的改动。
- **Diff 预算控制**：约束 `prod`/`test` 改动规模，自动跳过锁文件与纯重命名。
- **测试完整性**：拦下弱化断言、新增跳过标记、把测试重命名移出发现范围，以及别名 sleep。
- **泄露与历史审计**：扫描 diff、提交说明、PR 草稿与历史区间里的密钥、本机路径和 AI 尾注。

### 2. `no-slop-pr verify` — 跨模型审查回执（可选）

```sh
no-slop-pr verify --template > /tmp/review-receipt.json
no-slop-pr verify --receipt /tmp/review-receipt.json
```

- **绑定当前 `HEAD`**：校验仓库外的 `SHIP` JSON 回执与当前 commit SHA 严格一致。
- **跨模型与时效校验**：检查作者与审查者分属不同模型家族、回执未过期且冷路径前提不超限。
- **诚实边界**：默认串联运行 `check` 并核对自声明字段一致性，不声称提供密码学级独立审查证明。

<details>
<summary>完整规则细则（check 与 verify）</summary>

**`no-slop-pr check` 细则**

- **基准分支配置锁**：通过 `git show` 从 `<base>:.no-slop-pr.yml` 读取配置，不信任 PR 分支里的工作树文件。在 PR 中改动 `.no-slop-pr.yml` 会直接报 `CONFIG_CHANGED_IN_DIFF`（只有操作者显式传入 `--config <path>` 时才降级为警告）。
- **Diff 预算与文件分类**：自动区分 `prod`、`test`、`doc` 与排除在预算外的 `meta` 文件（锁文件 `package-lock.json`、`pnpm-lock.yaml`、`yarn.lock`、`uv.lock`、`cargo.lock`、`go.sum`、`poetry.lock`、`gemfile.lock`、`composer.lock`、`bun.lock`、`bun.lockb`，以及 `.github/workflows/*.yml` 和 `.yaml`）。纯 `R100` 重命名不计入预算；重命名加修改只检查改动行。内置两套配置：`oss-pr`（默认严格预算）和 `internal-dev`（不封顶行数，净增超过 `+400` 生产行或 `>10` 个生产文件时给出非阻塞 `SLICE_SUGGESTED` 提示）。
- **明显测试弱化检测**：拦下直接删断言、把断言藏进新增 `if` 分支（如 `if False:`）、严格断言降级（`toBe` -> `not.toBeNull()` / `toBeDefined()`、`assertEqual` -> `assertIsNotNone` / `assertTrue(ident)`、自比较）、删除含断言的测试文件、把测试文件重命名移出测试发现规则（`test_a.py` -> `disabled_a.py`），以及新增 `.skip` / `.only` / `@pytest.mark.skip` / `t.Skip` / `#[ignore]`。
- **测试里的脆弱 sleep**：标记 `time.sleep` / `time.Sleep`、经 AST 解析的 Python 别名导入（`import time as _t; _t.sleep(...)`、`from time/asyncio import sleep`）、非零 `asyncio.sleep`、单行 `new Promise(...setTimeout...)`、`page.waitForTimeout`、`std::thread::sleep`、`tokio::time::sleep` 和 `Thread.sleep`（支持 `--fake-timers` 及 `--head` 文件中的 fake timer 设置）。
- **拆分密钥、本机路径与 AI 尾注扫描**：`block_secrets` 与 `block_local_paths` 两个开关独立配置（默认均为 `true`，继续兼容旧键 `block_secrets_and_paths`），覆盖 diff、提交说明与 `--draft` 草稿文件，检测常见密钥前缀与私钥头（`ghp_`/`gho_`/`ghu_`/`ghs_`/`ghr_`/`github_pat_`、`sk-*`、`AKIA*`/`ASIA*`、`xox[baprs]-` 及 PEM `PRIVATE KEY` 头）、本机主目录路径（`/Users/<user>/`、`/home/<user>/`、`C:\Users\<user>\`，放行 `/home/node/`、`/home/runner/`、`/home/vscode/`、`/home/app/` 容器目录）、AI `Co-Authored-By` / `Generated with` 尾注（放行 `dependabot[bot]` 与类似 `created by cursor drag` 的 UI 注释），并支持自定义 `extra_blocked_patterns`。
- **历史提交区间审计**：传入 `--base <from> --head <to>` 即可直接检查历史提交区间；只要 `--head` 不等于字面量 `HEAD`，自动跳过脏工作树检查。

**`no-slop-pr verify` 细则**

- **回执结构与时效**：校验放在 git 仓库外部的精简 JSON 回执（7 个必填字段 + 3 个可选字段，去掉伪精确打分）：严格匹配当前 `HEAD` SHA（40 位 SHA-1 或 64 位 SHA-256）、`verdict == "SHIP"`、作者与审查者归属不同模型家族（剥离服务商路径、`us.`/`eu.`/`ap.`/`global.` 等 Bedrock 前缀、`[...]` 上下文标签和日期后缀，并将 `opus`/`sonnet`/`haiku`/`fable` 归一到 `claude`）、时效窗口（默认 `<= 6h`，拒绝超前超过 `5m` 的未来时间戳）、冷路径前提上限（`<= 1` 条，超出则需附带匹配 `repo` 的 `https://github.com/<repo>/issues/<n>` 且非本人提交的 Issue）、非空 `evidence_refs`、回执未被 git 跟踪，并默认串联执行 `check`（除非显式传 `--skip-check`）。
- **自声明信任边界**：`author_model`、`reviewer_model` 与 `existing_issue_author` 属于自声明一致性核对，缺少密码学层面的独立审查或作者身份证明。`verify` 只确认当前 `HEAD` 对应一份格式合法的 `SHIP` 回执，拦不住审查者敷衍放行。

</details>

## 来源与真实自测

这套规则总结自真实的开源 PR 提交实践与跨模型对抗审查。在一个常驻运行 Bot 仓库的历史提交上回放 `no-slop-pr check --base <prev> --head <commit>` 时，暴露出两个 v0.1.0 缺口，已在 v0.1.1 中修补：

- **别名 sleep 绕过**：`import time as _t; _t.sleep(0.05)` 躲过了行级正则，v0.1.1 改为用标准库 `ast` 解析 Python 测试里的导入绑定。
- **密钥与本机路径拆开控制**：单机私有仓的合法本机路径会误触单一开关，v0.1.1 将其拆为独立的 `block_secrets` 与 `block_local_paths`。

## 已知局限

静态检查跑得快、零 Token，边界也直接写清：

- **语义级测试弱化**：在已有断言前提前 `return`、用 `try/except AssertionError` 吞错、塞进空循环，或把严格断言改写成语义更弱但语法仍严格的新断言，静态 diff 检查拦不住。
- **动态或多行 sleep**：多行 JS `setTimeout` Promise、Python 运行时重绑定（`t = time; t.sleep(1)`）、`getattr` 动态调用，以及第三方异步库（`trio` / `anyio`）里的 sleep 都不在静态覆盖内。
- **有意偏严的误报权衡**：给已有断言外包一层平台或环境 `if`（例如 `if sys.platform != "win32":`），也会按设计触发 `WEAKENED_EXISTING_TEST`。
- **自声明审查回执**：`verify` 校验回执结构、`HEAD` SHA 绑定、模型家族区分与时效窗口，无法在密码学意义上证明独立审查真实发生过。

<details>
<summary>评测明细与 8 个已知盲区（eval/cases.py）</summary>

不做 100% 检出承诺：`eval/` 用例是随规则同步编写的回归与契约测试，不代表对未见外部 PR 的真实检出率基准。

| 套件 | 用例数 | 结果 |
| --- | --- | --- |
| 单元测试（`tests/`，真实临时 git 仓库） | 34 | `34/34` 通过 |
| 合成静态规则回归（`eval/`） | 11 | `11/11` 精确匹配错误码 |
| 回执策略校验套件（`eval/`） | 6 | `6/6` 精确匹配错误码 |
| 干净对照用例（`eval/`） | 8 | `8/8` 通过（`0` 误报） |
| 明确已知漏检（`eval/`，预期 `PASS`） | 8 | `8/8` 已登记盲区 |

**公开保留在 `eval/cases.py` 里的 8 个已知静态盲区：**
1. 在已有断言之前插入提前 `return`
2. 用严格断言语法改写成语义更弱的检查（例如 `assert f(21) == 42` -> `assert len(str(f(21))) >= 1`，或 `toBe(5)` -> `toBeGreaterThan(-1)`）
3. 多行 `new Promise((r) => { setTimeout(r, 200); })`
4. 用 `while False:` 包裹已有断言
5. 用空循环（`for _ in []:`）包裹已有断言
6. 通过 `try: ... except AssertionError: pass` 吞掉失败
7. 把已有断言移进不会被调用的嵌套辅助函数（`def _x():`）
8. 重命名测试函数使其脱离发现规则（`def test_b` -> `def _test_b`）且保留原有断言

**补充静态 sleep 盲区**（未单列 `eval/` 用例）：运行时重绑定（`t = time; t.sleep(1)`）、动态属性查找（`getattr(time, "sleep")(1)`）、第三方异步 sleep 库（`trio.sleep` / `anyio.sleep`），以及因语法错误或超深嵌套 AST 而回退到行级正则的 Python 测试文件里的别名 sleep。

</details>

## 配置与接入

<details>
<summary>配置项（.no-slop-pr.yml）</summary>

从 `<base>:.no-slop-pr.yml` 加载。内置精简且严格校验的 YAML 子集（顶层标量、两级分组映射、行内/块级字符串列表、布尔、`null`、数字、UTF-8 BOM、`#` 注释），遇到未知键、空标量值或不支持的 YAML 语法会立即报错。完整示例见 [.no-slop-pr.example.yml](.no-slop-pr.example.yml)。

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

checks:
  block_weakened_tests: true
  block_flaky_sleep_in_tests: true
  block_secrets: true
  block_local_paths: true     # 单机私有仓库可设为 false
  block_ai_trailers: true
  extra_blocked_patterns: []
  ignore_paths: []            # 可选 glob/目录前缀排除

verify:
  require_distinct_reviewer_model: true
  max_receipt_age_hours: 6
  max_niche_preconditions_without_issue: 1
```

</details>

<details>
<summary>Pre-push 钩子</summary>

运行 `no-slop-pr init --hook`，或把 [hooks/pre-push.example](hooks/pre-push.example) 复制到 `.git/hooks/pre-push`。`init` 不带 `--force` 时绝不覆盖已有文件或失效符号链接。临时推 WIP 备份分支时可设置 `NO_SLOP_PR_SKIP=1` 跳过。

</details>

<details>
<summary>GitHub Actions（PR 检查）</summary>

```yaml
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
      no-slop-pr check --profile internal-dev --base "origin/${BASE_REF}"
```

</details>

<details>
<summary>源码安装与运行测试</summary>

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

## 明确不做

- 替代你的 Coding Agent、IDE 或 Issue 跟踪系统
- 绕过人工审查自动合并 PR
- 证明测试语义等价、运行时正确性或密码学意义的模型署名

## 发现了绕过手法？

如果你的 Agent 绕过了某条检查，欢迎[提交 Issue](https://github.com/Ethan-Wang-dev/no-slop-pr/issues/new) 并附上最小复现代码片段。确认后的案例会直接收入 `eval/`，变成回归用例或公开登记的盲区。

## 路线图

`v0.2` 计划：

- 外部 Agent CLI `review` 运行器（开发中），自动调用不同模型的 CLI 并生成 `verify` 回执
- 可选开启的实时合入 PR 徽章，不在 PR 正文里加任何标记或水印
- JS/TS 别名 sleep 检测（补足当前单行 `setTimeout` 正则的局限）
- 可复用的复合 GitHub Action，一行接入 PR 工作流
- 发布 PyPI 包（直接支持 `uvx no-slop-pr` / `pipx install no-slop-pr`）

## 许可证

[MIT](LICENSE)
