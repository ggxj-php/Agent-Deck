# 小鱼与搜索 Implementation Plan

> **For agentic workers:** Use executing-plans inline as requested.

**Goal:** 小鱼继承本轮工具，web_search 逐条评分并在低分时自动升级。

**Architecture:** 在现有会话内使用相同工具执行器，主轮负责界面事件与记忆。搜索使用本机 BGE 可选重排，保留原始结果作故障回退。

**Tech Stack:** Python, pytest, SSE, local_bge

**Spec:** 用户本轮要求，直接实现，不派代理，兼容旧 APP。

## Global Constraints
不递归派鱼，不突破主轮权限、工具开关、隔离、审批和数据边界，不改变客户端协议。

## Review Focus
多工具看图顺序；跨会话写入；重复副作用；向量不可用；付费开关和缓存隔离。

### Task 1: 继承和事件回传
- [x] 在 tests/test_shoal.py 测试当轮工具、真实图片、伪造调用、记忆与互动、重复调用。旧只读实现失败。
- [x] 修改 deck/shoal.py 的 School.run 和 _Fish.work，deck/core.py 消费待处理事件，保持原协议。小鱼共用主轮总工具熔断，但每条独立计算搜索次数，每种搜索工具每条最多 2 次，不占主会话搜索次数。每条另有 8 次工具调用上限。

### Task 2: 搜索评分及升级
- [x] 新建 tests/test_search_rank.py 模拟本地引擎、向量故障、付费升级/开关和缓存。旧实现未打分而失败。
- [x] 修改 deck/tools/search.py 的 web_search(keyword,max_results) 与 deck/kb/local_bge.py，按单条相关性排序，最高分低于 55 时尝试一次付费兜底。自动升级计入原 web_search，按相同查询、条数、向量与付费权限合并并发请求。

## 服务端运行说明

无需改 APP。图片使用当前会话文件路径，支持多模态时在同批工具回执之后附图，否则沿用视觉模型文字回执。小鱼不接收整段主会话；先查公开资料，再读私有文件，避免外传。已执行的写操作不会因停止小鱼自动回滚。

本机 BGE 复用已有 TAFFY_KB_BGE_DB、BGE_TOKEN、本机后端和向量总开关，不启用云端向量。查询和候选各发一次本机请求，超时退回关键词；阈值为经验值，非可信度概率。付费升级需要 ultra 工具组、当轮授权和官方搜索密钥；关闭 ultra 组可停用，代价是手动 ultra 工具也会停用。升级不取付费正文，失败时保留普通结果。
