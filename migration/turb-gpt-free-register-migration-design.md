# turb-gpt-free-register 模块化迁移准备设计

> 版本：v1.1（多代理审查修订版）  
> 日期：2026-07-24  
> 源项目：`E:\Project\gpt-resister\turb-gpt-free-register`  
> 目标项目：`E:\Project\GPT超级集成项目`

## 1. 设计结论

本次迁移采用 **“目标项目统一编排 + 源核心只读内嵌 + SQLite 主存储 + JSON 异步备份”** 的方案：

1. 保留目标项目现有的 FastAPI、React、SQLModel、任务队列和 SSE 日志体系。
2. 新增可扩展的“工作台”模块层，首批包含：
   - 注册工作台
   - PIX 提链工作台
   - UPI 提链工作台
3. 源项目的注册、PIX、UPI 引擎文件按源提交完整复制并锁定哈希，通过独立子进程桥接调用；业务核心文件本身不做编辑。
4. 不把源项目 Flask 单页前端迁入目标项目；界面和交互使用目标项目 React 组件重做。
5. 正常运行只查询和更新 SQLite；JSON 不参与列表查询、分页、任务调度和代理游标计算。
6. JSON 作为异步灾备层：增量 JSONL 日志 + 原子全量快照，数据库事务不等待大 JSON 文件重写。
7. 代理配置按工作台保存，不按“自动模式/手动 AT 模式”分别保存，因此同一 UPI 配置录入一次后，两种模式直接共用。
8. UPI 主界面只保留两个代理池：印度通道池和中间促销池；桥接层把印度池同时映射到核心的 checkout/provider 参数。
9. 工作台采用独立宽屏布局：左侧输入与配置、右侧运行进度与结构化日志、下方运行项和结果表，运行状态无需依赖阅读原始日志判断。
10. 所有持久数据统一落到 `APP_DATA_DIR`，Electron 更新、Docker 部署和源码开发使用同一目录规则。

## 2. 已盘点现状

### 2.1 目标项目

- 后端：FastAPI + SQLModel + SQLite。
- 前端：React 19 + TypeScript + Vite + Tailwind。
- 已有基础能力：
  - `TaskModel` / `TaskEventModel` 持久化任务和日志。
  - `TaskRuntime` 后台调度。
  - SSE 实时任务日志。
  - `AccountModel`、凭证图、代理池、Provider 配置。
  - 可折叠左侧栏和平台动态列表。
- 当前数据库文件尚未生成，首次启动会由 `init_db()` 创建。
- 目标基线提交：`0f23cc09c5aeaa9f786ce97e23df00d407b27bb7`。

### 2.2 源项目

- 后端/前端：Python + Flask + 单文件原生 HTML/JS。
- 注册核心：Playwright 无头注册、低流量拦截、静态资源缓存、代理链、邮箱/OTP。
- PIX 核心：本地提链、CDK 远程提链、支付和批次编排。
- UPI 核心：独立 UPI 引擎、代理分段、状态识别和运行产物。
- 源提交：`48aefea978136c3bbcf75ec20cb07ae95932ce80`。
- 源代码工作区无已修改的跟踪文件；未跟踪项主要是浏览器、日志和运行产物目录。
- 当前业务数据主要依赖 JSON/TXT；这也是大批次运行时容易出现文件重写卡顿的主要位置。

### 2.3 数据规模快照

| 数据 | 当前规模 | 迁移去向 |
|---|---:|---|
| 注册成功账号 | 965 | `accounts`、`account_credentials`、`account_overviews` |
| 待注册邮箱素材 | 1202 | 新增 `registration_materials` |
| API 邮箱素材 | 0 | 新增 `registration_materials` |
| PIX 历史批次 | 79 | `workbench_runs`、`workbench_run_items`、`extracted_links` |
| PIX 自动化配置 | 23 个顶层字段 | `workbench_profiles`、`proxy_profiles` |
| Codex 导出状态 | 350 条 | 后续扩展模块或现有账号导出状态 |

盘点文件只记录结构、数量和哈希，不记录真实凭证值，详见同目录下的基线文件。

## 3. 迁移范围

### 3.1 第一阶段必须完成

1. 无头浏览器省流注册引擎迁入。
2. 注册、PIX、UPI 三个工作台和左侧导航。
3. 两种统一入口模式：
   - `auto_register`：自动注册成功后继续提链。
   - `manual_token`：粘贴 Access Token 或 Session JSON 后直接提链。
4. UPI、PIX、注册代理配置持久化并跨模式复用。
5. SQLite 主存储、JSON 双备份。
6. 源账号、邮箱池、PIX 配置和历史批次的一次性幂等导入。

### 3.2 后续通过同一框架扩展

- Codex OAuth/导出。
- 支付、订阅检测、CPA/Sub2API 导出。
- 新的提链类型或注册驱动。
- 工作台开关、排序和权限。

## 4. 总体架构

```mermaid
flowchart LR
  UI["React 工作台界面"] --> API["FastAPI Workbench API"]
  API --> APP["Application 编排服务"]
  APP --> TASK["现有 TaskRuntime / SSE"]
  TASK --> ORCH["Workbench Orchestrator"]
  ORCH --> BRIDGE["Legacy Engine Bridge 子进程"]
  BRIDGE --> REG["冻结的省流注册核心"]
  BRIDGE --> PIX["冻结的 PIX 核心"]
  BRIDGE --> UPI["冻结的 UPI 核心"]
  APP --> DB[("SQLite / WAL")]
  DB --> OUTBOX["Backup Outbox"]
  OUTBOX --> JSON["JSONL 增量 + JSON 快照"]
```

核心原则是把 **任务状态、账号、配置、代理、结果、游标** 放在目标数据库里；源项目只提供引擎能力。

## 5. 建议目录结构

```text
E:\Project\GPT超级集成项目\
├─ api/
│  └─ workbenches.py
├─ application/
│  ├─ workbenches.py
│  ├─ workbench_runs.py
│  └─ migration_import.py
├─ domain/
│  └─ workbenches.py
├─ infrastructure/
│  ├─ workbench_repository.py
│  ├─ proxy_profiles_repository.py
│  └─ backup_repository.py
├─ services/
│  ├─ workbench_runtime.py
│  ├─ legacy_engine_bridge.py
│  └─ json_backup_worker.py
├─ workbenches/
│  ├─ registry.py
│  ├─ register/manifest.py
│  ├─ pix/manifest.py
│  └─ upi/manifest.py
├─ vendor/
│  └─ turb_gpt_free_register/
│     ├─ core/                 # 源文件只读复制
│     ├─ config/               # 源文件只读复制
│     ├─ sentinel/             # 源运行依赖
│     ├─ main.py               # 源依赖入口
│     ├─ bridge_runner.py      # 新增桥接文件，不属于冻结源文件
│     ├─ SOURCE_COMMIT
│     └─ CORE_SHA256SUMS
└─ frontend/src/
   ├─ features/workbenches/
   ├─ pages/workbenches/
   └─ components/workbenches/
```

业务数据目录与代码目录分离，统一由 `APP_DATA_DIR` 指定：

```text
APP_DATA_DIR/
├─ db/account_manager.db
├─ backups/
├─ runtime-cache/headless/
├─ runtime-artifacts/
└─ logs/
```

- 开发模式默认使用项目下的 `data/`。
- Electron 由主进程把 `app.getPath("userData")` 对应目录传给后端。
- Docker 固定映射 `/app/data`。
- 数据库、备份、截图、浏览器缓存和 UPI 产物全部从该根目录派生。
- vendored 代码目录按只读资源处理，持久数据路径不根据其 `__file__` 计算。

## 6. 核心代码零改动方案

### 6.1 冻结范围

至少冻结以下引擎及其本地依赖闭包：

- `core/headless_registration.py`
- `core/browser_traffic.py`
- `core/browser_use_registration.py`
- `core/registration_service.py`
- `core/pix_trial.py`
- `core/pix_cdk.py`
- `core/pix_payment.py`
- `core/pix_service.py`
- `core/pix_store.py`
- `core/upi_core.py`
- `core/upi_worker.py`
- `core/upi_status.py`
- `core/upi_proxy.py`
- `core/upi_exe_engine.py`
- `core/upi_reference/`
- 上述文件依赖到的 `config/`、`sentinel/` 和其他 `core/` 文件。

实施时将源提交号和 SHA-256 清单放入 `vendor/turb_gpt_free_register/`，CI 每次构建执行哈希校验。需要升级核心时，按“更新源提交 → 重建清单 → 跑契约测试”的流程进行，而不是直接在目标项目里修源文件。

### 6.2 为什么使用独立子进程

源项目的包名是顶层 `core`、`config`，与目标项目同名。直接在同一 Python 进程 import 会出现模块覆盖、全局变量串用和路径写错。独立子进程可以：

- 让源 `core` 始终解析到 vendored 目录。
- 隔离 Playwright、代理链、UPI 全局锁和运行缓存。
- 单任务异常时不拖垮 FastAPI 主进程。
- 通过终止子进程实现最终取消兜底。

### 6.3 桥接协议

主进程通过 stdin 写入一条 JSON 请求，子进程通过 stdout 输出 JSONL：

```json
{"operation":"upi.extract","run_item_id":123,"input":{"credential_ref":"cred_x"},"config":{"proxy_profile_id":7}}
```

```json
{"type":"log","level":"info","stage":"checkout","message":"..."}
{"type":"progress","current":3,"total":8,"stage":"promotion"}
{"type":"result","ok":true,"data":{"link":"..."}}
```

桥接层负责：

1. 将数据库配置转换成源核心需要的参数。
2. 把核心日志转成现有 `TaskEventModel` 事件。
3. 把结果标准化后交回主进程落库。
4. 将浏览器缓存和 UPI 产物目录指向 `APP_DATA_DIR`。
5. 注册流程通过桥接注入结果捕获回调，避免源核心继续把账号写入旧的大 JSON 文件；核心文件内容保持原样。
6. 在导入引擎后替换明确的存储接缝：`headless_registration.save_account_data`、缓存目录、UPI 运行目录、失败产物目录和 OTP 输入入口。
7. PIX 稳态任务调用 `pix_trial` / `pix_cdk` 等返回结果的低层入口；`pix_service` 只保留为兼容和行为基线。
8. 最终结果先原子写入 `APP_DATA_DIR/runtime-artifacts/{run_item_id}/result.json`，再发送终态事件，主进程重启后可补录已完成结果。

桥接协议必须包含：`protocol_version`、`request_id`、`run_item_id`、心跳、阶段超时、最大行长度和唯一终态。stdout/stderr 同时消费并脱敏。Windows 取消任务时由 Job Object 或等价的进程树管理覆盖 Bridge、UPI multiprocessing、Playwright/Chrome 和本地代理子进程。

Legacy Worker 使用独立依赖锁文件。开发态可使用专用 venv；Electron/PyInstaller 发布态增加 `--legacy-worker` 内置入口，发布包不依赖系统 Python 或外部源码脚本。

### 6.4 首批引擎映射

| 工作台动作 | 源核心入口 | 目标层职责 |
|---|---|---|
| 省流无头注册 | `run_headless_registration` | 邮箱分配、任务状态、账号入库、日志 |
| PIX 本地提链 | `generate_pix_trial` | 并发、代理游标、结果入库 |
| PIX CDK 提链 | `run_extraction` | CDK 分配、远端任务状态、取消 |
| UPI 提链 | `generate_opll_upi_long_link` | 账号队列、代理配置、结果标准化 |
| AT/Session 解析 | 源解析函数 | 输入预检、展示摘要、建立运行项 |

`pix_service.py` 和 `pix_store.py` 继续随核心原样保留，作为行为基线和兼容入口；稳定运行时由目标项目数据库接管其原有批次状态和 JSON 存储职责。

完整运行前后需要校验 vendored 目录的文件列表和哈希均保持一致，运行产物只允许出现在 `APP_DATA_DIR`。

## 7. 工作台模块规范

每个工作台提供一个 manifest，左侧栏、路由、表单和后端能力从 manifest 注册：

```python
WorkbenchManifest(
    key="upi",
    title="UPI 提链",
    route="/workbench/upi",
    icon="link",
    entry_modes=["auto_register", "manual_token"],
    task_type="workbench.upi",
    profile_schema="upi-v1",
    enabled=True,
    order=30,
)
```

新增类别时只增加 manifest、表单 schema、后端 handler 和结果渲染器，不再修改整套侧栏与任务框架。

## 8. 两种模式的统一流程

### 8.1 注册工作台

#### 自动注册

`邮箱素材 → 领取代理 → 省流无头注册 → AT/Session → 账号入库 → 可选后续动作`

#### 手动导入 AT/Session

`粘贴 AT/Session JSON → 解析与校验 → 生成临时凭证或账号资产 → 入库`

此模式使注册工作台也具备两种入口，并为 PIX/UPI 手动模式提供统一的凭证来源。

### 8.2 PIX 工作台

#### 自动注册后提链

`创建运行 → 自动注册 → 保存账号 → PIX 提链 → 保存链接/二维码信息 → 完成`

#### 手动 AT 后提链

`解析 AT/Session → 预检 → PIX 提链 → 保存结果 → 完成`

### 8.3 UPI 工作台

#### 自动注册后提链

`创建运行 → 自动注册 → 保存账号 → UPI 提链 → 保存长链和账单摘要 → 完成`

#### 手动 AT 后提链

`解析 AT/Session → 预检 → UPI 提链 → 保存长链 → 完成`

两种模式最终汇入同一个 `run_item` 状态机，因此日志、取消、重试、结果列表和代理读取逻辑完全一致。

## 9. 状态机

运行级状态：

```text
pending → running → succeeded
                  ↘ partially_succeeded
                  ↘ failed
                  ↘ cancel_requested → cancelled
```

单项状态：

```text
queued
  → registering
  → credential_ready
  → prechecking
  → extracting
  → link_ready
  → succeeded
```

任意阶段可进入 `failed`、`cancel_requested`、`cancelled`。数据库保存当前阶段和阶段历史，前端不通过解析日志推断状态。

### 9.1 状态唯一真相

- `TaskModel`：排队、领取、取消和进程生命周期的唯一真相。
- `workbench_runs`：工作台汇总，`task_id` 必须 `UNIQUE NOT NULL`。
- `workbench_run_items`：逐账号/逐凭证状态的唯一真相。
- Task 的进度和成功/失败计数由运行项提交后投影更新。
- `partially_succeeded` 只属于 WorkbenchRun；对应 Task 使用 `succeeded` 并保留非零 `error_count`，兼容现有全局任务状态。

### 9.2 重启恢复

| 重启前状态 | 恢复处理 |
|---|---|
| `pending` | 保持排队 |
| `claimed` / `running` | 标记 `interrupted` |
| `cancel_requested` | 终止进程树后标记 `cancelled` |
| 已完成运行项 | 保持完成，重试时建立新 attempt |
| 已生成 result artifact、数据库缺记录 | 启动恢复器补录 |

现有 `mark_incomplete_tasks_interrupted()` 需要调整为保留 pending；应用关闭流程需要等待调度线程并回收 Legacy Worker 进程树。

## 10. 数据库设计

继续使用目标项目 SQLite。新增表均使用索引字段保存筛选条件，大块可变结果放 JSON 字段，但列表页不对 JSON 字段做扫描。

### 10.1 `workbench_profiles`

| 字段 | 用途 |
|---|---|
| `id` | 主键 |
| `module_key` | `register` / `pix` / `upi` |
| `name` | 配置名称 |
| `is_default` | 当前模块默认配置 |
| `config_json` | 非代理业务配置 |
| `revision` | 乐观锁和任务快照版本 |
| `created_at/updated_at` | 时间 |

唯一约束：`module_key + name`。

每个模块只允许一个默认项，使用 SQLite 部分唯一索引：`UNIQUE(module_key) WHERE is_default = 1`。更新接口使用 `revision` 乐观锁。

### 10.2 `proxy_profiles`

| 字段 | 用途 |
|---|---|
| `id` | 主键 |
| `module_key` | 配置归属工作台 |
| `name` | 配置名称 |
| `local_proxy` | 本地转发代理 |
| `primary_pool_ciphertext` | 主代理池；UPI 中代表印度通道池 |
| `secondary_pool_ciphertext` | 第二代理池；UPI 中代表中间促销池 |
| `stage_overrides_json` | checkout/provider 等阶段覆盖 |
| `primary_pool_fingerprint` | 主池内容指纹 |
| `secondary_pool_fingerprint` | 第二池内容指纹 |
| `is_default` | 默认配置 |
| `revision` | 乐观锁版本 |
| `updated_at` | 时间 |

唯一约束：`module_key + name`，默认项使用部分唯一索引。入口模式不进入唯一键，所以自动和手动模式读取同一条 UPI 配置。

UPI 固定保存两个逻辑池：

```text
primary   = india/channel pool
secondary = promotion/middle pool
stage_overrides = {
  checkout: "primary",
  provider: "primary",
  promotion: "secondary",
  reuse_checkout_for_provider: true
}
```

高并发游标使用独立 `proxy_pool_cursors(profile_id, pool_role, cursor_total, fingerprint, revision)` 表，role 只包含 `channel` 和 `promotion`。领取窗口采用原子更新或 `BEGIN IMMEDIATE`，`provider` 只是 channel alias。

### 10.3 `workbench_runs`

| 字段 | 用途 |
|---|---|
| `id` | UUID/字符串主键 |
| `task_id` | 关联现有任务表 |
| `module_key` | 工作台类型 |
| `entry_mode` | `auto_register` / `manual_token` |
| `profile_id/proxy_profile_id` | 使用的配置 |
| `config_snapshot_json` | 创建任务时的不可变配置快照 |
| `status/stage` | 运行状态 |
| `total/success_count/error_count` | 汇总 |
| `created_at/started_at/finished_at` | 时间 |

`task_id` 建唯一外键。创建运行同时接受 `client_request_id`，避免双击重复创建。

### 10.4 `workbench_run_items`

| 字段 | 用途 |
|---|---|
| `id` | 主键 |
| `run_id` | 所属运行 |
| `sequence` | 稳定顺序 |
| `account_id` | 可选关联账号 |
| `credential_input_id` | 手动 AT 输入引用 |
| `status/stage` | 单项状态 |
| `result_summary_json` | 小型结果摘要 |
| `error_code/error_message` | 结构化错误 |
| `attempt_no/retry_of_item_id` | 重试链路 |
| `started_at/finished_at` | 时间 |

唯一约束：`run_id + sequence + attempt_no`。

### 10.5 `credential_inputs`

用于手动 AT/Session 模式：

- 原文加密保存或按配置仅在任务期间保存。
- 保存 token 指纹、解析出的 subject/email/过期时间。
- API 和日志只返回掩码与指纹，不回传完整凭证。
- 可关联账号；无法解析邮箱时仍可作为独立运行输入。

### 10.6 `extracted_links`

保存 PIX/UPI 统一结果：

- `module_key`
- `run_id/run_item_id/account_id`
- `link_type`
- `url_ciphertext`
- `url_fingerprint`
- `status`
- `expires_at`
- `amount/currency/country`
- `details_json`
- `created_at/updated_at`

按 `module_key`、`status`、`created_at` 建索引。

`run_item_id + link_type + url_fingerprint` 建唯一约束，重复补录和重试保持幂等。

### 10.7 `registration_materials`

接管源项目的 Outlook/API 邮箱池：

- 邮箱、密码、client id、refresh token/code URL。
- `source_type`、`status`、`claimed_by_task_id`、`claimed_at`。
- 增加 `claim_token`、`lease_expires_at`、`attempt_count`、`last_error_code`、`last_error_at`、`used_at`。
- 使用带租约的条件更新完成领取；进程崩溃后由租约到期回收。
- `source_type + normalized_email` 建唯一约束。

### 10.8 `backup_outbox` 和 `migration_imports`

- `backup_outbox`：业务事务内记录待备份事件，后台工作线程消费。
- `migration_imports`：记录源文件、源行指纹、目标记录和导入批次，实现幂等导入与回滚审计。

`migration_imports(source_snapshot_id, source_record_fingerprint, target_table)` 建唯一约束。所有新外键明确 `ON DELETE RESTRICT` 或 `CASCADE`，由表关系决定，避免依赖 SQLite 默认行为。

## 11. SQLite 性能配置

SQLite 参数分为启动级和连接级。启动时执行并验证：

```sql
PRAGMA journal_mode=WAL;
```

每个数据库连接通过 SQLAlchemy connect hook 执行：

```sql
PRAGMA synchronous=NORMAL;
PRAGMA foreign_keys=ON;
PRAGMA busy_timeout=30000;
```

Engine 使用 `check_same_thread=False`、30 秒 timeout 和 `pool_pre_ping=True`。引入正式 `schema_version`/Alembic 迁移，新表和索引不继续依赖 `_ensure_column()` 堆叠。

并采用以下规则：

1. 任务日志小批量写入，不为每个字符写事务。
2. 大结果只在阶段变化或固定节流周期更新。
3. 列表页只查索引列和摘要列。
4. 代理游标使用单事务读取并递增。
5. JSON 快照线程独立运行，不占用任务执行线程。
6. 网络、浏览器和轮询期间不持有数据库事务。
7. 任务、运行项、素材租约和 backup outbox 通过 Unit of Work 在同一短事务提交。
8. 定期执行被动 WAL checkpoint，并监控 WAL、outbox 和磁盘容量。

## 12. JSON 双保险设计

### 12.1 运行规则

- SQLite 是唯一在线数据源。
- 每次关键事务同时写一条 `backup_outbox`。
- 备份线程把事件追加到：
  - `APP_DATA_DIR/backups/journal/YYYY-MM-DD.jsonl`
- 达到事件数或时间阈值后，在同一个只读事务中生成一致性快照目录：

```text
APP_DATA_DIR/backups/snapshots/
├─ 20260724T230000Z/
│  ├─ manifest.json
│  ├─ accounts.json
│  ├─ profiles.json
│  ├─ runs.json
│  └─ links.json
└─ LATEST
```

生成顺序：临时目录写入 → flush/fsync → 文件数量与 SHA-256 校验 → 整体目录原子重命名 → 原子更新 `LATEST`。`manifest.json` 保存 schema version、snapshot id、outbox 高水位和各文件校验值。

Outbox 使用至少一次投递，事件带唯一 event id；恢复时先加载快照，再重放高水位后的 JSONL 并去重。JSON 目录临时不可写时保留 outbox，界面显示积压数量和磁盘告警。

### 12.2 凭证字段

JSON 仍保持标准 JSON 结构，但敏感字段保存为加密对象：

```json
{"encrypted":true,"algorithm":"AES-GCM","nonce":"...","ciphertext":"..."}
```

这样备份完整可恢复，同时普通查看不会直接显示完整 AT、代理密码或邮箱刷新令牌。

密文对象还需包含 `key_id`、算法版本和 AAD。主密钥位于数据库和 JSON 备份目录之外；定义密钥轮换、旧 key 读取和密钥丢失报告规则。启动发现已有密文但缺少对应 key 时，在系统状态页明确报告。

### 12.3 恢复

提供独立命令：

```powershell
python scripts/restore_from_json_backup.py --snapshot latest --dry-run
python scripts/restore_from_json_backup.py --snapshot latest --apply
```

正常启动不扫描 JSON；只有数据库完整性检查失败或用户主动执行恢复时才读取备份。

恢复器校验 manifest、文件哈希、schema version 和外键，再写入新的数据库副本，校验通过后切换数据库文件。

## 13. 代理持久化规则

### 13.1 模块级默认配置

- 注册：注册代理池、Clash/本地转发、旁路主机、省流开关。
- PIX：本地代理、PIX 代理池、最大尝试次数、CDK API 配置。
- UPI 主界面：印度通道代理池、中间促销代理池、并发数。
- `upi_local_proxy` 属于高级本地转发设置，默认折叠，不计入两个业务代理池。

### 13.2 自动保存

普通字段输入后 600ms 防抖保存；大型代理文本在空闲 800–1200ms、失焦和开始任务前保存。请求携带 `expected_revision`，旧请求晚到时返回 409，避免自动保存乱序覆盖。页面显示“载入中/有修改/保存中/已保存时间/保存失败”。

### 13.3 运行快照

任务只引用 profile id 会导致历史任务在配置变化后不可复现，因此创建运行时同时保存 profile revision 和完整配置快照。代理池正文可以引用加密快照或内容指纹，避免明文复制到普通任务日志。

### 13.4 游标

UPI 同一代理池的自动注册与手动 AT 模式共用游标。游标在数据库事务内更新，并在代理池指纹变化时自动归零。

- channel/印度池和 promotion/中间池分别维护绝对累计游标；界面显示下一序号时才取模。
- 每个账号获得完整旋转池，前导窗口互斥；池记录数必须不少于本批账号数。
- provider/OUT 复用 channel/IN，不建立第三个活跃游标，也不重复推进游标。
- 修改印度池只重置 channel；修改中间池只重置 promotion。

### 13.5 UPI 两池到核心参数映射

前端只显示：

1. `印度通道代理池（入口 + 出口共用）`
2. `中间促销代理池（默认 BR）`

界面路线图：

```text
印度通道池 → 中间促销池 → 印度通道池
```

Bridge 固定展开：

```python
checkout_proxy_pool = upi_inout_proxy_pool
provider_proxy_pool = upi_inout_proxy_pool
promotion_proxy_pool = upi_promotion_proxy_pool
reuse_checkout_for_provider = True
```

单值兼容参数分别取对应池第一条。阶段覆盖由适配器生成，用户界面不提供第三池或手工 stage override。

旧配置迁移：

- `channel_pool = ordered_unique(checkout_pool + provider_pool)`，保持首次出现顺序。
- `promotion_pool = old promotion_pool`。
- channel 游标优先使用 checkout 绝对游标；provider 游标仅存审计元数据。
- checkout/provider 规范化后完全一致时保留 checkout 游标；仅一侧有值时采用该侧；两侧内容冲突时有序合并、游标归零并生成迁移警告。
- JSON 备份保存 canonical 两池；需要导出旧格式时再展开 `provider = channel`。

当前源配置审查结果为 checkout/provider 各 500 条且内容一致，promotion 500 条；活跃游标为 checkout 6180、promotion 6180、provider 0，能够无损映射为 channel 6180、promotion 6180。

## 14. 后端 API 设计

```text
GET    /api/workbenches
GET    /api/workbenches/{module_key}/profiles
POST   /api/workbenches/{module_key}/profiles
PATCH  /api/workbenches/{module_key}/profiles/{profile_id}
GET    /api/workbenches/{module_key}/proxy-profiles/default
PUT    /api/workbenches/{module_key}/proxy-profiles/default
POST   /api/workbenches/credentials/parse
POST   /api/workbenches/{module_key}/runs
GET    /api/workbenches/{module_key}/runs
GET    /api/workbenches/runs/{run_id}
POST   /api/workbenches/runs/{run_id}/cancel
POST   /api/workbenches/runs/{run_id}/retry-failed
GET    /api/workbenches/runs/{run_id}/results
GET    /api/workbenches/health
GET    /api/backups/status
```

任务日志继续复用：

```text
GET /api/tasks/{task_id}/logs/stream
```

创建运行示例：

```json
{
  "entry_mode": "manual_token",
  "profile_id": 2,
  "proxy_profile_id": 7,
  "inputs": [{"credential_input_id": 18}],
  "options": {"concurrency": 1}
}
```

API 约束：

- 创建运行接收 `Idempotency-Key` 或 `client_request_id`，重复请求返回同一运行。
- Profile PATCH/PUT 接收 `expected_revision` 或 `If-Match`，版本冲突返回 409。
- `credentials/parse` 返回带 TTL 的临时输入 id；任务 payload 只保存引用和指纹。
- `retry-failed` 为失败项创建新的 attempt，并设置 `retry_of_item_id`。
- runs/results/logs 全部分页；大型结果和调试产物返回摘要与文件引用。
- 健康接口展示 Legacy Worker 版本/哈希、备份 outbox 积压、最近快照和密钥状态。

## 15. 前端设计

### 15.1 左侧栏

新增一级分组“工作台”：

```text
工作台
├─ 注册
├─ PIX 提链
└─ UPI 提链
```

导航项由 `/api/workbenches` 返回，后续加模块时不硬编码整个侧栏。

- “工作台”默认展开，活动项使用整行强调背景。
- 对应模块有运行任务时显示状态点或数量；侧栏折叠后保留 tooltip 和状态点。
- Registry 加载期间显示骨架；接口异常时保留三个内置基础入口。
- `/register` 重定向到 `/workbench/register`，形成单一注册入口。

### 15.2 工作台通用布局

工作台融合参考图的两项优点：图 2 的“左输入、右运行”清晰布局，以及图 1 的状态汇总、结果表和批量能力。主操作固定为“开始、停止、重试失败项”，低频动作进入更多菜单。

```text
┌ 标题 / Profile / 保存状态 / 历史运行 ─────────────────────────┐
│ [自动注册并提取] [手动 AT/Session]     开始 停止 重试失败项    │
├──────────────────────┬────────────────────────────────────────┤
│ 输入与配置 5/12       │ 当前运行与实时日志 7/12                │
│ 模式输入              │ 状态、进度、成功/失败、活动 Worker     │
│ 注册/提链参数          │ 结构化阶段条                           │
│ 代理 Profile          │ 日志：时间/级别/阶段/账号/消息/耗时    │
│ 高级设置折叠          │ 筛选、暂停滚动、连接状态               │
├──────────────────────┴────────────────────────────────────────┤
│ 运行项与结果：全部 / 排队 / 运行 / 成功 / 失败                │
└───────────────────────────────────────────────────────────────┘
```

布局规则：

- `/workbench/*` 使用独立宽屏 Shell，1440px 以上最大宽度约 1720px 或近似全宽。
- 1280px 以上使用 5/12 + 7/12 双列；更窄屏幕改为上下布局。
- 普通页面继续沿用现有 `max-w-6xl`。
- 主操作条 sticky，滚动结果表后仍可随时停止任务。
- 现有长卡片注册页拆为首屏关键配置和折叠高级设置。

通用组件：

- `WorkbenchShell`
- `EntryModeSwitch`
- `CredentialInputPanel`
- `RegistrationPipelinePanel`
- `ProxyProfileEditor`
- `RunToolbar`
- `RunSummaryCards`
- `LiveTaskLog`
- `ExtractionResultTable`
- `RunStageStepper`
- `ConfigSaveIndicator`
- `ActiveRunRecovery`

### 15.3 页面路由

```text
/workbench/register
/workbench/pix
/workbench/upi
```

模式使用明显的 segmented control，前端文案如下：

| 工作台 | 自动模式 | 手动模式 |
|---|---|---|
| 注册 | 自动注册 | 导入 AT/Session |
| PIX | 自动注册并提取 | 手动凭证提取 |
| UPI | 自动注册并提取 | 手动凭证提取 |

模式可写入 `?mode=manual` 恢复界面状态；凭证正文不进入 URL、localStorage 或普通日志。切换模式时保留 Profile、代理、并发、高级参数和当前运行信息。

### 15.4 手动输入体验

- 大文本框同时接受原始 JWT、完整 Session JSON和多行混合输入，提供粘贴、解析、清空。
- 解析后展示总数、有效、过期、格式错误、掩码邮箱/subject、有效期和逐条错误。
- 有效项支持勾选提交；单条错误不阻塞整批。
- 有效项为 0 时，在开始按钮旁直接显示原因。
- 原始输入不写入浏览器 `localStorage`。
- 代理配置与输入模式分离，切换模式时代理内容不丢失。

### 15.5 运行过程可视化

前端直接消费结构化 `stage/status`，原始日志只是详情层。

自动模式全局阶段：

```text
准备素材 → 注册账号 → 获取凭证 → 预检 → 提取链接 → 保存结果
```

手动模式全局阶段：

```text
解析凭证 → 预检 → 提取链接 → 保存结果
```

UPI 详细阶段：

```text
预检 → 分配代理 → Checkout(IN) → 促销更新(MID) → Stripe确认 → Approve/轮询 → 链接完成
```

每个阶段显示等待、运行、成功、失败、跳过、耗时和最后心跳。当前运行区固定显示：活动账号/Worker、总进度、成功、失败、排队、当前尝试和连接状态。

运行项表包含：序号、邮箱/凭证掩码、入口模式、当前阶段、状态、代理角色、耗时、结果、错误摘要和操作。失败行可展开阶段历史；数百至上千条时使用分页或虚拟列表。

日志面板复用现有 SSE 和轮询兜底，并补充：

- SSE 已连接、重连中、已切换轮询状态。
- 级别、阶段、账号/Worker 筛选。
- 表格视图和 Worker 分组视图。
- 暂停自动滚动；“清空显示”只清本地视图。
- 大量日志虚拟化和服务端分页。
- 页面刷新后通过 API 恢复活动运行，而非依赖组件本地 task 状态。

### 15.6 配置反馈与 UPI 两池界面

标题区持续显示：`正在载入配置`、`有未保存修改`、`保存中`、`已保存 · 时间`、`保存失败 · 点击重试`。开始任务前强制保存，运行中显示“本任务使用配置快照”。

UPI 主配置只显示两个文本框：

1. 印度通道代理池：Checkout 与 Provider/OUT 共用。
2. 中间促销代理池：Promotion 阶段使用，默认 BR。

代理编辑器显示总行数、有效节点、重复节点、格式错误、掩码预览、测试状态和最后测试时间。统计只显示 canonical `channel_count` 与 `promotion_count`，不再把相同 checkout/provider 重复相加。

## 16. 源数据迁移映射

| 源文件/目录 | 目标 |
|---|---|
| `注册成功的邮箱.json` | 账号、凭证、概览、订阅/工作流状态 |
| `用于注册的邮箱.json` | 注册素材池 |
| `用于注册的API邮箱.json` | 注册素材池 |
| `PIX自动化配置.json` | PIX/UPI profile、canonical 两池代理 profile、两池游标 |
| `PIX提炼结果.json` | 历史运行、运行项、链接结果 |
| `注册代理状态.json` | 注册代理游标和指纹 |
| `codex_accounts/` | 现有账号凭证图或后续 Codex 工作台 |
| `codex_导出状态.json` | 导出状态 |
| `.run/headless_static_cache/` | 可选迁移到新缓存目录，默认可重建 |
| `.run/upi_reference/` | 只迁移需要保留的成功产物索引，原始调试产物归档 |
| `.env` | 按键名映射到数据库配置/环境变量，禁止直接复制真实文件 |

### 16.1 导入策略

1. 进入短暂维护窗口，把源 JSON/TXT 复制到带时间戳的只读 staging 目录。
2. 保存源文件大小、mtime 和 SHA-256；导入期间源快照变化则终止该批次。
3. 先 `--dry-run` 输出新增、更新、冲突和跳过数量。
4. 在目标 SQLite 副本上执行导入，源账号 id 通过 mapping 表转换，不直接复用。
5. 以“source snapshot id + 记录稳定指纹 + 目标表”作为幂等键。
6. 同平台同邮箱去重前先扫描目标重复记录；更新凭证和概览时保留来源审计。
7. 大文件流式解析、分批事务提交；大型调试响应和截图只保存路径、摘要与校验值。
8. 运行 `PRAGMA integrity_check`、外键、数量、指纹和抽样校验。
9. 校验通过后原子切换数据库文件，并保留切换前整库备份作为主要回滚点。
10. `migration_imports` 负责审计和幂等；若支持在线更新已有记录，则保存加密 before-image 并检查后续修改版本。

PIX 历史运行标记 `legacy_imported` 并保存源 schema version。UPI 旧 checkout/provider 字段按第 13.5 节合并，旧 provider cursor 进入审计元数据。

## 17. 配置迁移

源配置按以下顺序解析：

1. 工作台 profile。
2. Provider/系统配置。
3. 进程环境变量。
4. 引擎默认值。

首批映射包括：

- `HEADLESS_BROWSER_*` → 注册工作台 profile。
- `PIX_CDK_*` / `PIX_PAYMENT_*` → PIX profile。
- UPI checkout/provider → canonical 印度通道池，promotion → 中间促销池。
- `FOARGE_*` → 支付 Provider 或 PIX/UPI 高级设置。
- 邮箱、代理、Codex 等密钥 → 对应 ProviderSetting 或加密配置。

省流注册默认值：

- `HEADLESS_BROWSER_LOW_TRAFFIC = true`
- `HEADLESS_BROWSER_STATIC_CACHE = true`
- `HEADLESS_BROWSER_HEADLESS = true`

系统级新增：

- `APP_DATA_DIR`：统一数据库、备份、缓存、日志和运行产物目录。
- `LEGACY_WORKER_MODE` / worker 依赖版本：发布态桥接入口和健康检查。

## 18. 分阶段实施顺序

### Phase 0：基线冻结

- 保存源/目标提交号。
- 生成全量核心哈希清单。
- 建立源数据结构盘点。
- 确认源项目继续可独立运行。

### Phase 1：工作台骨架与数据库

- 新增 manifest registry。
- 建立 `APP_DATA_DIR` 和 Electron/Docker 路径注入。
- 新增正式 schema migration、数据库表、索引和 repository。
- 新增 API 空实现和动态侧栏。
- 配置 SQLite WAL。

### Phase 2：只读核心和桥接层

- 复制 vendored 核心。
- 实现 JSONL bridge runner。
- 建立 Legacy Worker 依赖锁、开发 venv 和发布态 `--legacy-worker` 入口。
- 实现哈希校验。
- 完成结构化日志、心跳、取消进程树、缓存/产物目录和错误映射。

### Phase 3：注册工作台

- 接入省流无头注册。
- 接入邮箱素材池。
- 完成自动注册和手动凭证导入。
- 注册成功账号写入目标账号图。

### Phase 4：PIX/UPI 工作台

- 接入 PIX 本地/CDK 引擎。
- 接入 UPI 引擎。
- 完成两种入口模式。
- 完成代理 profile、游标、任务快照和结果表。

### Phase 5：JSON 备份和历史导入

- 实现 outbox、JSONL、快照和恢复脚本。
- 导入 965 个账号、1202 个邮箱素材、79 个 PIX 历史批次和配置。
- 输出导入校验报告。

### Phase 6：切换与清理

- 开启新工作台默认入口。
- 保留旧源项目只读回滚窗口。
- 稳定后归档旧 WebUI 和重复运行脚本，不删除原始数据归档。

## 19. 测试方案

### 19.1 核心冻结测试

- vendored 文件 SHA-256 与基线完全一致。
- 源引擎契约样例在源项目和目标 bridge 中返回同形结果。
- 完整运行前后 vendored 文件列表和哈希一致，目录无新增运行文件。
- Bridge 成功产物先落 result artifact，模拟主进程崩溃后可补录。

### 19.2 后端测试

- profile 保存、重启恢复、默认 profile 唯一性。
- UPI 自动/手动模式读取同一个代理 profile。
- UPI checkout/provider 展开为同一印度池，provider 不重复推进游标。
- 两个并发批次原子 reserve 不重叠；只修改一个池时只重置对应游标。
- 任务创建、取消、失败重试、部分成功。
- 同一 `Idempotency-Key` 只创建一个运行；乱序自动保存被 revision 拒绝。
- pending 任务重启后继续排队，running 标记 interrupted。
- 取消 UPI 后 Bridge、multiprocessing、Chrome 和本地代理进程均退出。
- Electron 更新版本后数据库、Profile、备份和运行产物仍位于相同 `APP_DATA_DIR`。
- SQLite 正常但 JSON 目录暂时不可写时，在线任务仍可完成，outbox 保留待补写事件。
- 从 JSON 快照恢复到空数据库后，数量和指纹一致。
- 快照生成任意阶段中断后，上一份完整快照仍可恢复；旧密钥轮换后可读取旧快照。

### 19.3 前端测试

- 左侧栏动态加载和路由。
- 模式切换、刷新和重启后 Profile 回显一致。
- 自动保存状态反馈。
- AT/Session 解析错误逐条显示。
- 日志 SSE 断线重连状态和轮询兜底可见。
- 页面刷新后恢复活动任务和结构化阶段。
- UPI 主界面仅显示两个代理池，印度池一次输入映射入口和出口。
- 运行中的配置快照保持稳定，编辑 Profile 只影响下一次运行。
- 1000 条运行项下日志和结果滚动保持流畅。
- 运行结果分页、筛选、复制和失败重试。

### 19.4 数据迁移测试

- 干跑数量与源文件一致。
- 重复执行导入时新增数为 0。
- 三字段旧 UPI 配置有序合并、游标迁移和重复导入保持幂等。
- 源快照变化时导入中止；数据库副本通过完整性和外键校验后切换。
- 抽样核对账号凭证、代理配置、历史运行和链接指纹。

## 20. 验收标准

1. 左侧出现注册、PIX、UPI 三个工作台，且模块可通过 registry 扩展。
2. PIX 和 UPI 均支持自动注册后提链、手动 AT/Session 提链。
3. 注册工作台支持自动注册和手动 AT/Session 导入。
4. 同一 UPI 代理配置在两种模式和程序重启后保持一致。
5. UPI 主界面只有印度通道池和中间促销池；Bridge 固定展开为 checkout=provider=印度池。
6. 用户无需阅读原始日志即可识别当前阶段、活动账号、成功/失败、当前尝试和耗时。
7. 手动模式从粘贴、解析到启动可在首屏完成；停止和重试按钮滚动后仍可见。
8. 在线列表和任务运行不读取旧大 JSON 文件。
9. 数据库更新后能异步生成同一时点、可校验、可恢复的 JSON 快照。
10. Electron 更新或程序重启后数据库、代理配置和活动任务恢复规则正确。
11. 源提链/注册核心文件哈希保持一致，vendored 目录无运行产物。
12. 历史数据导入可干跑、可重复执行、可审计，并有整库回滚点。
13. 任一工作台任务可实时查看结构化进度、日志、取消和重试失败项。
14. 目标项目原有注册、账号、支付和设置页面回归测试通过。

## 21. 回滚方案

- 新工作台由 `WORKBENCH_V2_ENABLED` 功能开关控制。
- 首次正式导入前备份目标 SQLite 和 JSON 快照。
- 源项目目录保持原样，不在迁移过程中移动或覆盖。
- 失败时关闭新工作台开关，目标项目原功能继续运行。
- 首轮导入在数据库副本执行，失败时继续使用切换前整库；`migration_batch_id` 用于审计和幂等。
- 在线更新已有记录时保存加密 before-image，回滚前校验记录 revision，防止覆盖用户后续修改。

## 22. 已确定的实施默认项

- 第一版继续使用 SQLite，不额外引入 PostgreSQL。
- 使用现有 `TaskRuntime` 和 SSE，不再建立第二套任务系统。
- 源核心以 vendored 子进程方式运行，不与目标 `core` 包混合 import。
- 默认开启无头、省流和静态缓存。
- 不把源 `.env`、真实账号 JSON、日志、浏览器目录和运行产物提交到 Git。
- JSON 是灾备，不是运行时查询源。
- 代理配置归属工作台 profile，与入口模式解耦。
- UPI 只维护印度通道池和中间促销池两个逻辑池、两个活跃游标。
- 工作台使用宽屏双列运行中心，结构化阶段优先于原始日志。
- `APP_DATA_DIR` 是所有持久数据和运行产物的唯一根目录。

## 23. 下一步实施起点

按以下顺序开始代码迁移风险最低：

1. 新增数据库表、WAL 配置和 workbench registry。
2. 完成动态左侧“工作台”导航和三个空页面。
3. 建立 vendored 核心与 bridge 契约测试。
4. 先接省流注册，再接 PIX，最后接 UPI。
5. 完成代理持久化后再进行历史数据导入。
