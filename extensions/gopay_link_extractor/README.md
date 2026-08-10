# GoPay 提链扩展

该扩展由 `GoPay-提链.zip` 集成而来，提供 AT、印尼代理和泰国代理三项输入的本地确定性提链状态机。

## 接口

- `POST /api/gopay-link-extractor/tasks`：创建内存任务。
- `GET /api/gopay-link-extractor/tasks/{id}`：读取进度与结果。
- `POST /api/gopay-link-extractor/tasks/{id}/cancel`：停止任务。
- `GET /gopay-link-demo/provider/{checkout_id}`：打开本地演示结果页。

## 数据边界

- 原始 AT 和代理仅存在于任务运行内存中，不写入数据库、日志或任务快照。
- 任务结果只返回脱敏代理，例如 `http://***:***@host:port`。
- 当前注入 `LocalFixtureProvider`，不访问外部支付服务；接入其他 Provider 时实现 `ProviderAdapter` 即可复用状态机和页面。

