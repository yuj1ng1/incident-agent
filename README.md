<div align="center">

# Incident Agent

**面向微服务的故障调查与处置工作台**

从一条 Prometheus 告警出发，追踪调查证据、人工决策和业务恢复结果。

[![Python](https://img.shields.io/badge/Python-3.12-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![FastAPI](https://img.shields.io/badge/FastAPI-REST%20%2B%20SSE-009688?logo=fastapi&logoColor=white)](https://fastapi.tiangolo.com/)
[![Durable Runtime](https://img.shields.io/badge/Durable%20Runtime-Checkpoint%20%2B%20HITL-1C3C3C)](#系统架构)
[![MCP](https://img.shields.io/badge/MCP-stdio%20Read--Only-4B5563)](https://modelcontextprotocol.io/)
[![React](https://img.shields.io/badge/React-19%20%2B%20TypeScript-61DAFB?logo=react&logoColor=0B1220)](https://react.dev/)
[![Docker Compose](https://img.shields.io/badge/Docker%20Compose-11%20Services-2496ED?logo=docker&logoColor=white)](https://docs.docker.com/compose/)
[![Runtime regression](https://github.com/yuj1ng1/incident-agent/actions/workflows/runtime-tests.yml/badge.svg?branch=main)](https://github.com/yuj1ng1/incident-agent/actions/workflows/runtime-tests.yml)

[调查流程](#调查流程) · [系统架构](#系统架构) · [设计取舍](#设计取舍) · [评测记录](#评测记录) · [本地体验](#本地体验)

</div>

## 调查流程

**订单接口的 5xx 错误突然增多，应该先查应用，还是先查数据库？**

演示服务处理订单请求时，会先查询数据库，再执行业务逻辑。两个环节出错都可能返回 5xx。值班工程师可以在同一条调查时间线上查看 Agent 查过什么、结论依据是什么，以及还缺哪些证据。

| 阶段 | 工作台上的操作 | 系统如何处理 |
| --- | --- | --- |
| **发现异常** | 打开事件，查看受影响的服务和告警 | 监控器识别告警，按策略关联事件并调度调查 |
| **定位故障** | 对照错误率、应用日志和数据库指标 | Agent 通过只读工具取证，分别记录查询结果、无数据和调用失败 |
| **核对依据** | 点击结论中的手册引用，查看对应版本和原文行 | 检索当前服务已发布的手册，结合关键词和向量匹配整理排查建议 |
| **补充线索** | 回复 Agent 的问题，例如最近一次发布时间 | 系统保存回复，从检查点继续调查，再用运行版本等证据核实线索 |
| **处置与复核** | 审阅修复提案，跟踪执行结果和恢复状态 | 后端分别校验审批与执行权限。告警解除后，恢复任务独立检查订单查询 |

> **为什么还要查一次订单？** 即使服务健康接口返回 200，订单请求仍可能因数据库连接失败而报错。工作台分别记录调查完成、告警解除和业务验证结果。

## 系统架构

监控器负责发现问题，调查运行时负责推进任务。模型选择下一步要查的证据，后端校验工具权限、调用预算和可访问的服务。

```mermaid
flowchart TD
    P["Prometheus 告警"] --> M["事件关联与调度"]
    M --> R["调查运行时 · Worker"]
    R --> A["Agent · 选择调查方向"]
    A --> T["ToolManager · 权限与参数校验"]
    T --> E["指标、日志、版本与源码"]
    T --> K["已发布的运维手册"]
    R <-->|"会话与检查点"| D[("MySQL")]
    U["React 工作台"] <-->|"请求与实时事件"| W["FastAPI · REST / SSE"]
    W -->|"人工线索与回复"| R
    W -->|"提案与审批"| F["受控执行与审计"]
    M -->|"告警解除"| V["业务恢复验证"]
    F --> D
    V --> D
```

**源码入口**　[监控](monitor/) · [调查运行时](investigation/) · [Agent](agent/) · [工具](tools/) · [知识库](knowledge/) · [修复审批](remediation/) · [恢复验证](recovery/) · [工作台](frontend/src/pages/)

## 设计取舍

### 调查中断后，如何接着查？

Worker 将调查进度与调用记录保存在 MySQL 中。恢复时检查已完成的操作、剩余预算和证据时效。租约与持有者校验限制过期 Worker 写回结果。浏览器断线后可从上次收到的事件位置继续读取时间线。

### 手册和现场数据冲突时，应该相信谁？

手册提供排查路径，现场观测用于判断当前状态。例如，[订单服务 5xx 手册](knowledge/corpus/order-service-high-http-5xx.md)列出了应用异常和数据库异常两条路径。若数据库指标缺失，调查会保留这个证据缺口，不能据此排除数据库故障。

### 谁能执行修复？

值班人员可以提供线索、暂停或继续调查。人工回复只进入调查上下文。修复操作另走提案、审批和执行流程，执行前还要检查目标与参数。外部 MCP 客户端仅可查询区间指标和服务健康状态。

## 评测记录

以下是仓库保存的历史快照。三组评测均未调用真实模型，适合检查检索质量、调查流程和并发行为，无法据此推算线上诊断准确率。

| 评测 | 记录结果 |
| --- | --- |
| [手册检索](evaluation/baselines/stage2_retrieval_v1.json) | 混合检索在 25 条有答案的查询中，全部于前 5 项命中目标。另有 5 条无匹配查询，均正确返回空结果。 |
| [诊断回放](evaluation/baselines/m4_1_v1.json) | 启用与关闭手册检索各回放 8 个案例。两组均命中 5 个已知根因，并在另 3 个案例中保留证据不足的判断。 |
| [并发负载](evaluation/baselines/m4_2_load_v1.json) | 高并发档优化后完成 12/12 个调查，记录到的死锁从 11 次降至 0 次。检索 P95 仍约为 2.69 秒。 |

## 本地体验

[Docker Compose 演示环境](compose.yaml)默认使用离线回放，无需模型密钥。启动后可先浏览事件列表、调查会话和评测摘要。

<details>
<summary><strong>展开启动与停止命令</strong></summary>

在全新克隆的仓库根目录执行。需要支持 `--wait` 的 Docker Compose，并确保本机端口 8088 和 18001 可用。

```sh
docker compose -p incident-preview up --build -d --wait --wait-timeout 240
```

打开 `http://127.0.0.1:8088`。体验结束后运行 `docker compose -p incident-preview down` 停止演示并保留数据卷。

</details>
