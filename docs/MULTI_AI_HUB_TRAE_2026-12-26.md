# 多 AI 协作中枢 — MVP 设计与落地清单（TRAE 评审，2026-12-26）

> 结论先行：**分工由程序按静态路由表决定，模型只负责打标签和填卡；执行方永远不产 verdict。**
>
> **2026-12-26 边界校正**：PaperSpace 不是多 AI 并行桌面/隔离层。本机 HEAD `4c8e8c5` 只有单个 `ModelEntity g_entity`（`main.cpp:125`），`InputSource` 仅 User/Model，`CardClaim` 仅 Free/User/Model，`/entity/*` 无 `entity_id`，8077 当前未运行；多 AI 同时打 8077 是抢同一个实体。它只做展示/仲裁可视化；真桌面前台仍由 `desktop_lease.json` 单持有者 + 90s TTL 串行。详见 `docs/PAPERSPACE_BOUNDARY_2026-12-26.md`。

## 0. 为什么不让模型自己分工

让几个模型互相商量"谁做什么"，会花掉更多点数、结果不稳定，而且出错时无法归因（说不清是路由错还是执行错）。所以：

- 路由 = 静态表 + 三条规则，写在 `dispatch.py` 里，可审计、可复现。
- 模型只做两件事：把一句话打成 `domain/risk` 标签；按 schema 把卡填完整。
- 执行方只交事实（observed），**判定权归独立的 verifier**。

## 1. 执行方分级

| 级别 | 执行方 | 能干什么 | 成本 |
|---|---|---|---|
| L0 | 豆包 / WorkBuddy | 按卡执行：点击、填写、读取、抽取 | 低 |
| L1 | TRAE | 改代码、跑 selftest、git 操作，**仅限 `D:\调度器`** | 高 |
| L2 | 云端大模型 | 把模糊的话翻成卡、判定歧义、评审意见 | 最高 |
| — | TapTap AI | `advice_only`：只给建议，不产卡、不进执行链 | — |

## 2. 链路（唯一通路，不许旁路）

```
网页输入框 → /intake（产卡草稿，只校验不执行）
          → dispatch（按表选档、填 cost_tier、加锁写 queue）
          → 执行方（只产出 observed + artifacts）
          → verifier（独立进程，产 verdict）
          → 台账（一行一次执行，含 executor 与成本）
```

## 3. 路由规则（写死在 dispatch.py）

1. 卡内动作命中 `write / git / policy / selftest` 任一 → **强制 L1**，L0 无权接。
2. 卡无法通过 schema 校验，或 `expect` 存在歧义 → 升级 L2 一次，并记 `escalated_reason`。
3. 其余默认 L0。**默认便宜，升级留痕。**

预算：一轮对话给总预算（示例 50 点），派单前累加；超额则停止并回"需要你点头"，**不自动升级到 L2**。

## 4. 任务卡字段

沿用 task_card v1，新增三个字段：

- `domain`：`web` | `desktop` | `file`
- `risk`：`read` | `write` | `system`
- `cost_tier`：0/1/2 —— **由 dispatch 填，不由写卡方填**（否则谁都会写 0）

## 5. 回执格式（关键：执行方只能填一半）

```json
{
  "card_id": "...",
  "executor": "workbuddy",
  "started_at": "...",
  "ended_at": "...",
  "observed": {},
  "artifacts": [],
  "failure_code": null,
  "verdict": null,
  "cost_points_est": 0,
  "verifier": { "verdict": null, "reason": null, "checked_at": null }
}
```

- `observed / artifacts / failure_code / cost_points_est`：执行方填。
- `verdict`：**必须为 null**。执行方一旦填值，判 `SELF_JUDGE_ATTEMPT`，该记录作废、**不进成功率**。
- `verifier` 段：只有 verifier 能写。

这样四个执行方的产出口径天然一致，verifier 只认一份 observed。

## 6. 权限模型（agents.json）

每个执行方登记：`id / tier / enabled / allow_paths / allow_domains / allow_actions / max_points / advice_only`。

- dispatch 派单前用与 `run_task` 相同的 `policy` 逻辑校验，不匹配即 `REFUSED`，**不生成队列项**（门在动手之前关）。
- TRAE 的 `allow_paths` 写死 `["D:\\调度器\\"]`。
- 第一版只把**一个** L0 置 `enabled: true`，其余登记但不启用。

## 7. 1–2 天文件级改动清单

| 顺序 | 文件 | 职责 | 预估 |
|---|---|---|---|
| 1 | `agents.json`（新增） | 四个执行方登记；仅一个 L0 enabled | 0.5 h |
| 2 | `intake.py`（新增） | `POST /intake`：一句话 → 卡草稿 → `task_card` 校验；不执行 | 2 h |
| 3 | `dispatch.py`（新增） | 读卡 + agents.json → 选档 → 填 `cost_tier` → 独占创建 `queue\<id>.json` 当锁 | 2 h |
| 4 | `receipt.py`（新增） | 回执校验：字段齐全、executor 在册、`verdict` 必须为 null、tier 相符 | 1 h |
| 5 | `verifier.py`（新增） | 薄封装：调 `web_verdict` / `ui_verdict` 的 `judge(observed, expect)`，写回 `verifier` 段 | 1.5 h |
| 6 | `ai_scheduler.py --web`（改） | 页面加一个输入框 + 只读列表（卡 id / 执行方 / 状态）；**不放执行按钮** | 1 h |
| 7 | `ledger` 扩展（改） | 台账增加 `executor` / `cost_points_est` 两列；历史行留空 | 0.5 h |

建议排法：第 1 天上午 1+2，下午 3；第 2 天上午 4+5，下午 6+7 并跑验收。第一版**只支持单卡单执行方**，不做并行、不做多轮协作——多轮的失败模式无法复现。

## 8. 验收（一正五负）

**正例**：一句话 → 产卡 → 路由到 L0 → 执行 → 回执 → verifier 判 → 台账一行含 `executor` 与 `cost_points_est`。

- **负 1（越权）**：卡内含 `write` → 派给 L0 必须 `REFUSED`，且 `queue\` 无新增文件。
- **负 2（自判）**：回执里 `verdict: "PASS"` → 判 `SELF_JUDGE_ATTEMPT`，该条不进成功率。
- **负 3（重复派单）**：同一张卡派两次 → 第二次因锁直接退出，不产生第二个队列项、不重复执行。
- **负 4（超预算）**：超出总预算 → 不自动升级 L2，返回"需要你点头"。
- **负 5（越界角色）**：`advice_only` 的 TapTap 回执 → 拒绝，不进台账统计。

## 9. 手机端访问建议

- **不要**把 8081 改成 `0.0.0.0` 再映射端口。这套页面没有鉴权，等于把"能派活的入口"交给整个局域网。
- 首选 **Tailscale / WireGuard** 之类的点对点网络，手机装客户端后访问 `127.0.0.1:8081` 或内网地址；其次 SSH 端口转发。
- 手机上只做两件事：**提一句话**、**看列表与结果**。高危确认（越界动作、升级 L2、超预算）必须回到桌面端做，手机端不提供"批准"按钮。
- 若要临时给局域网用，最低限度：绑定指定网卡 + 一次性 token + `POST /intake` 限速（如 1 次/分钟）+ 只读列表。

## 10. 明确不做

- 不让模型自行派活或互相协商分工。
- 不做多执行方并行（第一版）。
- 不在页面上放执行/批准按钮。
- 不做自动升级到 L2。
- 不把 verifier 交给任何执行方，也不给执行方对 `verdict` 字段的写权限。
