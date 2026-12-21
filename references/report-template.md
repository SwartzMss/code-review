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
- `source` 可为 `agent`、`static`、`arch`、`red` 或 `adversarial`。`category` 可为 `logic`、`security`、`concurrency`、`perf`、`arch`、`spec` 或 `static`。按需填写 `rule_id`、`patch_hint` 和证据的 `symbol`。
- 第一条证据是主位置。MR 的 `side` 默认为 `new`，删除行用 `old`。路径使用对应 Git 提交中的仓库相对路径，行号从 1 开始，区间两端均包含。提交原文行（首尾空白按行规范化校验，跨多行须与区间行数一致）。
- MR 候选必须给出 `change_reason`，且证据中至少有一个依据落在增删行上。确认是重命名或文件模式改变引发的回归时，可在相应证据中填写 `"change_kind": "path"` 或 `"change_kind": "mode"`。归因默认为 `introduced`，存量问题可省略或标为 `preexisting`，待确认的候选标为 `uncertain`（校验器核对证据后将其保留在 `uncertain_findings` 中供人工确认，而非丢弃）。
- 若触发红蓝对抗复核，可填写 `disposition`（`confirmed`、`dismissed`、`uncertain`）与 `defense`（`reason` 及可被固定提交核验的 `counter_evidence` 列表）；僵持项可用 `open_question` 说明待拍板的外部前提。`dismissed` 项必须提供真实的 `counter_evidence`，否则会被校验器拦截。详见 [红蓝对抗复核](adversarial-review.md)。
- 若对被标记为 `patch_too_large` 的大文件已通过 `--extract-patch` 分片核对完成，可在顶层同时传入 `"reviewed_large_files": ["..."]` 和 `"reviewed_files"` 解除覆盖缺失限制。
- `full` 可提供 `scope` 和 `reviewed_units`，证据使用当前检出文件，省略 `side`、`attribution` 与 `change_reason`。
- `reviewed_standards` 记录实际用于审查的项目文件和约定。每个条目填仓库相对路径 `file` 和简短的 `applied`，找不到适用规范时填 `[]`。校验器检查来源存在于 diff 基准或全仓检出版本。Markdown 会列出来源及约定，SARIF 写入运行级 `properties.reviewedStandards`。

MR 的校验结果包含 `diff.coverage`，`status` 为 `complete`（完整）、`partial`（部分）、`unreviewed`（尚无文件完成审查）或 `no_changes`（无变更）。Markdown 和 SARIF 都带覆盖状态、文件计数和独立的合入建议。

每条 MR 发现的 `diff_scope` 为 `changed` 时，主证据就是变更依据，为 `related` 时，主证据位于受影响的位置。同批次按内容指纹和主证据位置去重。SARIF 中的旧侧位置使用 `%BASE%` 和对应的 `gitCommit` 属性。

涉及 C/C++、原生构建或产品配置的 MR 按实际受影响目标填写 `platform_coverage`。Markdown 显示平台明细，SARIF 写入 `properties.platformCoverage`。

```json
"platform_coverage": [
  {
    "target": "QNX ARM64",
    "source_review": "reviewed",
    "notes": "按 qnx/common.mk 核对 QNX 条件分支以及原有调用方。",
    "build": {"status": "not_verified"}
  },
  {
    "target": "Android ARM64",
    "source_review": "pending",
    "notes": "产品配置尚未确认适用的 Android.bp 分支。",
    "build": {"status": "not_verified"}
  }
]
```

- `target` 填可区分的构建目标。平台未确定时填写待确认条目，状态用 `pending`。
- `source_review` 可为 `reviewed` 或 `pending`，`notes` 说明判断依据、核对范围或缺口。
- `build.status` 可为 `not_verified`、`passed` 或 `failed`。后两者需填写与 MR head 相同的完整 `build.commit` 及 `build.evidence`（可核对的 CI 作业链接或结果出处）。项目明确要求编译验证时填写 `build.required: true`，并在项目规范记录要求。校验器检查记录结构及 SHA，实际目标和 CI 状态由审查者核对。
- C/C++、常见原生构建和 AIDL 文件变更缺少目标记录时，校验器会补待确认项。源码待确认、编译失败或缺少强制编译验证时，完整的文件覆盖也只能给出 `comment`，高严重度发现仍给出 `request_changes`。
