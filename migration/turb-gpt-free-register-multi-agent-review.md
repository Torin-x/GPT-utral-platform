# turb-gpt-free-register 迁移方案多代理审查报告

> 日期：2026-07-24  
> 审查对象：`migration/turb-gpt-free-register-migration-design.md`  
> 修订结果：设计文档已升级为 v1.1

## 1. 审查分工

本轮并行执行三项专项审查：

1. **前端体验审查**：页面布局、双模式操作、日志、运行状态和左侧导航。
2. **后端迁移审查**：数据目录、SQLite、任务状态、Bridge、备份、导入和打包。
3. **UPI 代理审查**：源代码阶段映射、两池模型、游标、并发和旧配置迁移。

## 2. 最终决策摘要

### 2.1 前端以“顺手和清晰”为第一优先级

工作台界面采用两张参考图的组合：

- 图 2 的左侧输入/配置、右侧实时运行结构。
- 图 1 的状态汇总、结果表和批量操作能力。
- 主操作只保留开始、停止、重试失败项；低频动作进入更多菜单。

当前目标项目全局 `max-w-6xl` 和长卡片注册页会限制工作台体验，因此 `/workbench/*` 使用独立宽屏 Shell：

- 1440px 以上约 1720px 或近似全宽。
- 1280px 以上 5/12 配置 + 7/12 运行中心。
- 小屏改为上下布局。
- 操作条 sticky，随时可以停止任务。

运行中心显示结构化阶段、活动账号、Worker、成功/失败、耗时、心跳和 SSE 连接状态。原始日志作为详情层，页面刷新后从后端恢复活动运行。

### 2.2 UPI 主界面只显示两个代理池

源代码和测试确认真实有效角色只有：

1. **印度通道池**：入口 Checkout 与出口 Provider/Approve 共用。
2. **中间促销池**：Promotion 阶段使用，默认 BR。

界面路线：

```text
印度通道池 → 中间促销池 → 印度通道池
```

Bridge 固定展开：

```python
checkout_proxy_pool = inout_pool
provider_proxy_pool = inout_pool
promotion_proxy_pool = promotion_pool
reuse_checkout_for_provider = True
```

源实现已经复用 checkout/provider：`pix_service` 只给 checkout 和 promotion 分配窗口，provider 直接复制 checkout；`upi_exe_engine` 最终也只生成 IN 与 BR 两个代理文件。

源配置核对结果：

- checkout 500 条。
- provider 500 条，内容与 checkout 完全一致。
- promotion 500 条。
- 游标 checkout=6180、promotion=6180、provider=0。
- 24 项 UPI 相关测试通过。

本轮复核命令：

```powershell
python -m pytest tests/test_upi_pix_integration.py tests/test_upi_retry_budget.py -q
python -m pytest tests/test_upi_browser_first.py -q
```

结果分别为 15 passed 和 9 passed。

新数据库只维护 `channel`、`promotion` 两个活跃游标。provider 是 alias，不生成第三个游标，也不重复推进印度池。

### 2.3 数据目录与打包路径必须统一

数据库、备份、缓存、日志、截图和 UPI 产物统一使用：

```text
APP_DATA_DIR/
├─ db/
├─ backups/
├─ runtime-cache/
├─ runtime-artifacts/
└─ logs/
```

Electron 从用户数据目录注入，Docker 映射 `/app/data`，开发态使用项目 `data/`。安装目录和 vendored 目录只承载代码资源。

### 2.4 核心只读需要具体 Bridge 接缝

源核心具有旧 JSON、TXT、缓存和运行目录副作用。Bridge 实施时需要：

- 替换注册保存回调和运行目录模块变量。
- PIX 调用返回结果的低层入口。
- UPI 通过 shim 固定展开两池参数。
- 最终结果先写原子 result artifact，再通知主进程。
- 完整运行前后验证 vendored 目录无文件变化。
- Windows 取消覆盖 Bridge、multiprocessing、Chrome 和本地代理进程树。

Legacy Worker 使用独立依赖锁；发布态增加内置 `--legacy-worker` 入口。

### 2.5 任务和运行状态的职责已经明确

- `TaskModel`：调度、取消和进程生命周期。
- `workbench_runs`：工作台运行汇总。
- `workbench_run_items`：逐账号/逐输入状态。
- Task 的进度由运行项投影更新。
- pending 重启后继续排队；claimed/running 标记 interrupted。
- result artifact 已存在时由启动恢复器补录。

### 2.6 JSON 备份采用一致性快照

独立的多个 `latest.json` 可能来自不同数据库时点，现修订为单次只读事务导出一个快照目录：

```text
snapshots/{snapshot_id}/
├─ manifest.json
├─ accounts.json
├─ profiles.json
├─ runs.json
└─ links.json
```

manifest 保存 schema version、outbox 高水位、数量和文件哈希。恢复时加载快照并重放高水位之后的 JSONL 事件。

### 2.7 首轮迁移使用数据库副本

源数据先复制到只读 staging，再在目标数据库副本导入。完整性、外键、数量、指纹和抽样校验通过后原子切换数据库文件。切换前整库是主要回滚点，`migration_imports` 用于幂等与审计。

## 3. UPI 旧配置迁移规则

```text
channel_pool = ordered_unique(checkout_pool + provider_pool)
promotion_pool = old promotion_pool
channel_cursor = old checkout cursor
promotion_cursor = old promotion cursor
```

- checkout/provider 相同时只保留一份。
- 一侧为空时使用另一侧。
- 两侧不同则有序合并、游标归零并生成迁移警告。
- provider cursor 只进入审计元数据。
- 自动注册与手动 AT 共用同一 Profile 和两池游标。

## 4. 增补验收重点

1. UPI 页面只有两个业务代理输入。
2. 保存一次后，两种模式、刷新和重启均回显一致。
3. Bridge 契约断言 checkout===provider===印度池。
4. 并发 reserve 不重叠，provider 不重复推进游标。
5. 用户从结构化阶段直接看懂当前运行位置。
6. 手动模式从粘贴、解析到开始位于首屏。
7. 停止和重试按钮在滚动后仍可见。
8. Electron 更新后数据继续位于同一 `APP_DATA_DIR`。
9. Bridge 成功、主进程提交前崩溃时可从 artifact 补录。
10. 快照中断时上一份完整备份仍可恢复。

## 5. 审查后的实施顺序

1. `APP_DATA_DIR`、Schema migration、SQLite connect hook。
2. Workbench registry、宽屏 Shell 和三个空工作台。
3. Legacy Worker、Bridge 协议、结果 artifact 和进程树取消。
4. 省流注册工作台。
5. PIX 工作台。
6. UPI 两池工作台。
7. 一致性 JSON 快照与恢复。
8. staging 导入、校验和数据库原子切换。
