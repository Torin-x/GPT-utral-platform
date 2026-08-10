# GoPay 工作台任务清单

- [x] Task 1: 定义并验证 GoPay 工作台合同
  - Acceptance: manifest、配置、代理分配、适配器和 pipeline 行为均有失败测试。
  - Verify: `.venv\\Scripts\\python.exe -m pytest tests/test_gopay_workbench.py -q`
  - Files: `tests/test_gopay_workbench.py`

- [x] Task 2: 实现后端外围适配
  - Acceptance: ID/TH 池规范化并持久分配；核心结果映射为工作台结果；敏感值不出现在事件或错误中。
  - Verify: focused pytest passes.
  - Files: `workbenches/gopay_config.py`, `workbenches/gopay_proxy_allocator.py`, `workbenches/gopay_link_adapter.py`, `workbenches/registry.py`

- [x] Task 3: 接入工作台服务与流水线
  - Acceptance: 缺池拒绝创建；成功结果保存链接；失败和取消状态正确落库。
  - Verify: focused pytest plus related workbench pipeline tests.
  - Files: `application/workbenches.py`, `application/workbench_pipeline.py`

- [x] Task 4: 接入工作台 UI 和导航
  - Acceptance: GoPay 位于工作台分组；旧 URL 重定向；入口模式、代理配置、进度、结果与韩国工作台操作保持一致。
  - Verify: frontend build, lint, browser inspection.
  - Files: `frontend/src/lib/workbenches.ts`, `frontend/src/pages/Workbench.tsx`, `frontend/src/App.tsx`

- [x] Task 5: 审查、提交并合并本地 main
  - Acceptance: 无核心目录改动；测试和构建通过；提交后本地 main 包含该提交。
  - Verify: `git diff --check`, relevant tests, `git rev-parse HEAD:extensions/gopay_link_extractor`, Git log/status.
  - Files: Git metadata only.
