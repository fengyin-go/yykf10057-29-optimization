"""隔离复查端点：批量确认隔离、按原批号追查单件确认、重试入口共用生效决定。

这些固定路径必须在 ``/api/{module}`` 动态资源路由之前注册，否则会被当成模块名。
"""
from __future__ import annotations

from fastapi import APIRouter, Query
from pydantic import BaseModel, Field

from app.schemas import ActionResult
from app.services import isolation

router = APIRouter(prefix="/api/isolation", tags=["隔离复查"])


class BatchPayload(BaseModel):
    operator: str = Field(min_length=1, max_length=100, pattern=r"\S")
    authorization: str = Field(min_length=1, max_length=200, pattern=r"\S")
    tasks: list[str] = Field(min_length=1)
    batch_ref: str | None = None
    note: str | None = None


class RecoverPayload(BaseModel):
    receipt: str = Field(min_length=1, max_length=100)
    operator: str | None = None


class VerifyPayload(BaseModel):
    task: str = Field(min_length=1, max_length=100, pattern=r"\S")
    receipt: str = Field(min_length=1, max_length=100)
    operator: str = Field(min_length=1, max_length=100, pattern=r"\S")


class ConfirmationPayload(BaseModel):
    task: str = Field(min_length=1, max_length=100, pattern=r"\S")
    batch_ref: str = Field(min_length=1, max_length=100, pattern=r"\S")
    operator: str = Field(min_length=1, max_length=100, pattern=r"\S")
    authorization: str = Field(min_length=1, max_length=200, pattern=r"\S")
    note: str | None = None


class SettlePayload(BaseModel):
    operator: str = Field(min_length=1, max_length=100, pattern=r"\S")
    authorization: str = Field(min_length=1, max_length=200, pattern=r"\S")
    reply: str | None = None


class DecisionPayload(BaseModel):
    task: str = Field(min_length=1, max_length=100, pattern=r"\S")
    batch_ref: str = Field(min_length=1, max_length=100, pattern=r"\S")
    source: str = Field(
        min_length=1,
        description="single（收到单件确认的入口）或 batch（批量办理入口）",
    )
    operator: str = Field(min_length=1, max_length=100, pattern=r"\S")
    authorization: str = Field(min_length=1, max_length=200, pattern=r"\S")
    outcome: str = "已确认隔离"
    note: str | None = None
    supervisor_authorization: str | None = Field(
        default=None,
        description="单件确认答复未回、需由单件入口先记决定时，主管的单独授权",
    )


class RetryPayload(BaseModel):
    task: str = Field(min_length=1, max_length=100, pattern=r"\S")
    operator: str = Field(min_length=1, max_length=100, pattern=r"\S")
    batch_ref: str | None = None
    claim_ref: str | None = None


def _run(call) -> ActionResult:
    try:
        entry = call()
    except isolation.IsolationError as error:
        return ActionResult(ok=False, message=error.message, entry={"status": error.status_code})
    return ActionResult(ok=True, message="ok", entry=entry)


@router.post("/batches", response_model=ActionResult)
def submit_batch(payload: BatchPayload) -> ActionResult:
    """值班员多选一组隔离任务，一次提交；返回收件回执与逐条办理结果。"""
    return _run(
        lambda: isolation.submit_batch(
            operator=payload.operator,
            authorization=payload.authorization,
            tasks=payload.tasks,
            batch_ref=payload.batch_ref,
            note=payload.note,
        )
    )


@router.get("/batches/{batch_ref}", response_model=ActionResult)
def get_batch(batch_ref: str, receipt: str | None = Query(default=None)) -> ActionResult:
    """凭原批号（可附原回执）查看批次办理结果与重试待办。"""
    return _run(
        lambda: isolation._batch_view(
            isolation._require_batch(batch_ref), receipt=receipt
        )
    )


@router.post("/batches/{batch_ref}/recover", response_model=ActionResult)
def recover_batch(batch_ref: str, payload: RecoverPayload) -> ActionResult:
    """批量答复中断后凭原回执恢复办理：逐条核对，首次未办记录保留。"""
    return _run(
        lambda: isolation.recover_batch(batch_ref, payload.receipt, payload.operator)
    )


@router.post("/batches/{batch_ref}/verify", response_model=ActionResult)
def verify_task(batch_ref: str, payload: VerifyPayload) -> ActionResult:
    """按原批号 + 原回执核实某一笔任务的实际落账情况并刷新重试待办。"""
    return _run(
        lambda: isolation.verify_task(batch_ref, payload.task, payload.receipt, payload.operator)
    )


@router.post("/confirmations", response_model=ActionResult)
def submit_confirmation(payload: ConfirmationPayload) -> ActionResult:
    """单件提交确认隔离；答复尚未返回时为「已提交」，不能当成已生效决定。"""
    return _run(
        lambda: isolation.submit_confirmation(
            task=payload.task,
            batch_ref=payload.batch_ref,
            operator=payload.operator,
            authorization=payload.authorization,
            note=payload.note,
        )
    )


@router.get("/confirmations/{confirmation_ref}", response_model=ActionResult)
def get_confirmation(confirmation_ref: str) -> ActionResult:
    return _run(
        lambda: isolation.get_confirmation(confirmation_ref)
        or (_ for _ in ()).throw(
            isolation.IsolationError(f"单件确认 {confirmation_ref} 不存在", 404)
        )
    )


@router.post("/confirmations/{confirmation_ref}/settle", response_model=ActionResult)
def settle_confirmation(confirmation_ref: str, payload: SettlePayload) -> ActionResult:
    """收到单件确认的入口记录确认已实际落账；落账后才允许以单件来源发布决定。"""
    return _run(
        lambda: isolation.settle_confirmation(
            confirmation_ref,
            operator=payload.operator,
            authorization=payload.authorization,
            reply=payload.reply,
        )
    )


@router.post("/decisions", response_model=ActionResult)
def publish_decision(payload: DecisionPayload) -> ActionResult:
    """公布生效决定：单件入口先记决定需单件确认或主管授权；批量入口须先核实落账。"""
    return _run(
        lambda: isolation.publish_decision(
            task=payload.task,
            batch_ref=payload.batch_ref,
            source=payload.source,
            operator=payload.operator,
            authorization=payload.authorization,
            outcome=payload.outcome,
            note=payload.note,
            supervisor_authorization=payload.supervisor_authorization,
        )
    )


@router.get("/decisions/{task}", response_model=ActionResult)
def decision_view(task: str) -> ActionResult:
    """按任务查看生效决定、历史决定、单件确认与原始释放记录。"""
    return ActionResult(ok=True, message="ok", entry=isolation.decision_view(task))


@router.post("/retry-requests", response_model=ActionResult)
def request_retry(payload: RetryPayload) -> ActionResult:
    """重试入口：只依据同一份生效决定，决定能否发放实际租约。"""
    return _run(
        lambda: isolation.request_retry(
            task=payload.task,
            operator=payload.operator,
            batch_ref=payload.batch_ref,
            claim_ref=payload.claim_ref,
        )
    )


@router.get("/retry-requests/{request_ref}", response_model=ActionResult)
def get_retry_request(request_ref: str) -> ActionResult:
    """凭原申请号查询：正式拒绝已办结，待核保留原申请直到最终结果。"""
    return _run(lambda: isolation.get_retry_request(request_ref))


@router.get("/todo", response_model=ActionResult)
def retry_todo(
    batch_ref: str | None = Query(default=None),
    task: str | None = Query(default=None),
) -> ActionResult:
    """重试待办：隔离状态由批次办理结果同步而来。"""
    rows = isolation._rows(isolation.RETRY_TODO)
    if batch_ref:
        rows = [r for r in rows if str(r.get("原批号")) == batch_ref]
    if task:
        rows = [r for r in rows if str(r.get("任务编号")) == task]
    return ActionResult(ok=True, message="ok", entry={"items": rows})
