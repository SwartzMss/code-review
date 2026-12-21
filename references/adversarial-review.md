# 条件触发的红蓝对抗复核（Adversarial Review）

用于在不显著增加小 MR 成本的前提下，针对高风险改动与高危候选降低**深层漏报**和**逻辑误报**。严格保持只读与防御性评估边界：只给出最小抽象触发路径和前置条件缺口，不构造或输出可武器化的 exploit payload。

## 何时触发

1. **自动建议触发**：`diff_context.py` 输出的 `triage.adversarial_recommended` 为 `true`（命中安全边界、并发/IPC、公共头文件或构建配置变更、T-Box 上下电/状态机、或跨多文件较大变更）。
2. **高危候选触发**：初筛产出 `critical`、`high` 或归因存疑的候选时，对这些候选单独执行 Blue 反证复核（成本只随候选数量增长）。
3. **显式指定**：请求方要求执行红蓝对抗、深度安全或可靠性对抗审查。

低风险小改动（仅文案、单测或局部无风险信号变更）跳过对抗流程，直接走单轮审查与 `verify_findings.py`。

## 角色分工与证据约束

- **Red（故障与攻击面假设）**：在触发范围内主动寻找常被常规通读忽略的缺陷，重点核查：
  1. **非对称路径**：改了 `create` 未改 `update`、改了正常释放未改异常/超时/断电回滚、改了单一平台宏分支未同步其他目标。
  2. **调用链契约破坏**：结合 `project_context.py` 或全局引用追踪未改动调用方的参数、返回值、异常或锁前提。
  3. **边界突破**：不可信输入校验绕过、状态机非法重入、并发竞态与消息重复投递。
- **Blue（证据反证 / Skeptic）**：目标**不是帮着改代码**，而是尽力用固定提交中的源码**证伪 Red 候选**：
  1. 上游入口、中间件、类型守卫或状态机前置状态是否已阻断该路径。
  2. 资源是否已由 RAII、父对象生命周期或调用方接管释放。
  3. 受影响的宏分支、构建变体或工具链选项是否使两条代码路径不会同时生效。
  4. 问题是否在 `base` 提交已存在且未被本次改动放大（`preexisting`）。
- **双向脚本校验**：Red 的 `evidence` 与 Blue 的 `counter_evidence` 都必须经 `verify_findings.py` 核对原文和行号；Blue 无法提供真实反证代码的驳回会被记入 `rejected`（`rejected_dismissals_count`），防止幻觉压制真实缺陷。

## 三态裁决与候选结构

| 裁决 (`disposition`) | 判定条件 | 处理方式 |
| :--- | :--- | :--- |
| `confirmed` | Blue 未能证伪（或确认前置防线缺失） | 进入正式 `findings`，参与 `request_changes` / `comment` 判定 |
| `dismissed` | Blue 给出可验证的 `defense.reason` 与 `counter_evidence` 证伪 | 不进入正式问题和阻断判定，留痕在报告折叠区块 `dismissed` |
| `uncertain` | Red 本地证据成立，但依赖 diff 外未明调用方约束或外部构建条件导致僵持 | 标为 `uncertain` 并保留正反双方证据进入 `uncertain_findings`，不丢弃也不误报高危，至少给出 `comment` 提示人工确认 |

```json
{
  "source": "red",
  "category": "security",
  "severity": "high",
  "confidence": 0.85,
  "disposition": "dismissed",
  "title": "批量删除接口疑似缺少租户过滤",
  "description": "delete_batch 直接按传入 ID 删除记录。",
  "trigger_path": "已登录用户传入其他租户的 order_id。",
  "change_reason": "新增的 delete_batch 查询未使用 tenant_id。",
  "evidence": [
    {
      "file": "src/orders.py",
      "side": "new",
      "start_line": 42,
      "end_line": 44,
      "snippet": "def delete_batch(db, ids):\n    return db.delete_by_ids(ids)"
    }
  ],
  "defense": {
    "basis": "guarded_upstream",
    "reason": "路由入口已通过 verify_order_ownership 校验全部 ID 归属当前租户。",
    "counter_evidence": [
      {
        "file": "src/routes.py",
        "side": "new",
        "start_line": 18,
        "end_line": 20,
        "snippet": "verify_order_ownership(current_user.tenant_id, payload.ids)"
      }
    ]
  },
  "suggestion": "建议在仓储层也保留防御性 tenant_id 条件，但当前调用链已有前置校验。"
}
```
