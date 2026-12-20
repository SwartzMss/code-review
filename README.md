# code-review

`code-review` 是一个面向内网的只读代码审查 Skill，可挂载到已有的 Multica、Codex 等编码 Agent 上。默认审查 MR diff，也支持离线提交比较和按需 `full` 全仓审查。

## 在 Multica 中使用

通过 Multica Skills 导入包含 `SKILL.md`、`references/` 和 `scripts/` 的 ZIP，也可用 `multica skill import --file ./code-review.zip` 导入。使用内网 Git 镜像时，可在支持该镜像的工作区从 URL 导入。将 Skill 挂载到已有的 Multica Agent。

[Instructions 模板](assets/agent-instructions.md)供已有 Agent 按需补充审查偏好。

- **内网 GitLab**。直接发送 MR 链接。Agent 运行环境需要访问该 GitLab 实例，并具备读取 MR 和 Git 提交的权限。
- **完全离线**。提供本地仓库路径和 base/head SHA。审查原 MR 范围时，base 使用 MR 的精确 diff 基准。
- **限定重点**：“审查这个 MR，重点看订单状态的兼容性。”
- **全仓审查**：“使用 full 模式审查整个仓库。”

## MR diff 工作流

需要 Git 和 Python 3.10+，脚本无第三方 Python 依赖。内网 GitLab 优先使用 MR API 中的 `diff_refs.base_sha` 和 `diff_refs.head_sha`。离线时本地仓库需包含两个提交及相关 Git 对象，直接运行以下命令。

```bash
python scripts/diff_context.py --repo "<LOCAL_REPO>" --base "<DIFF_BASE_SHA>" --head "<HEAD_SHA>" --exact-base --out .review/diff.json
```

若提供的是目标分支提交和源提交，省略 `--exact-base`，脚本会计算 merge base。后面的命令都使用同一个本地仓库。

默认只读随附规则、仓库规范和获准访问的内网或本地资料。QNX SDP、Android API 和 T-Box 规范可放在项目仓库、内网文档库或本地 SDK 文档目录。无法读取时在报告记录缺口。生成 Markdown 和 SARIF 无需联网，SARIF 的 schema 地址是报告格式标识。

Agent 按 [项目规范查找方法](references/project-standards.md) 读取基准版本的规范，并追踪改动在上下游的影响。按 [候选结果格式](references/report-template.md) 记录本次 diff 的 `base`、`head` 和 `diff_id`、采用的规范和已审文件。更新提交后需要重新生成审查记录。两种报告都包含实际采用的规范、覆盖状态和合入建议。

```bash
python scripts/verify_findings.py --repo "<LOCAL_REPO>" --input .review/candidates.json --diff-context .review/diff.json --out .review/verified.json
python scripts/render_report.py --input .review/verified.json --out .review/report.md
python scripts/render_report.py --input .review/verified.json --format sarif --out .review/report.sarif
```

删除行使用旧提交的路径和行号。重命名保留两侧路径。若未改动的调用方因本次变更而回归，报告可把调用方放在首条证据，并附上导致回归的变更。校验会核对证据原文和改动位置，归因由 Agent 判断。二进制、子模块或超过 128 KiB 的单文件 patch 会列入覆盖限制。合入建议只出现在报告里。

嵌入式 C/C++ MR 会根据变更及构建配置识别受影响的目标，按需使用 QNX、Android Native 和 T-Box 规则。报告独立记录各目标的源码审查和编译验证状态。详见 [平台识别方法](references/platform-detection.md)。

`scripts/project_context.py --diff-context .review/diff.json` 从固定提交收集构建配置和头文件引用线索。`scripts/run_static.py --sarif <CI_ARTIFACT>` 可导入已有静态分析结果，诊断仍需通过证据校验。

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
