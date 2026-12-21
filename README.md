# code-review

`code-review` 是一个面向内网的只读代码审查 Skill，可挂载到已有的 Multica、Codex 等编码 Agent 上。默认审查 MR diff，支持离线提交比较、条件触发红蓝对抗复核和按需 `full` 全仓审查。

## 在 Multica 中使用

通过 Multica Skills 导入包含 `SKILL.md`、`references/` 和 `scripts/` 的 ZIP，也可用 `multica skill import --file ./code-review.zip` 导入。将 Skill 挂载到已有的 Multica Agent。

[Instructions 模板](assets/agent-instructions.md)供已有 Agent 按需补充审查偏好。

- **内网 GitLab**。直接发送 MR 链接。Agent 运行环境需要访问该 GitLab 实例，并具备读取 MR 和 Git 提交的权限。
- **完全离线**。提供本地仓库路径和 base/head SHA。审查原 MR 范围时，base 使用 MR 的精确 diff 基准。
- **限定重点**：“审查这个 MR，重点看订单状态的兼容性。”
- **开启对抗复核**：“审查这个 MR，并对安全与状态机开启红蓝对抗复核。”
- **全仓审查**：“使用 full 模式审查整个仓库。”

## MR diff 工作流

需要 Git 和 Python 3.10+，脚本无第三方 Python 依赖。内网 GitLab 优先使用 MR API 中的 `diff_refs.base_sha` 和 `diff_refs.head_sha`。离线时本地仓库需包含两个提交及相关 Git 对象，直接运行以下命令。

```bash
python scripts/diff_context.py --repo "<LOCAL_REPO>" --base "<DIFF_BASE_SHA>" --head "<HEAD_SHA>" --exact-base --out .review/diff.json
```

若提供的是目标分支提交和源提交，省略 `--exact-base`，脚本会计算 merge base。`diff.json` 会同时给出 `triage` 风险分级、`review_order` 以及是否建议启用红蓝对抗复核（`adversarial_recommended`）。单文件 patch 超过 128 KiB 时可通过 `--extract-patch <path> --offset <N> --max-bytes 65536` 分片读取。

默认从随附规则、仓库规范和源码开始审查。若触发高风险或高危候选，按 [红蓝对抗复核](references/adversarial-review.md) 执行“Red 故障假设 × Blue 证据反证”，最终裁决为 `confirmed`、`dismissed` 或保留正反证据的 `uncertain`（不再直接丢弃存疑项）。生成 Markdown、SARIF 和 GitLab MR 讨论载荷均无需联网。

Agent 按 [项目规范查找方法](references/project-standards.md) 读取基准版本的规范，并追踪改动在上下游的影响。按 [候选结果格式](references/report-template.md) 记录本次 diff 的 `base`、`head` 和 `diff_id`、采用的规范和已审文件。更新提交后需要重新生成审查记录。

```bash
python scripts/verify_findings.py --repo "<LOCAL_REPO>" --input .review/candidates.json --diff-context .review/diff.json --static .review/static.json --out .review/verified.json
python scripts/render_report.py --input .review/verified.json --out .review/report.md
python scripts/render_report.py --input .review/verified.json --format sarif --out .review/report.sarif
python scripts/render_report.py --input .review/verified.json --format gitlab-comments --out .review/gitlab-comments.json
```

删除行使用旧提交的路径和行号。重命名保留两侧路径。若未改动的调用方因本次变更而回归，报告可把调用方放在首条证据，并附上导致回归的变更。校验会核对正反双方证据原文、改动位置以及变更内未处理的高危静态告警，合入建议只出现在报告里。

嵌入式 C/C++ MR 会根据变更及构建配置识别受影响的目标，按需使用 QNX、Android Native 和 T-Box 规则。报告独立记录各目标的源码审查和编译验证状态。详见 [平台识别方法](references/platform-detection.md)。

`scripts/project_context.py --diff-context .review/diff.json --compile-commands <CI_COMPILE_COMMANDS>` 从固定提交和外部编译数据库收集构建配置、关键 ABI 标志以及多跳传递头文件引用线索。`scripts/run_static.py --diff-context .review/diff.json --sarif <CI_ARTIFACT> --strip-prefix <CI_DIR>` 可导入已有静态分析结果并自动标出变更行内告警，诊断仍需通过证据校验。

## 全仓审查

```bash
python scripts/repo_map.py --repo . --out .review/repo-map.json
```

用仓库地图、依赖图与审查单元规划覆盖。可用 `--scope <path>` 限定地图范围，也可以运行 `scripts/run_static.py` 汇总本地静态分析。全仓候选使用 `"mode": "full"`，校验时省略 `--diff-context`。完整流程见 [SKILL.md](SKILL.md)。

## 测试

```bash
python -m unittest discover -s tests -v
```

## License

MIT
