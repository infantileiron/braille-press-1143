from unittest import TestCase

from app.domain.contracts import POLICY, QUERY, RECORDS, vendor
from app.domain.engine import evaluate
from app.domain.workflow import apply
from app.errors import Forbidden
from tests.support import CatalogCase, EDITOR, VIEWER


def merge(records, result):
    catalog = {row["id"]: row for row in records}
    catalog.update({row["id"]: row for row in result["changes"]})
    return list(catalog.values())


def sheet(ticket, language="zh", pages=30, deadline=660, **extra):
    return {"ticket": ticket, "language": language, "duplex": True,
            "pages": pages, "deadline": deadline, **extra}


class BatchPlanTests(TestCase):
    def test_batch_plan_protects_single_option_sheet(self):
        records = [
            vendor("VX-1", "c-a", ["zh"], True, 540, 60, 120, .90),
            vendor("VY-1", "c-b", ["zh", "en"], True, 540, 30, 120, .99),
        ]
        sheets = [sheet("PRF-1", deadline=600), sheet("PRF-2", language="en", deadline=600)]
        query = {"language": "zh", "duplex": True, "pages": 30, "minute": 540, "deadline": 600}
        # 逐张选头名会把 PRF-1 推给 VY-1，挤掉只能去 VY-1 的 PRF-2。
        self.assertEqual(evaluate(query, records, POLICY, {})["items"][0]["id"], "VY-1")
        result = apply("plan_batch", {"minute": 540, "sheets": sheets}, records, POLICY, {})["response"]
        self.assertEqual(result["on_time"], 2)
        self.assertEqual(result["unassigned"], [])
        got = {row["ticket"]: row["id"] for row in result["assignments"]}
        self.assertEqual(got, {"PRF-1": "VX-1", "PRF-2": "VY-1"})
        self.assertTrue(all(row["ready"] <= row["deadline"] for row in result["assignments"]))

    def test_plan_maximizes_on_time_without_splitting(self):
        records = [vendor("VX-1", "c-a", ["zh"], True, 540, 45, 120, .95)]
        sheets = [sheet("PRF-1"), sheet("PRF-2")]
        result = apply("plan_batch", {"minute": 540, "sheets": sheets}, records, POLICY, {})["response"]
        self.assertEqual((result["on_time"], result["total"]), (1, 2))
        tickets = [row["ticket"] for row in result["assignments"]]
        tickets += [row["ticket"] for row in result["unassigned"]]
        self.assertEqual(sorted(tickets), ["PRF-1", "PRF-2"])

    def test_replan_keeps_on_time_then_minimizes_switches(self):
        records = [
            vendor("VX-1", "c-a", ["zh"], True, 540, 60, 120, .99),
            vendor("VY-1", "c-b", ["zh"], True, 540, 60, 120, .99),
        ]
        sheets = [sheet("PRF-1"), sheet("PRF-2")]
        first = apply("plan_batch", {"minute": 540, "sheets": sheets}, records, POLICY, {})["response"]
        previous = {row["ticket"]: row["id"] for row in first["assignments"]}
        self.assertEqual(previous, {"PRF-1": "VX-1", "PRF-2": "VY-1"})
        # 重算时按时张数相同就先保原分单，哪怕分散到两家成本更低也不换。
        crowded = {"PRF-1": "VX-1", "PRF-2": "VX-1"}
        again = apply("plan_batch", {"minute": 540, "sheets": sheets, "previous": crowded},
                      records, POLICY, {})["response"]
        self.assertEqual(again["switches"], 0)
        self.assertEqual({row["ticket"]: row["id"] for row in again["assignments"]}, crowded)
        # 别单先锁了 VX-1 的 45 页：先保按时张数，再只换必须换的一家。
        locked = [dict(row, commitments=[{"ticket": "OTHER-9", "language": "zh", "duplex": True,
                                          "pages": 45, "deadline": 660, "start": 540, "ready": 600}])
                  if row["id"] == "VX-1" else row for row in records]
        moved = apply("plan_batch", {"minute": 540, "sheets": sheets, "previous": previous},
                      locked, POLICY, {})["response"]
        self.assertEqual((moved["on_time"], moved["switches"]), (2, 1))
        self.assertEqual({row["ticket"]: row["id"] for row in moved["assignments"]},
                         {"PRF-1": "VY-1", "PRF-2": "VY-1"})

    def test_plan_rejects_malformed_sheets(self):
        with self.assertRaises(ValueError):
            apply("plan_batch", {"minute": 540, "sheets": [{"ticket": "PRF-1"}]}, RECORDS, POLICY, {})
        with self.assertRaises(ValueError):
            apply("plan_batch", {"minute": 540, "sheets": [sheet("PRF-1"), sheet("PRF-1")]}, RECORDS, POLICY, {})
        with self.assertRaises(ValueError):
            apply("plan_batch", {"minute": 540, "sheets": []}, RECORDS, POLICY, {})


class BatchConfirmTests(TestCase):
    def test_confirm_locks_whole_batch_or_nothing(self):
        sheets = [sheet("PRF-21", id="VN-101", deadline=675),
                  sheet("PRF-22", language="en", id="VN-301", deadline=700)]
        result = apply("confirm_batch", {"minute": 540, "batches": [{"batch": "B-1", "sheets": sheets}]},
                       RECORDS, POLICY, {})
        self.assertEqual(result["response"]["status"], "locked")
        self.assertEqual({row["ticket"]: row["ready"] for row in result["response"]["locked"]},
                         {"PRF-21": 572, "PRF-22": 567})
        records = merge(RECORDS, result)
        self.assertEqual(len(next(row for row in records if row["id"] == "VN-101")["commitments"]), 1)
        # 重试同一方案不重复扣页。
        retry = apply("confirm_batch", {"minute": 540, "batches": [{"batch": "B-1", "sheets": sheets}]},
                      records, POLICY, {})
        self.assertEqual(retry["response"]["status"], "locked")
        self.assertEqual(retry["changes"], [])
        self.assertEqual(retry["response"]["locked"], [])
        self.assertEqual(len(retry["response"]["already_locked"]), 2)
        self.assertEqual(len(next(row for row in records if row["id"] == "VN-101")["commitments"]), 1)
        # 第二张放不下时整批一页也不锁。
        late = [sheet("PRF-23", id="VN-102", deadline=700), sheet("PRF-24", id="VN-101", pages=55, deadline=700)]
        denied = apply("confirm_batch", {"minute": 540, "batches": [{"batch": "B-2", "sheets": late}]},
                       records, POLICY, {})
        self.assertEqual(denied["response"]["status"], "not_locked")
        self.assertEqual(denied["changes"], [])
        self.assertEqual(denied["response"]["problems"][0]["reason"], "capacity")

    def test_simultaneous_batches_lock_together_or_not_at_all(self):
        batches = [
            {"batch": "B-1", "sheets": [sheet("PRF-31", id="VN-102", deadline=700)]},
            {"batch": "B-2", "sheets": [sheet("PRF-32", id="VN-102", pages=60, deadline=700)]},
        ]
        denied = apply("confirm_batch", {"minute": 540, "batches": batches}, RECORDS, POLICY, {})
        self.assertEqual(denied["response"]["status"], "not_locked")
        self.assertEqual(denied["changes"], [])
        batches[1]["sheets"][0]["pages"] = 50
        locked = apply("confirm_batch", {"minute": 540, "batches": batches}, RECORDS, POLICY, {})
        self.assertEqual(locked["response"]["status"], "locked")
        self.assertEqual(len(locked["changes"]), 1)
        self.assertEqual(len(locked["changes"][0]["commitments"]), 2)

    def test_confirm_rejects_conflicting_or_unknown_tickets(self):
        saved = apply("commit_proof", {**QUERY, "id": "VN-101", "ticket": "PRF-11"}, RECORDS, POLICY, {})
        records = merge(RECORDS, saved)
        changed = [sheet("PRF-11", id="VN-101", pages=45, deadline=675)]
        with self.assertRaises(ValueError):
            apply("confirm_batch", {"minute": 540, "batches": [{"sheets": changed}]}, records, POLICY, {})
        with self.assertRaises(ValueError):
            apply("confirm_batch", {"minute": 540, "batches": [{"sheets": [sheet("PRF-9", id="VN-999")]}]},
                  RECORDS, POLICY, {})

    def test_locked_pages_reduce_later_recommendations(self):
        locked = apply("confirm_batch", {"minute": 540, "batches": [
            {"sheets": [sheet("PRF-41", id="VN-101", pages=45, deadline=675)]}]}, RECORDS, POLICY, {})
        items = evaluate(QUERY, merge(RECORDS, locked), POLICY, {})["items"]
        self.assertEqual(items[0]["id"], "VN-102")
        self.assertEqual(next(row for row in items if row["id"] == "VN-101")["capacity_pages"], 35)


class BatchServiceTests(CatalogCase):
    def test_plan_confirm_and_retry_flow(self):
        generation = self.seed()
        sheets = [sheet("PRF-51", deadline=675), sheet("PRF-52", language="en", deadline=700)]
        before = self.catalog.search(VIEWER, dict(QUERY))
        self.assertEqual(before["items"][0]["id"], "VN-101")
        plan = self.catalog.edit(VIEWER, "operate",
                                 {"command": "plan_batch",
                                  "payload": {"minute": 540, "sheets": sheets},
                                  "expected_generation": generation}, "plan-1")
        self.assertEqual(plan["response"]["on_time"], 2)
        self.assertEqual((plan["changed"], plan["generation"]), ([], generation))
        owners = {row["ticket"]: row["id"] for row in plan["response"]["assignments"]}
        confirm_body = {"command": "confirm_batch",
                        "payload": {"minute": 540, "batches": [{"batch": "BATCH-1", "sheets": [
                            {**row, "id": owners[row["ticket"]]} for row in sheets]}]},
                        "expected_generation": generation}
        locked = self.edit("operate", confirm_body, "confirm-1", actor=EDITOR)
        self.assertEqual(locked["response"]["status"], "locked")
        self.assertEqual(len(locked["response"]["locked"]), 2)
        self.assertEqual(locked["generation"], generation + 1)
        # 确认超时后用同一键重试同一方案，读回原结果，不重复扣页。
        self.assertEqual(self.edit("operate", confirm_body, "confirm-1", actor=EDITOR), locked)
        # 换新键重试同一方案，领域层识别已锁页数，不再扣页。
        again = self.edit("operate", {**confirm_body, "expected_generation": locked["generation"]},
                          "confirm-2", actor=EDITOR)
        self.assertEqual(again["response"]["status"], "locked")
        self.assertEqual((again["response"]["locked"], again["changed"]), ([], []))
        self.assertEqual(len(again["response"]["already_locked"]), 2)
        self.assertEqual(again["generation"], locked["generation"])
        # 后续推荐扣掉已锁页数。
        after = self.catalog.search(VIEWER, dict(QUERY))
        self.assertEqual(after["items"][0]["id"], "VN-102")
        self.assertEqual(next(row for row in after["items"] if row["id"] == "VN-101")["capacity_pages"], 50)
        with self.assertRaises(Forbidden):
            self.edit("operate", {**confirm_body, "expected_generation": locked["generation"]},
                      "confirm-3", actor=VIEWER)
