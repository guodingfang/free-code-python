# Agent vs 原 AI 对比报告

生成时间：2026-11-17 14:34:33

## 总览

| 系统 | 用例 | 可用产出 | 平均耗时 | 校验错误合计 |
|---|---|---|---|---|
| agent | 10 | 6 | 42.4s | 0 |
| legacy | 10 | 8 | 35.4s | 0 |

## 逐条明细

| 用例 | 类型 | 目标 | Agent | 耗时 | 元素 | 校验 | 步骤 | 原AI | 耗时 | 元素 |
|---|---|---|---|---|---|---|---|---|---|---|
| c1 | create | 新建一个营收总览页面，包含指标卡、趋势图和明细表 | succeeded | 126.8s | 26 | True | plan_page,confirm_plan,generate_page | succeeded | 46.7s | 9 |
| c2 | create | 帮我做一个营收总览页面，能按月份筛选 | succeeded | 17.7s | 0 | None | plan_page | succeeded | 67.6s | 9 |
| c3 | create | 生成营收总览页，要有持仓电量和持仓电费 | succeeded | 71.6s | 23 | True | plan_page,confirm_plan,generate_page | succeeded | 30.0s | 6 |
| c4 | create | 营收总览开发 | succeeded | 132.6s | 16 | True | plan_page,confirm_plan,generate_page | succeeded | 41.2s | 12 |
| c5 | create | 我想看营收情况 | succeeded | 9.1s | 0 | None | list_metrics | succeeded | 29.1s | 7 |
| m1 | modify | 把页面标题改大一点 | succeeded | 23.1s | 1 | True | modify_page | succeeded | 22.4s | 1 |
| m2 | modify | 在页面里增加一个趋势图区块 | succeeded | 27.0s | 3 | True | modify_page | succeeded | 31.1s | 3 |
| m3 | modify | 把标题文字改成「营收总览」 | succeeded | 15.4s | 1 | True | modify_page | succeeded | 15.4s | 1 |
| q1 | query | 营收总览的指标口径是什么 | succeeded | 0.1s | 0 | None | list_metrics,list_metrics,list_metrics,list_metrics | ERR | 0.0s | 0 |
| q2 | query | 系统里有哪些组件 | succeeded | 0.1s | 0 | None | list_components,list_components,list_components,list_components | ERR | 0.0s | 0 |

## 失败与异常

- **q1 / legacy**：legacy assistant has no tool/query capability
- **q2 / legacy**：legacy assistant has no tool/query capability
