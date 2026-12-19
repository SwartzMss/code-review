# 报告模板与 Finding JSON Schema

## 1. `.review/candidates.json` 输入格式（供 `verify_findings.py` 校验）

可以是顶层对象（推荐）或直接数组：

```json
{
  "repo": ".",
  "mode": "full",
  "scope": ["."],
  "summary": "简明总结本次审查范围、高风险模块与核心发现（2-4 句）。",
  "reviewed_units": [
    {
      "id": "unit-1",
      "name": "src/auth",
      "files": ["src/auth/service.py", "src/auth/middleware.py"],
      "module_summary": "负责 JWT 解析与权限校验；发现管理路由未挂租户校验。"
    }
  ],
  "findings": [
    {
      "source": "agent",
      "category": "security",
      "severity": "high",
      "confidence": 0.9,
      "rule_id": "SEC-AUTH-01",
      "title": "订单删除接口缺少租户归属校验（IDOR）",
      "description": "delete_order 仅校验用户已登录，未将 current_user.tenant_id 作为查询/删除条件。",
      "trigger_path": "任一租户的普通登录用户调用 DELETE /orders/{other_tenant_order_id} 即可删除他方订单。",
      "evidence": [
        {
          "file": "src/orders/api.py",
          "start_line": 42,
          "end_line": 46,
          "symbol": "delete_order",
          "snippet": "order = db.get(Order, order_id)\ndb.delete(order)"
        }
      ],
      "suggestion": "查询与删除条件必须同时限定 order_id 和 current_user.tenant_id，不存在或越权时返回 404/403。",
      "patch_hint": "order = db.query(Order).filter_by(id=order_id, tenant_id=user.tenant_id).first()"
    }
  ]
}
```

### 字段约束
- `source`：`agent` | `static` | `arch`（默认 `agent`）
- `category`：`logic` | `security` | `concurrency` | `perf` | `arch` | `spec` | `static`
- `severity`：`critical` | `high` | `medium` | `low`
- `confidence`：`0.0` ~ `1.0`（低于 `--min-confidence` 默认 `0.6` 会被过滤）
- `title`、`description`、`trigger_path`、`suggestion`：必填且非空
- `evidence`：至少 1 条；每条必须包含真实存在的相对路径 `file`、`start_line`、`end_line` 和原文子串 `snippet`（允许忽略首尾空白与换行缩进差异，但文本必须真实存在于对应行范围内）

---

## 2. Markdown 报告 / Multica Issue 评论格式

由 `scripts/render_report.py --format markdown` 自动生成，结构如下：

1. **概览**：模式、范围、已校验发现数（按 `critical`/`high`/`medium`/`low` 统计）、拦截/过滤数、前置静态检查状态。
2. **摘要**：本次审查的核心判断与跨模块风险。
3. **问题清单**（按 `severity` + `confidence` 排序）：
   - 标题 + 严重级别 + 类别 + 置信度 + `rule_id` + 短指纹（便于 Baseline 追踪）
   - 根因说明
   - 触发路径（`trigger_path`）
   - 证据链（支持跨文件多个 `file:start_line-end_line` + 原文代码片段）
   - 修复建议与可选 `patch_hint`
4. **已审查单元 / 覆盖范围**（如果有）
5. **已拦截或跳过项**（幻觉/低置信度/基线已知项的数量，保证透明可审计）
