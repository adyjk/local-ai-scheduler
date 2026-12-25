# 项目自动进度（机器生成）

> 本文件由 `progress_sync.py` 自动生成，只陈述可复核的机器事实，不替代 `README.md` 的人工结论。
> 请勿手工编辑；同一组输入连续生成字节一致；不包含机器名、用户名或绝对路径。
> `chore(progress):` 自动进度提交不计入代码 HEAD、最近提交和领先/落后，避免自激循环。

## 1. 代码状态

- 分支：`main`
- 代码 HEAD（排除自动进度提交）：`fd9da26518a2` feat(probes): split failure codes, add evidence/contract guards and prune UIA candidates
- origin/main 最新非进度提交：`fd9da26518a2`
- 代码提交领先/落后：ahead 0 / behind 0
- 未提交改动（不含 PROGRESS.md）：10 个
  - ` M README.md`
  - ` M agent/cdp_agent.py`
  - ` M docs/PROBES_2026-12-25.md`
  - ` M probe_runner.py`
  - ` M task_card.py`
  - ` M web_verdict.py`
  - `?? action_contract.py`
  - `?? contract_parity_test.py`
  - `?? ui_adapter.py`
  - `?? ui_verdict.py`
- 待推送的非进度提交：0 个

## 2. 最近提交

- `fd9da26` feat(probes): split failure codes, add evidence/contract guards and prune UIA candidates
- `909f20f` docs: remove stale MCP auth and selftest count statements
- `8e03349` feat(security): add MCP bearer auth and three-layer local model probes
- `dc1ecc9` fix(progress): treat write-equal-to-HEAD as no-op instead of commit failure
- `99993dd` fix(progress): exclude progress commits from snapshot to prevent self-trigger loop

## 3. 自检（selftest_last_run.txt）

- 汇总：15 条判据，15 PASS，0 FAIL（exit 推断：0）；文件时间：2026-12-25 20:45:43

## 4. 基线（baseline.py --json，口径排除 selftest）

- 样本 15；成功率 66.67%；处理成功率 90.91%；假绿率 0.0%
- verdict 分布：PASS=10，FAIL=1，REFUSED=3，UNVERIFIABLE=1

## 5. 最近真实运行（metrics.jsonl，排除 selftest）

- 2026-12-25 22:33:05 `probe-web-neg-19` probe_web_abstain → PASS (6280.0ms)
- 2026-12-25 22:33:30 `web-act-bing-no-pager` web_act → FAIL/VERIFY_FAIL (25184.9ms)
- 2026-12-25 22:33:30 `probe-web-neg-20` probe_web_abstain → PASS (25370.0ms)

## 6. Runner 汇总（runner_last_run.log）

- 汇总：15 条判据，15 PASS，0 FAIL；文件时间：2026-12-25 22:09:26

## 7. Watcher 状态

- watch.pid=24744，alive=True，inbox 待处理=0 个
- 最近事件：`selftest_223417.json` exit=0

