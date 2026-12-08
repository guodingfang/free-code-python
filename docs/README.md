# 文档索引

本目录收纳 free-code-python 的设计说明、接口契约与运维手册。根 [README.md](../README.md) 只保留
「怎么装、怎么跑」的最短路径，细节都沉到这里。

## 阅读顺序

| 文档 | 什么时候看 |
| --- | --- |
| [architecture.md](architecture.md) | 先看这个：两个服务在平台里的位置、调用链、统一响应约定、错误码、Redis 里到底存了什么 |
| [agent.md](agent.md) | 改 `free-agent`（8085）之前：路由清单、SSE 事件、run 状态机、ReAct 图每一步的判定顺序、会话与配额 |
| [ocr.md](ocr.md) | 改 `free-ocr`（8086）之前：请求/响应字段、错误码、引擎选择与预热、输出解析的已知坑 |
| [operations.md](operations.md) | 本地跑起来、跑测试、跑 lint、打镜像、用 `scripts/` 里的联调脚本、以及排障清单 |
| [lessons.md](lessons.md) | 「为什么代码长这样」：历史踩坑与设计取舍，一条一个问题一条结论，改代码前值得扫一眼 |

## 目录约定

```text
docs/
├── README.md            本索引
├── architecture.md      系统全景与跨服务契约
├── agent.md             free-agent 内部机制
├── ocr.md               free-ocr 内部机制
├── operations.md        开发 / 测试 / 部署 / 排障
├── lessons.md           设计决策与踩坑记录
└── eval/                评测产物（compare-report-2.md / .json）
```

## 维护约定

- 改接口（路径、字段、错误码、SSE 事件名）时同步改 `architecture.md`，改机制时同步改对应的服务文档。
- 「坑」写进 `lessons.md`，不要只留在提交信息里 —— 提交信息不会被下一个人读到。
- 文档里的行为描述以代码为准；发现文档与代码不一致时，先确认代码是不是有意的，再改文档。
