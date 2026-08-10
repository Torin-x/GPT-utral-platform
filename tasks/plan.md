# Implementation Plan: GoPay 工作台集成

## Overview

以外围配置、代理分配和适配器连接现有 GoPay 核心，再复用统一工作台服务、流水线和韩国提链的页面结构。旧独立入口仅做兼容重定向，不再作为侧边栏主入口。

## Architecture Decisions

- 核心扩展保持不可变；所有字段映射、异步桥接、日志脱敏位于 `workbenches/gopay_link_adapter.py`。
- 新 API 不另起资源模型，扩展现有 workbench manifest/profile/run/result 合同。
- 双代理池使用现有持久化游标仓储，避免并发批次重复从第一条开始。
- GoPay 使用“已有账号 / 手动多 AT”，不继承韩国提链的注册、支付 API、订阅和 Codex 后续动作。
- UI 复用韩国工作台的页面骨架、模式切换、代理卡片、日志、进度、结果历史和操作菜单，仅替换业务标签及阶段。

## Task List

### Phase 1: Contract and tests
- [x] Add manifest/config/allocator/adapter/service/pipeline failing tests.
- [x] Run focused pytest and confirm failures are caused by missing GoPay workbench integration.

### Phase 2: Backend boundary
- [x] Add canonical GoPay config and ID/TH proxy allocator.
- [x] Add async core adapter with cancellation and secret redaction.
- [x] Register GoPay profile validation and pipeline dispatch.
- [x] Persist successful links and terminal result metadata.

### Checkpoint: Backend
- [x] Focused GoPay tests pass.
- [x] Existing GoPay extractor tests pass.
- [x] Protected core tree is unchanged.

### Phase 3: Frontend integration
- [x] Add GoPay manifest/type/default configuration.
- [x] Add workbench route and legacy redirect.
- [x] Move the visible navigation entry into the workbench group.
- [x] Add ID/TH proxy controls, GoPay stages, readiness, progress, and result fields using the shared page.

### Checkpoint: UI
- [x] TypeScript/Vite build succeeds.
- [x] Changed frontend files pass ESLint.
- [x] Sidebar, route, responsive layout, empty state, running state, and result actions are visually verified.

### Phase 4: Review and integration
- [x] Review correctness, architecture, secret handling, and cancellation.
- [x] Run related backend regression tests.
- [x] Verify protected core tree hash.
- [x] Commit atomic changes and merge the feature branch into local `main`.

## Risks and Mitigations

| Risk | Impact | Mitigation |
|---|---|---|
| Core async extractor called from sync worker | Medium | Adapter owns `asyncio.run` and cancellation polling. |
| Sensitive AT/proxy data leaks through provider messages | High | Redact at adapter boundary and test emitted/logged content. |
| Shared Workbench component gains scattered conditionals | Medium | Keep GoPay-specific mapping in small helpers and reuse generic result UI. |
| Existing direct URL/bookmarks break | Medium | Retain a redirect from `/gopay-link-extractor`. |
| Concurrent runs reuse proxy starts | Medium | Reserve both pools through existing atomic cursor repository. |

## Open Questions

None blocking. The implementation uses the current repository conventions and the protected-core constraint as authoritative.
