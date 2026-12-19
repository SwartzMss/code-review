# code-review

面向 **Multica** 及所有支持 `SKILL.md` 规范的本地编码 Agent（Claude Code、Codex、Cursor Agent、Antigravity 等）的**只读、证据校验、低噪音**代码审查 Skill。

不只审 `git diff` —— 原生支持 **全仓体检（`full`）**、**模块深审（`scope`）**、**专项审计（`audit`）** 和 **增量变更（`diff`）**，并附带 **4 个零第三方依赖（Python 3.10+ 标准库）的确定性辅助脚本**，负责仓库地图与依赖图、前置静态检查聚合、证据防幻觉校验、稳定指纹 Baseline 去重，以及 Markdown / SARIF 2.1.0 报告渲染。

---

## 目录结构

```text
code-review/
├── SKILL.md                       # Skill 入口：铁律、4 种模式、7 步审查与校验流程
├── assets/
│   └── agent-instructions.md      # 可直接复制到 Multica Reviewer Agent 的 Instructions 模板
├── references/                    # 按需加载的规则库与模板（渐进式披露，省上下文）
│   ├── rules-logic.md             # 正确性、边界、错误处理、状态机、资源泄漏
│   ├── rules-security.md          # 认证/越权、注入、路径穿越、SSRF、密钥、Prompt Injection
│   ├── rules-concurrency.md       # TOCTOU、锁、async/协程、事务边界、幂等
│   ├── rules-architecture.md      # 循环依赖、分层穿透、跨模块一致性、契约漂移
│   ├── rules-performance.md       # N+1、无界内存、阻塞 I/O、缓存一致性
│   └── report-template.md         # Finding JSON Schema 与报告格式
├── scripts/                       # 纯 Python 标准库确定性工具
│   ├── repo_map.py                # 仓库地图、依赖图、循环依赖、热点与 ReviewUnit 切片
│   ├── run_static.py              # 自动探测并只读运行本地静态工具，统一 JSON 输出
│   ├── verify_findings.py         # 证据校验（路径/行号/snippet）、去重、稳定指纹 Baseline
│   └── render_report.py           # 渲染 Markdown（Issue 评论）或 SARIF 2.1.0（VS Code）
└── tests/
    └── test_scripts.py            # unittest 测试套件
```

---

## 在 Multica 中集成

### 1. 导入 Skill
任选一种方式导入到你的 Multica workspace（**Team → Skills → New skill**）：

- **从 GitHub URL 导入**：直接填入 `https://github.com/SwartzMss/code-review`
- **从本地压缩包导入**：将本目录打包为 `code-review.zip`（确保压缩包内根层或单层目录含 `SKILL.md`），然后运行：
  ```bash
  multica skill import --file ./code-review.zip
  ```

### 2. 创建 `Code Reviewer` Agent
1. 在 Multica 创建一个新 Agent，绑定你本地已安装的 Runtime（如 Claude Code / Codex / Cursor Agent）。
2. 将 [assets/agent-instructions.md](assets/agent-instructions.md) 中的模板粘贴到 **System Instructions**。
3. 挂载刚刚导入的 `code-review` Skill。

### 3. 日常使用方式（派 Issue 或配 Autopilot）
- **全仓体检**：`请使用 code-review skill 对当前仓库执行 full 模式全仓审查，并保存基线到 .review/baseline.json`
- **模块深审**：`请对 src/auth 执行 scope 模式深度审查，关注鉴权与越权`
- **专项审计**：`请执行 audit 模式安全与并发专项审计`
- **增量审查**：`请对当前分支相对 main 的改动执行 diff 模式审查`
- **定期巡检（Autopilot）**：配合 `--baseline .review/baseline.json --only-new`，每次只汇报新增问题并追踪已修复条目。

---

## 独立运行辅助脚本

所有脚本仅依赖 Python 3.10+ 标准库，无需 `pip install`：

```bash
# 1. 生成仓库地图、依赖环、热点与 ReviewUnit 切片
python scripts/repo_map.py --repo /path/to/repo --format markdown
python scripts/repo_map.py --repo /path/to/repo --out .review/repo-map.json

# 2. 自动探测并只读运行已安装的静态检查工具（默认仅本地离线规则）
python scripts/run_static.py --repo /path/to/repo --out .review/static.json

# 3. 核验候选 findings（拦截幻觉行号、越界路径、假 snippet）、去重并对比 Baseline
python scripts/verify_findings.py \
  --repo /path/to/repo \
  --input .review/candidates.json \
  --static .review/static.json \
  --baseline .review/baseline.json \
  --only-new \
  --out .review/verified.json

# 4. 渲染报告
python scripts/render_report.py --input .review/verified.json --format markdown --out .review/report.md
python scripts/render_report.py --input .review/verified.json --format sarif --out .review/report.sarif
```

---

## 安全设计

- **默认只读**：`SKILL.md` 与 `agent-instructions.md` 均约束审查过程不修改业务代码。
- **防 Prompt Injection**：显式把代码、注释、README 与 Issue 文本当作不可信输入。
- **路径与命令保护**：
  - `run_static.py` 不使用 `shell=True`，仅执行白名单只读检查工具；`semgrep` 默认只在存在本地配置时运行（需远程规则时显式传 `--semgrep-config`）。
  - `verify_findings.py` 对所有证据路径做 `resolve()` + `is_relative_to(repo)` 校验，拦截 `../` 和符号链接越界，并校验代码片段在声称行号范围内真实存在。

---

## 运行测试

```bash
python -m unittest discover -s tests -v
```

## License

MIT
