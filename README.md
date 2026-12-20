# code-review

`code-review` 是一个独立的只读代码审查 Skill，可挂载到已有的 Multica、Codex 等编码 Agent 上。默认以 MR/PR diff 为入口，也支持按需 `full` 全仓审查。可限定目录或指定关注点。

## 在 Multica 中使用

在 **Team → Skills → New skill** 中填入 [GitHub 仓库地址](https://github.com/SwartzMss/code-review)，或通过 `multica skill import --file ./code-review.zip` 导入包含 `SKILL.md` 的压缩包。将 Skill 挂载到一个已有的 Multica Agent，直接向该 Agent 发出审查请求即可。

[Instructions 模板](assets/agent-instructions.md)供已有 Agent 按需补充审查偏好。

- **MR 审查**：“请审查这个 MR 相对目标分支的改动，给出合入建议。”
- **限定重点**：“审查这个 MR，重点看订单状态的兼容性。”
- **全仓审查**：“使用 full 模式审查整个仓库。”

## MR diff 工作流

需要 Git 和 Python 3.10+，脚本无第三方 Python 依赖。先确保本地有 MR 的目标与源提交，再以实际目标分支和源提交替换示例中的引用。

```bash
python scripts/diff_context.py --repo . --base origin/main --head HEAD --out .review/diff.json
```

默认以目标和源提交的 merge base 为旧侧。已从平台取得准确的 diff 基准时，使用 `--base <diff-base-sha> --head <source-sha> --exact-base`。当前入口使用 Git 提交范围，适合 MR/PR 和已提交的分支比较。

Agent 读取 diff 和固定提交里的上下游代码，按 [候选结果格式](references/report-template.md) 写入 `.review/candidates.json`，并将本次 diff 的 `base`、`head` 和 `diff_id` 写入候选文件的 `diff` 对象。更新提交后需要重新生成审查记录。两种报告都包含覆盖状态和合入建议。

```bash
python scripts/verify_findings.py --repo . --input .review/candidates.json --diff-context .review/diff.json --out .review/verified.json
python scripts/render_report.py --input .review/verified.json --out .review/report.md
python scripts/render_report.py --input .review/verified.json --format sarif --out .review/report.sarif
```

删除行使用旧提交的路径和行号。重命名保留两侧路径。若未改动的调用方因本次变更而回归，报告可把调用方放在首条证据，并附上导致回归的变更。校验会核对证据原文和改动位置，归因由 Agent 判断。二进制、子模块或超过 128 KiB 的单文件 patch 会列入覆盖限制。合入建议只出现在报告里。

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
