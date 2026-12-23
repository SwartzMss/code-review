# code-review

> **⚠️ 本仓库已废弃并归档（Deprecated & Archived）**
>
> `code-review` 已以纯 TypeScript 完整合并至统一工程工具 **[SwartzMss/engineer-cli](https://github.com/SwartzMss/engineer-cli)**，不再在本仓库继续维护（零 Python 依赖，支持 npm 自更新、使用统计与内置 Skill 管理）。
>
> 请迁移至新版：
>
> ```bash
> npm install -g @swartzmss/engineer-cli
> engineer-cli --yes skills install code-review
> engineer-cli --json review prepare --repo "<LOCAL_REPO>" --base "<DIFF_BASE_SHA>" --head "<HEAD_SHA>" --exact-base --out-dir .review
> engineer-cli --json review finalize --repo "<LOCAL_REPO>" --dir .review
> ```

`code-review` 是一个面向内网的只读代码审查 Skill，可挂载到已有的 Multica、Codex 等编码 Agent 上。默认审查 MR diff，支持离线提交比较、条件触发红蓝对抗复核和按需 `full` 全仓审查。

## 在 Multica 中使用

通过 Multica Skills 导入包含 `SKILL.md`、`references/` 和 `scripts/` 的 ZIP，也可用 `multica skill import --file ./code-review.zip` 导入。将 Skill 挂载到已有的 Multica Agent。

[Instructions 模板](assets/agent-instructions.md)供已有 Agent 按需补充审查偏好。

- **内网 GitLab**。直接发送 MR 链接。Agent 运行环境需要访问该 GitLab 实例，并具备读取 MR 和 Git 提交的权限。
- **完全离线**。提供本地仓库路径和 base/head SHA。审查原 MR 范围时，base 使用 MR 的精确 diff 基准。
- **限定重点**：“审查这个 MR，重点看订单状态的兼容性。”
- **开启对抗复核**：“审查这个 MR，并对安全与状态机开启红蓝对抗复核。”
- **全仓审查**：“使用 full 模式审查整个仓库。”

## MR diff 工作流（2 步统一入口）

需要 Git 和 Python 3.10+，脚本无第三方 Python 依赖。核心共享常量、Git 只读 I/O、证据校验、覆盖裁决与静态解析均收拢在 `scripts/review_core/` 内部包中，通过 `scripts/review_cli.py` 提供两步式统一编排（全部底层单脚本依然可独立运行）。

### 1. 准备上下文包（`prepare`）

```bash
python scripts/review_cli.py prepare --repo "<LOCAL_REPO>" --base "<DIFF_BASE_SHA>" --head "<HEAD_SHA>" --exact-base --out-dir .review
```

若提供的是目标分支提交和源提交，省略 `--exact-base`，脚本会计算 merge base。可按需附带 `--sarif "<CI_ARTIFACT>"`（配 `--strip-prefix`）和 `--compile-commands "<CI_COMPILE_COMMANDS>"`。

单条命令自动产出：
- `.review/review-brief.md`：包含 `triage` 风险分级、`review_order`、是否建议红蓝对抗（`adversarial_recommended`）、自动发现的 `base` 规范清单及原生/静态摘要。
- `.review/diff.json`、`.review/project-context.json`（原生代码/构建变更时自动生成）、`.review/static.json`（传入 `--sarif` 或 `--run-static` 时生成）。
- `.review/candidates.template.json`：已绑定 `base`、`head`、`diff_id` 与待审文件清单的模板。

### 2. 审查、按需对抗并校验出报告（`finalize`）

Agent 按 [项目规范查找方法](references/project-standards.md) 和 [候选结果格式](references/report-template.md) 审查并产出 `.review/candidates.json`；高风险 MR 按 [红蓝对抗复核](references/adversarial-review.md) 执行“Red 故障假设 × Blue 证据反证”，裁决为 `confirmed`、`dismissed` 或保留正反证据的 `uncertain`。完成后运行：

```bash
python scripts/review_cli.py finalize --repo "<LOCAL_REPO>" --dir .review
```

单条命令自动完成固定提交证据核验、Blue 反证核验、变更内高危静态告警交叉检查，并一次性生成：
- `.review/verified.json`
- `.review/report.md`
- `.review/report.sarif`
- `.review/gitlab-comments.json`

单文件 patch 超过 128 KiB 时可通过 `scripts/diff_context.py --extract-patch <path> --offset <N> --max-bytes 65536` 分片读取。嵌入式 C/C++ MR 会自动识别受影响目标，详见 [平台识别方法](references/platform-detection.md)。

## 全仓审查

```bash
python scripts/review_cli.py prepare --repo . --mode full --out-dir .review
```

可用 `--scope <path>` 限定地图范围，完成后运行 `python scripts/review_cli.py finalize --repo . --dir .review` 校验并渲染报告。完整流程见 [SKILL.md](SKILL.md)。

## 测试

```bash
python -m unittest discover -s tests -v
```

## License

MIT
