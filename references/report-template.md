# 候选结果与报告

候选 JSON 包含 `findings` 数组，允许为空。MR 审查填写 `"mode": "diff"` 与实际审查过的 `reviewed_files`。重命名填写新路径，删除填写旧路径。将 `diff` 中的三个占位值替换为本次 `.review/diff.json` 中对应字段的完整原值。缺少绑定或任何字段不匹配时，校验会报错。

```json
{
  "mode": "diff",
  "diff": {
    "base": "<diff.json 的 base>",
    "head": "<diff.json 的 head>",
    "diff_id": "<diff.json 的 diff_id>"
  },
  "reviewed_files": ["src/totals.py"],
  "reviewed_standards": [
    {
      "file": "AGENTS.md",
      "applied": "公开接口新增参数需保持既有调用兼容性。"
    }
  ],
  "summary": "核对了合计函数以及调用方",
  "findings": [
    {
      "source": "agent",
      "category": "logic",
      "severity": "high",
      "confidence": 0.95,
      "title": "现有调用方缺少新的必填参数",
      "description": "total 新增了必填参数，但结算页面仍只传一个参数。",
      "trigger_path": "结算页面调用 total 时触发 TypeError。",
      "change_reason": "旧签名接受一个参数，新签名要求传入 discount。",
      "attribution": "introduced",
      "evidence": [
        {
          "file": "src/checkout.py",
          "side": "new",
          "start_line": 14,
          "end_line": 14,
          "snippet": "    amount = total(items)"
        },
        {
          "file": "src/totals.py",
          "side": "new",
          "start_line": 3,
          "end_line": 3,
          "snippet": "def total(items, discount):"
        }
      ],
      "suggestion": "更新所有调用方，或给 discount 提供兼容的默认值。"
    }
  ]
}
```

- `title`、`description`、`trigger_path`、`suggestion` 为必填。置信度范围为 0 到 1，默认阈值为 0.6。严重度为 `critical`、`high`、`medium` 或 `low`。
- `source` 可为 `agent`、`static` 或 `arch`。`category` 可为 `logic`、`security`、`concurrency`、`perf`、`arch`、`spec` 或 `static`。按需填写 `rule_id`、`patch_hint` 和证据的 `symbol`。
- 第一条证据是主位置。MR 的 `side` 默认为 `new`，删除行用 `old`。路径使用对应 Git 提交中的仓库相对路径，行号从 1 开始，区间两端均包含。提交完整原文行并保留缩进。
- MR 候选必须给出 `change_reason`，且证据中至少有一个依据落在增删行上。确认是重命名或文件模式改变引发的回归时，可在相应证据中填写 `"change_kind": "path"` 或 `"change_kind": "mode"`。归因默认为 `introduced`，存量问题可省略或标为 `preexisting`，待确认的候选标为 `uncertain`。
- `full` 可提供 `scope` 和 `reviewed_units`，证据使用当前检出文件，省略 `side`、`attribution` 与 `change_reason`。
- `reviewed_standards` 记录实际用于审查的项目文件和约定。每个条目填仓库相对路径 `file` 和简短的 `applied`，找不到适用规范时填 `[]`。校验器检查来源存在于 diff 基准或全仓检出版本。Markdown 会列出来源及约定，SARIF 写入运行级 `properties.reviewedStandards`。

MR 的校验结果包含 `diff.coverage`，`status` 为 `complete`（完整）、`partial`（部分）、`unreviewed`（尚无文件完成审查）或 `no_changes`（无变更）。Markdown 和 SARIF 都带覆盖状态、文件计数和独立的合入建议。

每条 MR 发现的 `diff_scope` 为 `changed` 时，主证据就是变更依据，为 `related` 时，主证据位于受影响的位置。同批次按内容指纹和主证据位置去重。SARIF 中的旧侧位置使用 `%BASE%` 和对应的 `gitCommit` 属性。
