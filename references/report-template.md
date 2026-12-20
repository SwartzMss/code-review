# 候选结果与报告

候选 JSON 包含 `findings` 数组，允许为空。MR 审查填写 `"mode": "diff"` 与实际审查过的 `reviewed_files`。重命名填写新路径，删除填写旧路径。

```json
{
  "mode": "diff",
  "reviewed_files": ["src/totals.py"],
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

MR 的校验结果带有 base/head、覆盖统计、合入建议，以及每条发现的 `diff_scope`。值为 `changed` 时主证据就是变更依据，为 `related` 时主证据位于受影响的位置。SARIF 中的旧侧位置使用 `%BASE%` 和对应的 `gitCommit` 属性。
