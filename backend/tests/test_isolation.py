"""隔离复查两个恢复分支的验收测试。"""

import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from app.main import app
from app.store import Store, store


class IsolationRecoveryTests(unittest.TestCase):
    def setUp(self):
        temp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(
            patch.dict(os.environ, {"WORKBENCH_DB": str(Path(temp) / "workbench.sqlite3")})
        )
        # 每个用例一份全新的存储：重建单例的路径与模块表。
        fresh = Store()
        store.path, store.active = fresh.path, fresh.active
        self.client = TestClient(app)

    # -- 辅助 ------------------------------------------------------------

    def call(self, method, url, **kwargs):
        response = self.client.request(method, url, **kwargs)
        body = response.json()
        self.assertLess(response.status_code, 500, response.text)
        return body

    def task(self, ref):
        body = self.call("POST", "/api/task", json={"values": {
            "数据集编号": ref, "规则集编号": "1", "提交时间": "2026-12-12",
            "登记编号": ref, "负责人": "甲班",
        }})
        return str(body["entry"]["id"])

    def quarantined(self, ref, owner="甲班"):
        task = self.task(ref)
        entry = self.call("POST", "/api/quarantine", json={"values": {
            "任务编号": task, "隔离原因": "重试超限", "隔离时间": "2026-12-12",
            "登记编号": f"QUAR-{task}",
        }})["entry"]
        self.call("POST", f"/api/quarantine/{entry['id']}/actions",
                  json={"action": "确认隔离"})
        with store.edit("quarantine"):
            for row in store.rows("quarantine"):
                if row["id"] == entry["id"]:
                    row["负责人"] = owner
        return task

    def release(self, task):
        record = self.call("GET", f"/api/isolation/decisions/{task}")[
            "entry"]["quarantine_records"][0]
        self.call("POST", f"/api/quarantine/{record['id']}/actions",
                  json={"action": "撤回记录"})

    def handover(self, task, giver="甲班", successor="丙班"):
        entry = self.call("POST", "/api/handover", json={"values": {
            "交出人员": giver, "接班人员": successor, "未完成任务": task,
            "登记编号": f"HO-{task}",
        }})["entry"]
        self.call("POST", f"/api/handover/{entry['id']}/actions",
                  json={"action": "完成交接"})

    def submit(self, tasks, operator="甲班", authorization="授权-A"):
        return self.call("POST", "/api/isolation/batches", json={
            "operator": operator, "authorization": authorization, "tasks": tasks,
        })["entry"]

    def todo(self, batch_ref):
        rows = self.call("GET", f"/api/isolation/todo?batch_ref={batch_ref}")[
            "entry"]["items"]
        return {row["任务编号"]: row for row in rows}

    def item(self, entry, task):
        return next(i for i in entry["items"] if i["任务编号"] == task)

    def retry(self, task, operator="乙班", batch_ref=None, claim_ref=None):
        return self.call("POST", "/api/isolation/retry-requests", json={
            "task": task, "operator": operator,
            "batch_ref": batch_ref, "claim_ref": claim_ref,
        })["entry"]

    # -- 用例 ------------------------------------------------------------

    def test_single_entry_records_decision_first_and_retry_rejects(self):
        q7 = self.quarantined("Q7")
        batch = self.submit([q7])
        ref = batch["batch"]["批次编号"]
        self.assertFalse(batch["items"][0]["首次记录"] is None)

        confirmation = self.call("POST", "/api/isolation/confirmations", json={
            "task": q7, "batch_ref": ref, "operator": "甲班",
            "authorization": "授权-A",
        })["entry"]
        self.assertEqual(confirmation["状态"], "已提交")

        pending = self.retry(q7, batch_ref=ref, claim_ref="CLAIM-Q7")
        self.assertEqual(pending["result"], "待核")
        self.assertFalse(pending["allows_lease"])
        request_ref = pending["request"]["申请编号"]

        # 主管允许由收到单件确认的入口先正式记下隔离决定（答复仍未回）
        decision = self.call("POST", "/api/isolation/decisions", json={
            "task": q7, "batch_ref": ref, "source": "single",
            "operator": "甲班", "authorization": "授权-A",
            "supervisor_authorization": "主管批准-1",
        })["entry"]
        self.assertEqual(decision["决定结论"], "已确认隔离")
        self.assertEqual(decision["主管授权"], "主管批准-1")
        revised = self.call(
            "GET", f"/api/isolation/confirmations/{confirmation['确认编号']}"
        )["entry"]
        self.assertEqual(revised["状态"], "已作决定")

        # 重试立即给出明确拒绝，原待核申请一并办结
        rejected = self.retry(q7, batch_ref=ref)
        self.assertEqual(rejected["result"], "已拒绝")
        self.assertFalse(rejected["allows_lease"])
        stored = self.call("GET", f"/api/isolation/retry-requests/{request_ref}")["entry"]
        self.assertEqual(stored["result"], "已拒绝")
        self.assertTrue(stored["request"]["办结"])
        self.assertEqual(self.todo(ref)[q7]["隔离状态"], "已确认隔离")

        pipeline = self.call("POST", f"/api/pipeline/retry-task?task_id={q7}")
        self.assertFalse(pipeline["ok"])
        self.assertIsNone(pipeline["entry"]["lease"])

    def test_single_entry_without_supervisor_authorization_stays_pending(self):
        q7 = self.quarantined("Q7")
        batch = self.submit([q7])
        ref = batch["batch"]["批次编号"]
        self.call("POST", "/api/isolation/confirmations", json={
            "task": q7, "batch_ref": ref, "operator": "甲班",
            "authorization": "授权-A",
        })
        # 没有主管授权的单件入口不能把未落账的确认写成生效决定
        refused = self.call("POST", "/api/isolation/decisions", json={
            "task": q7, "batch_ref": ref, "source": "single",
            "operator": "甲班", "authorization": "授权-A",
        })
        self.assertFalse(refused["ok"])
        self.assertEqual(refused["entry"]["status"], 403)
        self.assertIn("需主管授权", refused["message"])
        self.assertEqual(self.todo(ref)[q7]["隔离状态"], "待核对")

    def test_batch_entry_needs_posted_confirmation_and_keeps_pending(self):
        q7 = self.quarantined("Q7")
        batch = self.submit([q7])
        ref = batch["batch"]["批次编号"]
        confirmation = self.call("POST", "/api/isolation/confirmations", json={
            "task": q7, "batch_ref": ref, "operator": "甲班",
            "authorization": "授权-A",
        })["entry"]

        blocked = self.call("POST", "/api/isolation/decisions", json={
            "task": q7, "batch_ref": ref, "source": "batch",
            "operator": "甲班", "authorization": "授权-A",
        })
        self.assertFalse(blocked["ok"])
        self.assertIn("只能答待核", blocked["message"])
        self.assertEqual(self.todo(ref)[q7]["隔离状态"], "待核对")

        pending = self.retry(q7, batch_ref=ref)
        self.assertEqual(pending["result"], "待核")
        request_ref = pending["request"]["申请编号"]

        self.call(
            "POST", f"/api/isolation/confirmations/{confirmation['确认编号']}/settle",
            json={"operator": "甲班", "authorization": "授权-A"},
        )
        recovered = self.call("POST", f"/api/isolation/batches/{ref}/recover", json={
            "receipt": batch["receipt"], "operator": "甲班",
        })["entry"]
        self.assertEqual(self.item(recovered, q7)["办理结果"], "已确认隔离")
        self.assertEqual(self.item(recovered, q7)["首次记录"]["办理结果"], "未办")

        self.assertEqual(self.retry(q7, batch_ref=ref)["result"], "已拒绝")
        stored = self.call("GET", f"/api/isolation/retry-requests/{request_ref}")["entry"]
        self.assertEqual(stored["result"], "已拒绝")
        self.assertEqual(stored["request"]["申请编号"], request_ref)

    def test_group_confirm_skips_released_and_handed_over_tasks(self):
        q7 = self.quarantined("Q7")
        q8 = self.quarantined("Q8")
        q9 = self.quarantined("Q9")
        self.release(q8)          # 另一值班员已单独释放
        self.handover(q9)         # Q9 已移交

        batch = self.submit([q7, q8, q9])
        ref = batch["batch"]["批次编号"]
        recovered = self.call("POST", f"/api/isolation/batches/{ref}/recover", json={
            "receipt": batch["receipt"], "operator": "甲班",
        })["entry"]
        self.assertEqual(self.item(recovered, q7)["办理结果"], "已确认隔离")
        self.assertEqual(self.item(recovered, q8)["办理结果"], "已由别人办理")
        self.assertEqual(self.item(recovered, q9)["办理结果"], "需重新授权")
        for task in (q7, q8, q9):
            self.assertEqual(self.item(recovered, task)["首次记录"]["办理结果"], "未办")

        # 旧经办权限不能继续办理 Q9
        denied = self.call("POST", "/api/isolation/decisions", json={
            "task": q9, "batch_ref": ref, "source": "batch",
            "operator": "甲班", "authorization": "授权-A",
        })
        self.assertFalse(denied["ok"])
        self.assertIn("需重新授权", denied["message"])

        # 新承办人补交批准、单独办 Q9
        decided = self.call("POST", "/api/isolation/decisions", json={
            "task": q9, "batch_ref": ref, "source": "batch",
            "operator": "丙班", "authorization": "授权-B",
        })
        self.assertTrue(decided["ok"])
        self.assertEqual(decided["entry"]["决定结论"], "已确认隔离")

        # Q8 原释放仍能查到，且没有被整组确认覆盖
        q8_view = self.call("GET", f"/api/isolation/decisions/{q8}")["entry"]
        self.assertIsNone(q8_view["effective"])
        self.assertEqual(len(q8_view["released_by_others"]), 1)
        self.assertEqual(self.todo(ref)[q8]["隔离状态"], "已由别人办理")

        # Q9 的新决定可查，原批号仍能追到首次未办记录
        q9_view = self.call("GET", f"/api/isolation/decisions/{q9}")["entry"]
        self.assertEqual(q9_view["effective"]["发布人"], "丙班")
        self.assertEqual(q9_view["effective"]["原批号"], ref)
        later = self.call("GET", f"/api/isolation/batches/{ref}")["entry"]
        history = self.item(later, q9)["历史"]
        self.assertEqual(history[0]["办理结果"], "未办")
        self.assertEqual(history[-1]["办理结果"], "已确认隔离")
        self.assertEqual(history[-1]["决定编号"], q9_view["effective"]["决定编号"])
        self.assertTrue(self.item(later, q9)["首次记录"]["是否首次"])

    def test_batch_recovery_requires_receipt(self):
        q7 = self.quarantined("Q7")
        batch = self.submit([q7])
        ref = batch["batch"]["批次编号"]
        wrong = self.call("POST", f"/api/isolation/batches/{ref}/recover", json={
            "receipt": "not-the-receipt", "operator": "甲班",
        })
        self.assertFalse(wrong["ok"])
        self.assertEqual(wrong["entry"]["status"], 409)

    def test_pending_retry_never_reports_confirmed_isolation(self):
        q7 = self.quarantined("Q7")
        batch = self.submit([q7])
        ref = batch["batch"]["批次编号"]
        pending = self.retry(q7, batch_ref=ref)
        self.assertEqual(pending["result"], "待核")
        self.assertEqual(self.todo(ref)[q7]["隔离状态"], "待核对")
        self.assertNotEqual(self.todo(ref)[q7]["隔离状态"], "已确认隔离")


if __name__ == "__main__":
    unittest.main()
