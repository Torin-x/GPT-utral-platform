# Spec: GoPay 工作台集成
## Objective

把现有 GoPay 提链扩展接入统一工作台，入口位于侧边栏“工作台”分组。交互结构、批量运行、配置持久化、实时进度、历史结果、复制和打开链接等操作遵循韩国提链工作台的现有模式。

## Assumptions

1. `extensions/gopay_link_extractor` 是受保护的核心实现，只允许通过外围适配器调用。
2. GoPay 工作台支持“已有账号”和“手动多 AT”两种入口，不新增自动注册流程。
3. 印尼代理用于 Checkout/Provider，泰国代理用于 Promotion；每个账号从两个持久化代理池各领取一个起始位置。
4. 旧 `/gopay-link-extractor` 地址保留兼容，并重定向至 `/workbench/gopay`。
5. 既有 `/api/gopay-link-extractor/*` 接口继续保留；新工作台统一使用 `/api/workbenches/*`。

## Tech Stack

- Backend: Python 3.12, FastAPI, SQLModel, pytest
- Frontend: React 19, TypeScript 5.9, Vite 8, Tailwind CSS
- Existing execution boundary: `application/workbench_pipeline.py`
- Protected core boundary: `extensions/gopay_link_extractor`

## Commands

- Focused backend: `.venv\\Scripts\\python.exe -m pytest tests/test_gopay_workbench.py -q`
- Related backend: `.venv\\Scripts\\python.exe -m pytest tests/test_workbenches_api.py tests/test_workbench_pipeline.py tests/test_gopay_link_extractor.py -q`
- Frontend build: `npm run build` from `frontend`
- Frontend lint: `npm run lint -- <changed frontend files>` from `frontend`
- Protected tree check: `git rev-parse HEAD:extensions/gopay_link_extractor`

## Project Structure

- `workbenches/gopay_config.py`: persisted configuration normalization
- `workbenches/gopay_proxy_allocator.py`: ID/TH cursor reservations
- `workbenches/gopay_link_adapter.py`: stable boundary around the protected extractor
- `application/workbenches.py`: profile and run validation
- `application/workbench_pipeline.py`: workbench orchestration only
- `frontend/src/pages/Workbench.tsx`: shared Korean-style workbench presentation
- `frontend/src/lib/workbenches.ts`: manifest/type fallback
- `frontend/src/App.tsx`: sidebar and route placement
- `tests/test_gopay_workbench.py`: contract and integration coverage

## Interface Contract

The adapter accepts one account token plus one assigned ID proxy and one assigned TH proxy. It emits sanitized workbench events and returns:

```python
{
    "ok": True,
    "link": "TARGET",
    "provider_url": "TARGET",
    "protocol": "stripe",
    "methods": ["card", "link", "gopay"],
    "amount": 0,
    "currency": "IDR",
    "zero": True,
    "retries": 0,
    "payment_proxy": "http://***:***@HOST:PORT",
    "promo_proxy": "http://***:***@HOST:PORT",
}
```

Raw ATs and proxy credentials are never included in progress events, errors, results, or logs.

## Testing Strategy

- Unit: manifest, config normalization, proxy cursor allocation, adapter mapping and redaction.
- Service integration: run creation rejects missing ID or TH pools.
- Pipeline integration: adapter result is persisted as an extracted link and the run reaches a terminal success state.
- Frontend: TypeScript build and ESLint for changed files, followed by browser inspection of route/sidebar/layout.

## Boundaries

- Always: reuse workbench APIs and storage, validate both proxy pools, keep compatibility routes, sanitize sensitive values.
- Ask first: schema migrations, dependency additions, removal of the old API.
- Never: edit files under `extensions/gopay_link_extractor`, persist raw proxy credentials in result payloads, expose ATs in logs.

## Success Criteria

1. `/workbench/gopay` appears under the sidebar workbench group.
2. Existing accounts and manual ATs can create batch runs using persisted ID/TH proxy pools.
3. Live progress and persistent results follow the shared workbench layout and expose copy/open actions.
4. Missing either proxy pool prevents run creation with a clear validation error.
5. Focused tests, related tests, frontend build, and lint pass.
6. `extensions/gopay_link_extractor` Git tree remains `6ed72c6c3ac44b0ead0c0679e5e13da4a13dedeb`.
