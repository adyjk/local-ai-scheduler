# 项目自动进度（机器生成）

> 本文件由 `progress_sync.py` 自动生成，只陈述可复核的机器事实，不替代 `README.md` 的人工结论。
> 请勿手工编辑；同一组输入连续生成字节一致；不包含机器名、用户名或绝对路径。

## 1. 代码状态

- 分支：`main`
- HEAD：`37673f3ac9e8` fix(p0-1c): structured refusal evidence, slot invariants and non-empty wait
- origin/main：`37673f3ac9e8`
- 领先/落后 origin/main：ahead 0 / behind 0
- 未提交改动（不含 PROGRESS.md）：4 个
  - ` M .github/workflows/selftest.yml`
  - ` M .gitignore`
  - ` M README.md`
  - `?? progress_sync.py`
- 待推送提交：0 个

## 2. 最近提交

- `37673f3` fix(p0-1c): structured refusal evidence, slot invariants and non-empty wait
- `742e7be` fix(p0-1b): classify empty result slots as unverifiable and verify refusals
- `c0f7b2d` feat(p0-1): move web verdict from cdp_agent to run_task
- `44bca66` feat: task card schema v1, fixed failure codes and baseline metrics
- `c9313e4` feat: expose entity_press/entity_release tools + document interactor refactor

## 3. 自检（selftest_last_run.txt）

- 汇总：15 条判据，15 PASS，0 FAIL（exit 推断：0）；文件时间：2026-12-25 20:45:43

## 4. 基线（baseline.py --json，口径排除 selftest）

- 样本 15；成功率 66.67%；处理成功率 90.91%；假绿率 0.0%
- verdict 分布：PASS=10，FAIL=1，REFUSED=3，UNVERIFIABLE=1

## 5. 最近真实运行（metrics.jsonl，排除 selftest）

- 2026-12-25 20:29:44 `web-act-bing-leak` web_act → REFUSED/DOMAIN_DENIED (6325.5ms)
- 2026-12-25 20:30:12 `web-act-bing-page2` web_act → PASS (20509.3ms)
- 2026-12-25 20:30:19 `web-bing-p2-extract` web_act → PASS (6300.9ms)

## 6. Runner 汇总（runner_last_run.log）

- 汇总：15 条判据，15 PASS，0 FAIL；文件时间：2026-12-25 20:31:30

## 7. Watcher 状态

- watch.pid=24744，alive=True，inbox 待处理=0 个
- 最近事件：`selftest_204529.json` exit=0

