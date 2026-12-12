# 数据校验规则引擎

接收各数据源提交的校验任务，按规则集分配可过期的校验租约，核对校验报告与异常记录。

运行 `make setup` 安装依赖，`make run` 启动服务。OpenAPI 规范位于 `/openapi.json`，交互式接口文档位于 `/docs`。运行 `make test` 检查服务契约。

```sh
curl http://127.0.0.1:8000/api/health
curl -X POST http://127.0.0.1:8000/api/dispatch/jobs -H 'Content-Type: application/json' -d '{"reference":"RADIO-017","message":"发送排期"}'
curl -X POST http://127.0.0.1:8000/api/dispatch/claim -H 'Content-Type: application/json' -d '{"worker":"node-01"}'
curl http://127.0.0.1:8000/api/dispatch/jobs
```

用领取响应中的 `id` 与 `token` 向 `POST /api/dispatch/jobs/{id}/ack` 发送完成回执。租约有效期为 60 秒。重复投递相同编号及内容会返回原记录，编号冲突或租约失效返回 HTTP 409。数据保存在 `backend/runtime/`。`POST /api/intake/{模块}` 按各模块的字段契约登记资料。

## 隔离复查与重试

值班员可以先在 `/api/quarantine` 把任务移入隔离队列，再用隔离复查接口批量确认：

| 接口 | 用途 |
| --- | --- |
| `POST /api/isolation/batches` | 多选一组隔离任务一次提交，返回原批号与收件回执 |
| `POST /api/isolation/batches/{批次编号}/recover` | 批量答复中断后凭原回执恢复办理，逐条记录办理结果 |
| `POST /api/isolation/batches/{批次编号}/verify` | 按原批号 + 回执核实单笔任务是否实际落账 |
| `POST /api/isolation/confirmations` | 单件提交确认隔离；答复未回时状态为 `已提交` |
| `POST /api/isolation/confirmations/{确认编号}/settle` | 核实单件确认答复已实际落账 |
| `POST /api/isolation/decisions` | 公布生效决定：`source=single`（收到单件确认的入口）或 `batch`（批量办理入口） |
| `GET /api/isolation/decisions/{任务编号}` | 查看生效决定、单件确认、原释放记录 |
| `POST /api/isolation/retry-requests` | 重试入口，按同一份生效决定给出 `已拒绝` / `待核` / `可重试` |
| `GET /api/isolation/retry-requests/{申请编号}` | 凭原申请号查询最终结果 |
| `GET /api/isolation/todo` | 重试待办，隔离状态由批次办理结果同步 |

批量办理的每一笔结果分别记为 `已确认隔离`、`已由别人办理` 或 `需重新授权`，首次记录（含 `未办`）永久保留、不被后续结果覆盖。同一个任务最多一份生效决定：`/api/isolation/retry-requests` 与 `/api/pipeline/retry-task` 都只读这一份决定，已确认隔离时明确拒绝且不发放租约；结果未定时答 `待核`，保留原申请、不写成已确认隔离。`已由别人办理`（例如其他值班员已单独释放）不会被整组确认覆盖；已移交任务只有接班人可以继续办理。
