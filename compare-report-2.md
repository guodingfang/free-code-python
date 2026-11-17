# Agent vs 原 AI 对比报告

生成时间：2026-11-17 17:02:28

## 总览

| 系统 | 用例 | 可用产出 | 平均耗时 | 校验错误合计 |
|---|---|---|---|---|
| agent | 10 | 8 | 143.9s | 0 |
| legacy | 10 | 8 | 50.5s | 0 |

## 逐条明细

| 用例 | 类型 | 目标 | Agent | 耗时 | 元素 | 校验 | 步骤 | 原AI | 耗时 | 元素 |
|---|---|---|---|---|---|---|---|---|---|---|
| c1 | create | 新建一个营收总览页面，包含指标卡、趋势图和明细表 | succeeded | 206.2s | 18 | True | plan_page,confirm_plan,generate_page | succeeded | 54.9s | 10 |
| c2 | create | 帮我做一个营收总览页面，能按月份筛选 | succeeded | 261.6s | 21 | True | search_knowledge,plan_page,confirm_plan,generate_page | succeeded | 74.3s | 7 |
| c3 | create | 生成营收总览页，要有持仓电量和持仓电费 | succeeded | 205.1s | 16 | True | list_metrics,plan_page,confirm_plan,generate_page | succeeded | 39.2s | 6 |
| c4 | create | 营收总览开发 | succeeded | 227.3s | 18 | True | search_knowledge,plan_page,confirm_plan,generate_page | succeeded | 75.5s | 16 |
| c5 | create | 我想看营收情况 | succeeded | 257.3s | 35 | True | search_knowledge,plan_page,confirm_plan,generate_page | succeeded | 52.3s | 3 |
| m1 | modify | 把页面标题改大一点 | succeeded | 89.1s | 1 | True | get_page,modify_page | succeeded | 34.8s | 1 |
| m2 | modify | 在页面里增加一个趋势图区块 | succeeded | 99.6s | 3 | True | get_page,list_components,search_knowledge,modify_page | succeeded | 48.6s | 3 |
| m3 | modify | 把标题文字改成「营收总览」 | succeeded | 56.8s | 1 | True | get_page,modify_page | succeeded | 24.3s | 1 |
| q1 | query | 营收总览的指标口径是什么 | succeeded | 22.5s | 0 | None | search_knowledge | ERR | 0.0s | 0 |
| q2 | query | 系统里有哪些组件 | succeeded | 13.7s | 0 | None | list_components | ERR | 0.0s | 0 |

## 失败与异常

- **c1 / agent**：ok
- **c2 / agent**：ok
- **c3 / agent**：ok
- **c4 / agent**：ok
- **c5 / agent**：ok
- **m1 / agent**：ok
- **m2 / agent**：ok
- **m3 / agent**：ok
- **q1 / agent**：ok
- **q1 / legacy**：legacy assistant has no tool/query capability
- **q2 / agent**：ok
- **q2 / legacy**：legacy assistant has no tool/query capability
