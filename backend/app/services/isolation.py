"""隔离复查领域服务：批量确认隔离、单件确认与重试租约共用同一份已生效决定。

业务对象都落在 ``store`` 中，服务重启后仍可凭原批号 / 原回执 / 原申请号续办：

* ``isolation_batch``          隔离批次收件记录，持有收件回执；
* ``isolation_batch_item``     批次逐条办理结果，只追加不覆盖，首次未办记录永久保留；
* ``isolation_confirmation``   单件确认隔离，答复未回时为「已提交」，落账后为「已落账」；
* ``isolation_decision``       每个任务唯一一份生效决定，批次结果与重试入口共用；
* ``isolation_retry_todo``     重试待办，隔离状态由批次办理结果同步；
* ``isolation_retry_request``  重试申请，正式拒绝即办结，待核保留原申请。

时序：提交批次只完成收件并签发回执，逐条办理结果由恢复办理（凭原回执）落定。
这样单件确认在批次收件之后单独提交时，不会与已抢先公布的决定冲突。
决定一旦生效即唯一：重试入口只读它，已确认隔离时明确拒绝、不发放租约，
结果未定时答「待核」并保留原申请，绝不写成已确认隔离。
"""
from __future__ import annotations

import re
import time
from typing import Any
from uuid import uuid4

from app.services import service_for
from app.store import store

BATCH = "isolation_batch"
BATCH_ITEM = "isolation_batch_item"
CONFIRMATION = "isolation_confirmation"
DECISION = "isolation_decision"
RETRY_TODO = "isolation_retry_todo"
RETRY_REQUEST = "isolation_retry_request"

CONFIRMED = "已确认隔离"
RELEASED = "已释放"
HANDLED = "已由别人办理"
REAUTH = "需重新授权"
PENDING = "待核对"
UNPROCESSED = "未办"

SOURCE_SINGLE = "单件确认"
SOURCE_BATCH = "批量办理"

RETRY_REJECTED = "已拒绝"
RETRY_PENDING = "待核"
RETRY_ALLOWED = "可重试"

# 单件确认状态
CONF_SUBMITTED = "已提交"      # 答复未回
CONF_POSTED = "已落账"         # 核实实际落账
CONF_DECIDED = "已作决定"      # 单件入口先正式记下决定，答复仍未回

BATCH_RECEIVED = "已收件"
BATCH_PENDING = "待核对"
BATCH_DONE = "已定案"


class IsolationError(Exception):
    """带 HTTP 语义的业务冲突。"""

    def __init__(self, message: str, status_code: int = 409):
        super().__init__(message)
        self.message = message
        self.status_code = status_code


def _now() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def _new_ref(prefix: str) -> str:
    return f"{prefix}-{uuid4().hex[:10].upper()}"


def _rows(module: str) -> list[dict[str, Any]]:
    return store.rows(module)


def _append(module: str, row: dict[str, Any]) -> dict[str, Any]:
    with store.edit(module):
        rows = store.rows(module)
        entry = {"id": max((int(r.get("id", 0)) for r in rows), default=0) + 1}
        entry.update(row)
        rows.append(entry)
    return entry


def _update(module: str, predicate, **changes) -> list[dict[str, Any]]:
    touched: list[dict[str, Any]] = []
    with store.edit(module):
        for row in store.rows(module):
            if predicate(row):
                row.update(changes)
                touched.append(row)
    return touched


def _latest(rows: list[dict[str, Any]]) -> dict[str, Any] | None:
    return max(rows, key=lambda row: int(row.get("id", 0))) if rows else None


# ---------------------------------------------------------------------------
# 基础查询
# ---------------------------------------------------------------------------

def get_batch(batch_ref: str) -> dict[str, Any] | None:
    return next((b for b in _rows(BATCH) if str(b.get("批次编号")) == batch_ref), None)


def _require_batch(batch_ref: str) -> dict[str, Any]:
    batch = get_batch(batch_ref)
    if batch is None:
        raise IsolationError(f"隔离批次 {batch_ref} 不存在", 404)
    return batch


def _batch_tasks(batch: dict[str, Any]) -> list[str]:
    return [t for t in str(batch.get("任务列表", "")).split(",") if t]


def _check_receipt(batch: dict[str, Any], receipt: str | None) -> None:
    if not receipt or receipt != batch.get("收件回执"):
        raise IsolationError("原回执不符，无法恢复该批次的办理结果", 409)


def get_confirmation(confirmation_ref: str) -> dict[str, Any] | None:
    return next(
        (c for c in _rows(CONFIRMATION) if str(c.get("确认编号")) == confirmation_ref),
        None,
    )


def latest_confirmation(task: str, batch_ref: str | None = None) -> dict[str, Any] | None:
    return _latest(
        [
            c for c in _rows(CONFIRMATION)
            if str(c.get("任务编号")) == str(task)
            and (batch_ref is None or str(c.get("原批号")) == str(batch_ref))
        ]
    )


def effective_decision(task: str) -> dict[str, Any] | None:
    """每个任务最多一份生效决定；批次结果和重试入口都只读这一份。"""
    return next(
        (
            d for d in _rows(DECISION)
            if str(d.get("任务编号")) == str(task) and d.get("是否生效")
        ),
        None,
    )


def decisions_for(task: str) -> list[dict[str, Any]]:
    return [d for d in _rows(DECISION) if str(d.get("任务编号")) == str(task)]


def _quarantine_rows(task: str) -> list[dict[str, Any]]:
    return [q for q in _rows("quarantine") if str(q.get("任务编号")) == str(task)]


def _handover_for(task: str) -> dict[str, Any] | None:
    match = None
    for row in _rows("handover"):
        if row.get("status") != "已确认":
            continue
        tasks = [t for t in re.split(r"[,，、;；\s]+", str(row.get("未完成任务", ""))) if t]
        if task in tasks:
            match = row
    return match


def _authority_issue(task: str, operator: str) -> str | None:
    handover = _handover_for(task)
    if handover is None:
        return None
    successor = str(handover.get("接班人员", ""))
    if operator == successor:
        return None
    if operator == str(handover.get("交出人员", "")):
        return f"任务 {task} 已移交给 {successor}，旧经办权限不能继续办理，需重新授权"
    return f"任务 {task} 已移交，仅 {successor} 可办理，其他经办人需重新授权"


def _require_authority(task: str, operator: str) -> None:
    issue = _authority_issue(task, operator)
    if issue:
        raise IsolationError(issue, 403)


# ---------------------------------------------------------------------------
# 批次收件与逐条办理
# ---------------------------------------------------------------------------

def submit_batch(
    *,
    operator: str,
    authorization: str,
    tasks: list[str],
    batch_ref: str | None = None,
    note: str | None = None,
) -> dict[str, Any]:
    """值班员多选一组隔离任务，一次提交：签发收件回执，逐条等待办理结果。"""
    operator = operator.strip()
    authorization = authorization.strip()
    if not operator or not authorization:
        raise IsolationError("批次经办人和授权凭证不能为空", 422)
    ordered: list[str] = []
    for task in tasks:
        task = str(task).strip()
        if task and task not in ordered:
            ordered.append(task)
    if not ordered:
        raise IsolationError("至少选择一个隔离任务", 422)

    if batch_ref:
        existing = get_batch(batch_ref)
        if existing:
            return _batch_view(existing, receipt=existing.get("收件回执"))

    batch_ref = batch_ref or _new_ref("QB")
    receipt = uuid4().hex
    batch = _append(
        BATCH,
        {
            "批次编号": batch_ref,
            "经办人": operator,
            "授权凭证": authorization,
            "任务列表": ",".join(ordered),
            "提交时刻": _now(),
            "收件回执": receipt,
            "状态": BATCH_RECEIVED,
            "备注": note or "",
        },
    )
    # 一次提交只做收件：签发回执，逐条先记「未办」并同步重试待办。
    # 逐条办理结果由凭原回执的恢复办理核对后落定，避免抢先公布决定
    # 与随后才到的单件确认冲突。
    for task in ordered:
        _record_item(
            batch_ref, task, UNPROCESSED,
            "批次已收件，尚未办理", operator, decision_ref="",
        )
        _sync_todo(task, batch_ref, operator)
    _refresh_batch_status(batch_ref)
    return _batch_view(get_batch(batch["批次编号"]), receipt=receipt)


def recover_batch(
    batch_ref: str, receipt: str, operator: str | None = None
) -> dict[str, Any]:
    """批量答复中断后凭原回执恢复办理：逐条核对，首次未办记录保持不变。"""
    batch = _require_batch(batch_ref)
    _check_receipt(batch, receipt)
    operator = operator or str(batch.get("经办人"))
    for task in _batch_tasks(batch):
        _process_task(batch, task, operator)
    _refresh_batch_status(batch_ref)
    return _batch_view(get_batch(batch_ref), receipt=receipt)


def verify_task(
    batch_ref: str, task: str, receipt: str, operator: str
) -> dict[str, Any]:
    """批量办理入口按原批号 + 原回执核实单笔任务的实际落账情况。"""
    batch = _require_batch(batch_ref)
    _check_receipt(batch, receipt)
    if task not in _batch_tasks(batch):
        raise IsolationError(f"任务 {task} 不属于原批号 {batch_ref}", 404)
    _process_task(batch, task, operator)
    _refresh_batch_status(batch_ref)
    return _batch_view(get_batch(batch_ref), receipt=receipt)


def _process_task(batch: dict[str, Any], task: str, operator: str) -> None:
    """核对单笔任务并记办理结果；只有核实通过的才记「已确认隔离」。"""
    batch_ref = str(batch.get("批次编号"))
    authorization = str(batch.get("授权凭证", ""))

    decision = effective_decision(task)
    if decision is not None:
        # 两处共用同一份已生效决定，批次结果不重新判定、更不覆盖。
        _record_item(
            batch_ref, task, decision.get("决定结论", CONFIRMED),
            f"采用已生效决定 {decision.get('决定编号')}（来源：{decision.get('来源')}）",
            operator, decision_ref=str(decision.get("决定编号")),
        )
        _sync_todo(task, batch_ref, operator)
        return

    issue = _authority_issue(task, operator)
    if issue:
        _record_item(batch_ref, task, REAUTH, issue, operator, decision_ref="")
        _sync_todo(task, batch_ref, operator)
        return

    quarantines = _quarantine_rows(task)
    latest = _latest(quarantines)
    if latest is None:
        _record_item(
            batch_ref, task, HANDLED, "任务已不在隔离队列，无需本批确认",
            operator, decision_ref="",
        )
        _sync_todo(task, batch_ref, operator)
        return
    if latest.get("status") == "已撤回":
        _record_item(
            batch_ref, task, HANDLED,
            f"已由{latest.get('负责人') or '其他值班员'}单独释放，整组确认不得覆盖",
            operator, decision_ref="",
        )
        _sync_todo(task, batch_ref, operator)
        return
    if latest.get("status") != "已确认":
        _record_item(
            batch_ref, task, HANDLED,
            f"隔离记录当前状态为「{latest.get('status')}」，已由别人办理",
            operator, decision_ref="",
        )
        _sync_todo(task, batch_ref, operator)
        return

    confirmation = latest_confirmation(task, batch_ref)
    if confirmation is not None and confirmation.get("状态") == CONF_SUBMITTED:
        _record_item(
            batch_ref, task, PENDING,
            "单件确认答复未回，与批量收件冲突；可凭原批号追查单件确认是否落账",
            operator, decision_ref="",
        )
        _sync_todo(task, batch_ref, operator)
        return

    decision = _publish(
        task=task,
        batch_ref=batch_ref,
        source=SOURCE_SINGLE if confirmation is not None else SOURCE_BATCH,
        operator=operator,
        authorization=authorization,
        outcome=CONFIRMED,
        note=f"批次 {batch_ref} 逐条核实后公布决定",
    )
    _record_item(
        batch_ref, task, CONFIRMED,
        f"批次确认隔离，采用决定 {decision.get('决定编号')}",
        operator, decision_ref=str(decision.get("决定编号")),
    )
    _sync_todo(task, batch_ref, operator)


def _record_item(
    batch_ref: str,
    task: str,
    result: str,
    note: str,
    operator: str,
    *,
    decision_ref: str,
) -> dict[str, Any] | None:
    latest = _latest_item(batch_ref, task)
    if (
        latest is not None
        and latest.get("办理结果") == result
        and str(latest.get("决定编号", "")) == decision_ref
    ):
        return latest
    return _append(
        BATCH_ITEM,
        {
            "批次编号": batch_ref,
            "任务编号": task,
            "原批号": batch_ref,
            "是否首次": latest is None,
            "办理结果": result,
            "说明": note,
            "决定编号": decision_ref,
            "记录时刻": _now(),
            "经办人": operator,
        },
    )


def _latest_item(batch_ref: str, task: str) -> dict[str, Any] | None:
    return _latest(
        [
            i for i in _rows(BATCH_ITEM)
            if str(i.get("批次编号")) == str(batch_ref)
            and str(i.get("任务编号")) == str(task)
        ]
    )


def _item_history(batch_ref: str, task: str) -> list[dict[str, Any]]:
    return [
        i for i in _rows(BATCH_ITEM)
        if str(i.get("批次编号")) == str(batch_ref)
        and str(i.get("任务编号")) == str(task)
    ]


def _refresh_batch_status(batch_ref: str) -> None:
    batch = get_batch(batch_ref)
    if batch is None:
        return
    results = [
        (_latest_item(batch_ref, task) or {}).get("办理结果")
        for task in _batch_tasks(batch)
    ]
    if all(result in (None, UNPROCESSED) for result in results):
        status = BATCH_RECEIVED
    elif any(result in (PENDING, UNPROCESSED) for result in results):
        status = BATCH_PENDING
    else:
        status = BATCH_DONE
    if batch.get("状态") != status:
        _update(BATCH, lambda row: row.get("id") == batch.get("id"), 状态=status)


def _batch_view(batch: dict[str, Any], receipt: str | None) -> dict[str, Any]:
    batch_ref = str(batch.get("批次编号"))
    items = []
    for task in _batch_tasks(batch):
        latest = _latest_item(batch_ref, task)
        items.append(
            {
                "任务编号": task,
                "办理结果": (latest or {}).get("办理结果"),
                "说明": (latest or {}).get("说明"),
                "决定编号": (latest or {}).get("决定编号", ""),
                "首次记录": next(
                    (h for h in _item_history(batch_ref, task) if h.get("是否首次")),
                    None,
                ),
                "历史": _item_history(batch_ref, task),
                "单件确认": latest_confirmation(task, batch_ref),
                "生效决定": effective_decision(task),
                "重试待办": next(
                    (
                        t for t in _rows(RETRY_TODO)
                        if str(t.get("任务编号")) == str(task)
                        and str(t.get("原批号")) == batch_ref
                    ),
                    None,
                ),
            }
        )
    return {
        "batch": get_batch(batch_ref),
        "receipt": receipt,
        "items": items,
        "todos": [
            t for t in _rows(RETRY_TODO) if str(t.get("原批号")) == batch_ref
        ],
    }


# ---------------------------------------------------------------------------
# 单件确认
# ---------------------------------------------------------------------------

def submit_confirmation(
    *,
    task: str,
    batch_ref: str,
    operator: str,
    authorization: str,
    note: str | None = None,
) -> dict[str, Any]:
    """单独提交确认隔离；答复未回时只能记为「已提交」，不能当成生效决定。"""
    task = str(task).strip()
    batch = _require_batch(batch_ref)
    if task not in _batch_tasks(batch):
        raise IsolationError(f"任务 {task} 不属于原批号 {batch_ref}，不能用该批号追查", 409)
    if not operator.strip() or not authorization.strip():
        raise IsolationError("单件确认的经办人和授权凭证不能为空", 422)
    _require_authority(task, operator)
    existing = latest_confirmation(task, batch_ref)
    if existing is not None:
        return existing
    decision = effective_decision(task)
    if decision is not None:
        raise IsolationError(
            f"任务 {task} 已有生效决定 {decision.get('决定编号')}，不能再提交单件确认", 409
        )
    latest = _latest(_quarantine_rows(task))
    if latest is None or latest.get("status") != "已确认":
        raise IsolationError(f"任务 {task} 不在已确认隔离队列中", 409)
    return _append(
        CONFIRMATION,
        {
            "确认编号": _new_ref("CONF"),
            "任务编号": task,
            "原批号": batch_ref,
            "提交人": operator,
            "提交时刻": _now(),
            "落账时刻": "",
            "状态": CONF_SUBMITTED,
            "附注": note or "答复尚未返回",
        },
    )


def settle_confirmation(
    confirmation_ref: str,
    *,
    operator: str,
    authorization: str,
    reply: str | None = None,
) -> dict[str, Any]:
    """核实单件确认实际落账（收到答复）；批量入口公布最终决定前必须走这一步。"""
    confirmation = get_confirmation(confirmation_ref)
    if confirmation is None:
        raise IsolationError(f"单件确认 {confirmation_ref} 不存在", 404)
    if not authorization.strip():
        raise IsolationError("核实单件确认落账需要授权凭证", 422)
    _require_authority(str(confirmation.get("任务编号")), operator)
    if confirmation.get("状态") in (CONF_POSTED, CONF_DECIDED):
        return confirmation
    _update(
        CONFIRMATION,
        lambda row: row.get("id") == confirmation.get("id"),
        状态=CONF_POSTED,
        落账时刻=_now(),
        附注=reply or "单件确认答复已实际落账",
    )
    return get_confirmation(confirmation_ref)


# ---------------------------------------------------------------------------
# 生效决定
# ---------------------------------------------------------------------------

def _publish(
    *,
    task: str,
    batch_ref: str,
    source: str,
    operator: str,
    authorization: str,
    outcome: str,
    note: str | None = None,
    supervisor_authorization: str | None = None,
) -> dict[str, Any]:
    decision = effective_decision(task)
    if decision is not None:
        if decision.get("决定结论") == outcome:
            return decision
        raise IsolationError(
            f"任务 {task} 已有生效决定 {decision.get('决定编号')}，不得覆盖", 409
        )

    confirmation = latest_confirmation(task, batch_ref)
    if source == SOURCE_SINGLE:
        if confirmation is None:
            raise IsolationError(f"任务 {task} 没有单件确认记录，不能以单件入口发布", 409)
        if confirmation.get("状态") == CONF_SUBMITTED:
            # 主管允许由收到单件确认的入口先正式记下隔离决定（答复仍未回），
            # 这样重试入口能立即给出明确拒绝；必须有主管的单独授权。
            if not supervisor_authorization:
                raise IsolationError(
                    f"任务 {task} 的单件确认答复未回，需主管授权才能先记决定", 403
                )
        elif confirmation.get("状态") not in (CONF_POSTED, CONF_DECIDED):
            raise IsolationError(f"任务 {task} 的单件确认状态异常，不能发布决定", 409)
    elif confirmation is not None and confirmation.get("状态") != CONF_POSTED:
        # 批量入口不得凭未落账的答复公布决定，只能继续答待核。
        raise IsolationError(
            f"任务 {task} 的单件确认尚未实际落账，批量入口只能答待核", 409
        )

    basis = note or ""
    if source == SOURCE_SINGLE and confirmation.get("状态") == CONF_SUBMITTED:
        basis = (basis + "；单件确认答复未回，由收到单件确认的入口先正式记下决定").strip("；")
        _update(
            CONFIRMATION,
            lambda row: row.get("id") == confirmation.get("id"),
            状态=CONF_DECIDED,
            附注="单件入口已先正式记下隔离决定，答复仍未回",
        )
    decision = _append(
        DECISION,
        {
            "决定编号": _new_ref("DEC"),
            "任务编号": task,
            "原批号": batch_ref,
            "来源": source,
            "决定结论": outcome,
            "发布人": operator,
            "授权凭证": authorization,
            "主管授权": supervisor_authorization or "",
            "发布时间": _now(),
            "是否生效": True,
            "说明": basis,
            "status": "已生效",
            "pending": False,
            "abnormal": outcome == CONFIRMED,
        },
    )
    _sync_pending_retries(task, decision)
    _update(
        RETRY_TODO,
        lambda row: str(row.get("任务编号")) == str(task),
        隔离状态=outcome,
        决定编号=decision.get("决定编号"),
        更新时间=_now(),
    )
    return decision


def publish_decision(
    *,
    task: str,
    batch_ref: str,
    source: str,
    operator: str,
    authorization: str,
    outcome: str = CONFIRMED,
    note: str | None = None,
    supervisor_authorization: str | None = None,
) -> dict[str, Any]:
    task = str(task).strip()
    batch = _require_batch(batch_ref)
    if task not in _batch_tasks(batch):
        raise IsolationError(f"任务 {task} 不属于原批号 {batch_ref}", 409)
    if not operator.strip() or not authorization.strip():
        raise IsolationError("发布决定需要经办人和授权凭证", 422)
    _require_authority(task, operator)
    aliases = {"single": SOURCE_SINGLE, "batch": SOURCE_BATCH}
    source = aliases.get(source, source)
    if source not in (SOURCE_SINGLE, SOURCE_BATCH):
        raise IsolationError("决定来源只能为单件确认或批量办理", 422)
    if outcome not in (CONFIRMED, RELEASED):
        raise IsolationError("决定结论只能为已确认隔离或已释放", 422)

    decision = _publish(
        task=task,
        batch_ref=batch_ref,
        source=source,
        operator=operator,
        authorization=authorization,
        outcome=outcome,
        note=note,
        supervisor_authorization=supervisor_authorization,
    )
    latest = _latest_item(batch_ref, task)
    if latest is None or latest.get("决定编号") != decision.get("决定编号"):
        _record_item(
            batch_ref, task, outcome,
            f"采用生效决定 {decision.get('决定编号')}（来源：{decision.get('来源')}）",
            operator, decision_ref=str(decision.get("决定编号")),
        )
    _refresh_batch_status(batch_ref)
    _sync_todo(task, batch_ref, operator)
    return decision


def decision_view(task: str) -> dict[str, Any]:
    """单任务视图：生效决定、历史决定、单件确认、原释放记录分别可查。"""
    quarantines = _quarantine_rows(task)
    return {
        "task": task,
        "effective": effective_decision(task),
        "decisions": decisions_for(task),
        "confirmations": [
            c for c in _rows(CONFIRMATION) if str(c.get("任务编号")) == str(task)
        ],
        "quarantine_records": quarantines,
        "released_by_others": [q for q in quarantines if q.get("status") == "已撤回"],
        "retry_todos": [
            t for t in _rows(RETRY_TODO) if str(t.get("任务编号")) == str(task)
        ],
        "retry_requests": retry_requests(task=task),
    }


# ---------------------------------------------------------------------------
# 重试待办与重试申请
# ---------------------------------------------------------------------------

def _isolation_state(task: str, operator: str) -> tuple[str, str | None]:
    decision = effective_decision(task)
    if decision:
        return decision.get("决定结论", CONFIRMED), decision.get("决定编号")
    issue = _authority_issue(task, operator)
    if issue:
        return REAUTH, None
    latest = _latest(_quarantine_rows(task))
    if latest is None or latest.get("status") != "已确认":
        return HANDLED, None
    return PENDING, None


def _sync_todo(task: str, batch_ref: str, operator: str) -> dict[str, Any]:
    """把隔离状态同步到该任务在当前隔离批次下的重试待办。"""
    state, decision_ref = _isolation_state(task, operator)
    existing = next(
        (
            t for t in _rows(RETRY_TODO)
            if str(t.get("任务编号")) == str(task)
            and str(t.get("原批号")) == str(batch_ref)
        ),
        None,
    )
    if existing:
        _update(
            RETRY_TODO,
            lambda row: row.get("id") == existing.get("id"),
            隔离状态=state,
            决定编号=decision_ref or "",
            更新时间=_now(),
        )
        return existing
    return _append(
        RETRY_TODO,
        {
            "待办编号": _new_ref("TODO"),
            "任务编号": task,
            "原批号": batch_ref,
            "经办人": operator,
            "隔离状态": state,
            "重试结论": "未申请",
            "决定编号": decision_ref or "",
            "申请编号": "",
            "更新时间": _now(),
        },
    )


def sync_orphan_quarantine(task: str, quarantine: dict[str, Any]) -> dict[str, Any]:
    """自动隔离（没有隔离批次）的任务同样进入重试待办，状态保持待核对。"""
    existing = next(
        (
            t for t in _rows(RETRY_TODO)
            if str(t.get("任务编号")) == str(task) and str(t.get("原批号", "")) == ""
        ),
        None,
    )
    if existing:
        return existing
    return _append(
        RETRY_TODO,
        {
            "待办编号": _new_ref("TODO"),
            "任务编号": task,
            "原批号": "",
            "经办人": str(quarantine.get("负责人", "system")),
            "隔离状态": PENDING,
            "重试结论": "未申请",
            "决定编号": "",
            "申请编号": "",
            "更新时间": _now(),
        },
    )


def _sync_pending_retries(task: str, decision: dict[str, Any]) -> None:
    """决定生效后，同任务所有待核申请立即得出最终结论，但不发放租约。"""
    status = RETRY_REJECTED if decision.get("决定结论") == CONFIRMED else RETRY_ALLOWED
    if status == RETRY_REJECTED:
        note = f"隔离决定 {decision.get('决定编号')} 已生效，正式拒绝并办结本次重试，不发放租约"
    else:
        note = f"隔离决定 {decision.get('决定编号')} 为已释放，可申请重试租约"
    _update(
        RETRY_REQUEST,
        lambda row: str(row.get("任务编号")) == str(task)
        and row.get("状态") == RETRY_PENDING,
        状态=status,
        结论=status,
        说明=note,
        决定编号=decision.get("决定编号", ""),
        办结=status == RETRY_REJECTED,
        更新时间=_now(),
    )
    _update(
        RETRY_TODO,
        lambda row: str(row.get("任务编号")) == str(task)
        and row.get("重试结论") == RETRY_PENDING,
        重试结论=status,
        决定编号=decision.get("决定编号", ""),
        更新时间=_now(),
    )


def retry_outcome(task: str) -> dict[str, Any]:
    """重试入口唯一判定来源：同一份已生效决定。"""
    decision = effective_decision(task)
    if decision is not None:
        if decision.get("决定结论") == CONFIRMED:
            return {
                "result": RETRY_REJECTED,
                "allows_lease": False,
                "decision": decision,
                "message": (
                    f"任务 {task} 的隔离决定 {decision.get('决定编号')} 已生效，"
                    "正式拒绝本次重试，不发放租约"
                ),
            }
        return {
            "result": RETRY_ALLOWED,
            "allows_lease": True,
            "decision": decision,
            "message": f"任务 {task} 已释放，可发放重试租约",
        }
    quarantines = _quarantine_rows(task)
    if not quarantines:
        raise IsolationError(f"任务 {task} 不在隔离队列中，无需重试判定", 409)
    latest = _latest(quarantines)
    if latest.get("status") == "已撤回":
        return {
            "result": RETRY_ALLOWED,
            "allows_lease": True,
            "decision": None,
            "message": f"任务 {task} 的隔离记录已由他人释放，可发放重试租约",
        }
    return {
        "result": RETRY_PENDING,
        "allows_lease": False,
        "decision": None,
        "message": "隔离批次办理结果尚未定案，重试保留待核；可凭原批号继续查询，不发放租约",
    }


def _find_retry_request(request_ref: str) -> dict[str, Any] | None:
    return next(
        (r for r in _rows(RETRY_REQUEST) if str(r.get("申请编号")) == request_ref),
        None,
    )


def _latest_retry_request(task: str, batch_ref: str | None) -> dict[str, Any] | None:
    return _latest(
        [
            r for r in _rows(RETRY_REQUEST)
            if str(r.get("任务编号")) == str(task)
            and (batch_ref is None or str(r.get("原批号")) == str(batch_ref))
        ]
    )


def request_retry(
    *,
    task: str,
    operator: str,
    batch_ref: str | None = None,
    claim_ref: str | None = None,
) -> dict[str, Any]:
    """重试入口：按同一份已生效决定决定是否发放实际租约。"""
    task = str(task).strip()
    if not operator.strip():
        raise IsolationError("重试申请需要操作人", 422)
    outcome = retry_outcome(task)

    existing = _latest_retry_request(task, batch_ref)
    if existing is not None:
        # 同一任务的原申请继续复用：待核保留原申请，已办结不重复发放租约。
        return _request_view(existing, outcome, reused=True)

    lease = None
    if outcome["allows_lease"]:
        acquired = service_for("claim").acquire_lease(task, operator)
        lease = acquired.get("lease") if acquired.get("ok") else None
    status = outcome["result"]
    request = _append(
        RETRY_REQUEST,
        {
            "申请编号": _new_ref("RR"),
            "任务编号": task,
            "原批号": batch_ref or "",
            "原办件": claim_ref or "",
            "操作人": operator,
            "状态": status,
            "结论": status,
            "说明": outcome["message"],
            "决定编号": (outcome.get("decision") or {}).get("决定编号", ""),
            "租约编号": (lease or {}).get("登记编号", ""),
            "办结": status == RETRY_REJECTED,
            "申请时刻": _now(),
            "更新时间": _now(),
        },
    )
    if batch_ref:
        _sync_todo(task, batch_ref, operator)
    _update(
        RETRY_TODO,
        lambda row: str(row.get("任务编号")) == str(task),
        重试结论=status,
        申请编号=request.get("申请编号"),
        更新时间=_now(),
    )
    return _request_view(request, outcome, reused=False, lease=lease)


def _request_view(
    request: dict[str, Any],
    outcome: dict[str, Any],
    *,
    reused: bool,
    lease: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "request": request,
        "result": outcome["result"],
        "allows_lease": bool(outcome.get("allows_lease")),
        "decision": outcome.get("decision"),
        "message": outcome["message"],
        "reused": reused,
        "lease": lease,
    }


def get_retry_request(request_ref: str) -> dict[str, Any]:
    """凭原申请号查询：正式拒绝已办结，待核保留原申请并随决定落定。"""
    request = _find_retry_request(request_ref)
    if request is None:
        raise IsolationError(f"重试申请 {request_ref} 不存在", 404)
    outcome = retry_outcome(str(request.get("任务编号")))
    if request.get("状态") == RETRY_PENDING and outcome["result"] != RETRY_PENDING:
        _update(
            RETRY_REQUEST,
            lambda row: row.get("id") == request.get("id"),
            状态=outcome["result"],
            结论=outcome["result"],
            说明=outcome["message"],
            决定编号=(outcome.get("decision") or {}).get("决定编号", ""),
            办结=outcome["result"] == RETRY_REJECTED,
            更新时间=_now(),
        )
        request = _find_retry_request(request_ref)
    return _request_view(request, outcome, reused=True)


def retry_requests(
    *, task: str | None = None, batch_ref: str | None = None
) -> list[dict[str, Any]]:
    rows = _rows(RETRY_REQUEST)
    if task:
        rows = [r for r in rows if str(r.get("任务编号")) == str(task)]
    if batch_ref:
        rows = [r for r in rows if str(r.get("原批号")) == str(batch_ref)]
    return rows
