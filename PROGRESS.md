# 项目自动进度（机器生成）

> 本文件由 `progress_sync.py` 自动生成，只陈述可复核的机器事实，不替代 `README.md` 的人工结论。
> 请勿手工编辑；同一组输入连续生成字节一致；不包含机器名、用户名或绝对路径。
> `chore(progress):` 自动进度提交不计入代码 HEAD、最近提交和领先/落后，避免自激循环。

## 1. 代码状态

- 分支：`main`
- 代码 HEAD（排除自动进度提交）：`8e03349e16ae` feat(security): add MCP bearer auth and three-layer local model probes
- origin/main 最新非进度提交：`dc1ecc9b47af`
- 代码提交领先/落后：ahead 2 / behind 0
- 未提交改动（不含 PROGRESS.md）：0 个
- 待推送的非进度提交：1 个
  - `8e03349` feat(security): add MCP bearer auth and three-layer local model probes

## 2. 最近提交

- `8e03349` feat(security): add MCP bearer auth and three-layer local model probes
- `dc1ecc9` fix(progress): treat write-equal-to-HEAD as no-op instead of commit failure
- `99993dd` fix(progress): exclude progress commits from snapshot to prevent self-trigger loop
- `847ce05` feat(progress): add auto progress snapshot sync with guarded commit/push
- `37673f3` fix(p0-1c): structured refusal evidence, slot invariants and non-empty wait

## 3. 自检（selftest_last_run.txt）

- 汇总：15 条判据，15 PASS，0 FAIL（exit 推断：0）；文件时间：2026-12-25 20:45:43

## 4. 基线（baseline.py --json，口径排除 selftest）

- 样本 15；成功率 66.67%；处理成功率 90.91%；假绿率 0.0%
- verdict 分布：PASS=10，FAIL=1，REFUSED=3，UNVERIFIABLE=1

## 5. 最近真实运行（metrics.jsonl，排除 selftest）

- 2026-12-25 21:31:27 `probe-web-neg-19` probe_web_abstain → PASS (5930.0ms)
- 2026-12-25 21:31:53 `web-act-bing-no-pager` web_act → FAIL/VERIFY_FAIL (26461.0ms)
- 2026-12-25 21:31:53 `probe-web-neg-20` probe_web_abstain → PASS (26680.0ms)

## 6. Runner 汇总（runner_last_run.log）

- 汇总：15 条判据，15 PASS，0 FAIL；文件时间：2026-12-25 20:49:29

## 7. Watcher 状态

- watch.pid=24744，alive=True，inbox 待处理=0 个
- 最近事件：`selftest_213418.json` exit=0

