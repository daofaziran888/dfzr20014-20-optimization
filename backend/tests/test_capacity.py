"""班次剩余运力测试：载量清单、原子占用/释放、跨企业隔离与幂等确认。"""
from __future__ import annotations

import os
import tempfile
from pathlib import Path
import unittest
from unittest.mock import patch

from app.services.capacity import CapacityError, CapacityService

JIA = "甲企业"
YI = "乙企业"
JIA_AM_SLOT = "SLOT-JIA-AM-01"
YI_AM_SLOT = "SLOT-YI-AM-01"


class CapacityTests(unittest.TestCase):
    def setUp(self):
        temp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(
            patch.dict(os.environ, {"WORKBENCH_DB": str(Path(temp) / "capacity.sqlite3")})
        )
        self.svc = CapacityService()

    # ── 可报价载量清单 ──

    def test_ledger_accounts_for_capacity(self):
        for slot in self.svc.list_slots():
            self.assertEqual(
                slot["已占载量"] + slot["可用余量"], slot["车辆容量"]
            )
            self.assertLessEqual(slot["已占载量"], slot["车辆容量"])

    def test_seed_holds_ten_of_eighteen(self):
        slot = self.svc.get_slot(JIA_AM_SLOT)
        self.assertEqual(slot["车辆容量"], 18.0)
        self.assertEqual(slot["已占载量"], 10.0)
        self.assertEqual(slot["可用余量"], 8.0)
        self.assertEqual(
            [holder["报价编号"] for holder in slot["占用明细"]], ["LEG-10"]
        )

    def test_filter_by_shift_and_tons(self):
        rows = self.svc.list_slots(shift="早班", min_tons=9)
        self.assertEqual({row["载量编号"] for row in rows}, {YI_AM_SLOT})
        # 甲企业早班只剩 8 吨，12 吨查询不能命中被占的 18 吨车。
        rows = self.svc.list_slots(carrier=JIA, shift="早班", min_tons=12)
        self.assertEqual(rows, [])

    def test_query_does_not_reserve_tons(self):
        before = self.svc.get_slot(JIA_AM_SLOT)["可用余量"]
        self.svc.list_slots(min_tons=8)
        self.assertEqual(self.svc.get_slot(JIA_AM_SLOT)["可用余量"], before)

    # ── 报价确认占用 ──

    def test_confirm_over_capacity_is_rejected(self):
        with self.assertRaises(CapacityError) as raised:
            self.svc.confirm_quote(
                quote_ref="Q-12", tons=12, slot_code=JIA_AM_SLOT,
                owner="采购员A", shipment="S-12",
            )
        error = raised.exception
        self.assertEqual(error.status_code, 409)
        self.assertEqual(error.extra["available"], 8.0)
        # 拒绝请求不得留下半个占用或改动台账。
        self.assertEqual(self.svc.get_slot(JIA_AM_SLOT)["已占载量"], 10.0)

    def test_confirm_exact_remaining_tons(self):
        result = self.svc.confirm_quote(
            quote_ref="Q-8", tons=8, slot_code=JIA_AM_SLOT, owner="采购员A"
        )
        self.assertEqual(result["状态"], "占用")
        self.assertEqual(result["已占载量"], 18.0)
        self.assertEqual(result["可用余量"], 0.0)
        self.assertEqual(result["承运企业"], JIA)
        self.assertEqual(result["车辆容量"], 18.0)

    def test_other_carrier_capacity_never_covers(self):
        # 乙企业早班确有 12 吨，但甲企业的 12 吨报价不得借用乙车余量。
        with self.assertRaises(CapacityError) as raised:
            self.svc.confirm_quote(
                quote_ref="Q-x", tons=12, carrier=JIA, shift="早班"
            )
        self.assertEqual(raised.exception.status_code, 409)
        yi = self.svc.get_slot(YI_AM_SLOT)
        self.assertEqual(yi["已占载量"], 0.0)

    def test_slot_from_other_carrier_rejected(self):
        with self.assertRaises(CapacityError) as raised:
            self.svc.confirm_quote(
                quote_ref="Q-cross", tons=2, slot_code=YI_AM_SLOT, carrier=JIA
            )
        self.assertEqual(raised.exception.status_code, 409)
        self.assertIn(YI, raised.exception.message)
        self.assertEqual(self.svc.get_slot(YI_AM_SLOT)["已占载量"], 0.0)

    def test_unknown_slot(self):
        with self.assertRaises(CapacityError) as raised:
            self.svc.confirm_quote(quote_ref="Q-404", tons=1, slot_code="NOPE")
        self.assertEqual(raised.exception.status_code, 404)

    def test_confirm_requires_locator(self):
        with self.assertRaises(CapacityError) as raised:
            self.svc.confirm_quote(quote_ref="Q-loc", tons=1)
        self.assertEqual(raised.exception.status_code, 422)

    # ── 幂等 ──

    def test_repeat_confirm_returns_same_result(self):
        first = self.svc.confirm_quote(
            quote_ref="Q-idem", tons=8, slot_code=JIA_AM_SLOT, owner="采购员A"
        )
        second = self.svc.confirm_quote(
            quote_ref="Q-idem", tons=8, slot_code=JIA_AM_SLOT, owner="采购员A"
        )
        self.assertEqual(first["载量结果编号"], second["载量结果编号"])
        self.assertEqual(first["载量编号"], second["载量编号"])
        self.assertEqual(first["申报吨数"], second["申报吨数"])
        self.assertTrue(second["幂等重放"])
        # 重复确认不会二次占用。
        self.assertEqual(self.svc.get_slot(JIA_AM_SLOT)["已占载量"], 18.0)

    def test_repeat_confirm_different_tons_conflicts(self):
        self.svc.confirm_quote(quote_ref="Q-fix", tons=8, slot_code=JIA_AM_SLOT)
        with self.assertRaises(CapacityError) as raised:
            self.svc.confirm_quote(quote_ref="Q-fix", tons=7, slot_code=JIA_AM_SLOT)
        self.assertEqual(raised.exception.status_code, 409)
        self.assertEqual(self.svc.get_slot(JIA_AM_SLOT)["已占载量"], 18.0)

    # ── 撤销回补 ──

    def test_release_restores_queryable_capacity(self):
        self.svc.release_quote("LEG-10")
        slot = self.svc.get_slot(JIA_AM_SLOT)
        self.assertEqual(slot["已占载量"], 0.0)
        self.assertEqual(slot["可用余量"], 18.0)
        # 下一次筛选就能找到真实余量（此前 12 吨查不到甲企业早班）。
        self.assertIn(
            JIA_AM_SLOT,
            {row["载量编号"] for row in self.svc.list_slots(carrier=JIA, shift="早班", min_tons=12)},
        )

    def test_release_is_idempotent(self):
        first = self.svc.release_quote("LEG-10")
        second = self.svc.release_quote("LEG-10")
        self.assertEqual(first["状态"], "已释放")
        self.assertEqual(second["状态"], "已释放")
        self.assertTrue(second["幂等重放"])
        self.assertEqual(self.svc.get_slot(JIA_AM_SLOT)["已占载量"], 0.0)

    def test_released_quote_with_different_terms_conflicts(self):
        self.svc.release_quote("LEG-10")
        with self.assertRaises(CapacityError) as raised:
            self.svc.confirm_quote(quote_ref="LEG-10", tons=12, slot_code=JIA_AM_SLOT)
        self.assertEqual(raised.exception.status_code, 409)

    def test_reconfirm_after_release_with_same_terms_is_replay(self):
        """撤销生效后原样重复确认，只拿回原载量结果里“已释放”的那笔，不重新占量。"""
        self.svc.release_quote("LEG-10")
        replay = self.svc.confirm_quote(
            quote_ref="LEG-10", tons=10, slot_code=JIA_AM_SLOT
        )
        self.assertTrue(replay["幂等重放"])
        self.assertEqual(replay["状态"], "已释放")
        self.assertTrue(replay["已撤销"])
        self.assertEqual(self.svc.get_slot(JIA_AM_SLOT)["已占载量"], 0.0)

    def test_release_unknown_quote(self):
        with self.assertRaises(CapacityError) as raised:
            self.svc.release_quote("NOPE")
        self.assertEqual(raised.exception.status_code, 404)

    # ── 提交受理与调度派车 ──

    def test_accept_then_dispatch_keeps_capacity(self):
        quote = self.svc.confirm_quote(
            quote_ref="Q-flow", tons=8, slot_code=JIA_AM_SLOT
        )
        accepted = self.svc.accept_quote("Q-flow")
        self.assertEqual(accepted["状态"], "已受理")
        self.assertEqual(self.svc.get_slot(JIA_AM_SLOT)["已占载量"], 18.0)
        dispatched = self.svc.dispatch_quote("Q-flow", vehicle="甲A-999")
        self.assertEqual(dispatched["状态"], "已派车")
        self.assertEqual(dispatched["实际车辆"], "甲A-999")
        # 调度分配实际车辆不改变占用界限。
        self.assertEqual(dispatched["申报吨数"], 8.0)
        self.assertEqual(dispatched["车辆容量"], 18.0)
        with self.assertRaises(CapacityError):
            self.svc.release_quote("Q-flow")

    def test_dispatch_requires_acceptance(self):
        self.svc.confirm_quote(quote_ref="Q-early", tons=2, slot_code=JIA_AM_SLOT)
        with self.assertRaises(CapacityError) as raised:
            self.svc.dispatch_quote("Q-early", vehicle="甲A-1")
        self.assertEqual(raised.exception.status_code, 409)

    # ── 并发争用同一班余额 ──

    def test_concurrent_quotes_compete_single_winner(self):
        # 甲早班释放后余 18 吨：先释放 10 吨再提交 9 吨，两请求都盯着同一班余额。
        self.svc.release_quote("LEG-10")
        first = self.svc.confirm_quote(
            quote_ref="Q-a", tons=9, slot_code=JIA_AM_SLOT, owner="采购员A"
        )
        self.assertEqual(first["状态"], "占用")
        # 第二笔 9 吨仍可成功（余 9 吨），但第三笔 1 吨就必须看到已被占用的份额。
        second = self.svc.confirm_quote(
            quote_ref="Q-b", tons=9, slot_code=JIA_AM_SLOT, owner="采购员B"
        )
        self.assertEqual(second["可用余量"], 0.0)
        with self.assertRaises(CapacityError):
            self.svc.confirm_quote(quote_ref="Q-c", tons=1, slot_code=JIA_AM_SLOT)
        holders = self.svc.allocations(slot_code=JIA_AM_SLOT)
        self.assertEqual({h["采购员"] for h in holders}, {"采购员A", "采购员B"})
        self.assertEqual(sum(h["申报吨数"] for h in holders), 18.0)

    def test_holders_identify_occupants(self):
        first = self.svc.confirm_quote(
            quote_ref="Q-12", tons=12, slot_code="SLOT-JIA-NOON-01",
            owner="采购员A", shipment="S-12",
        )
        self.assertEqual(first["状态"], "占用")
        holders = self.svc.allocations(slot_code="SLOT-JIA-NOON-01")
        self.assertEqual(len(holders), 1)
        self.assertEqual(holders[0]["采购员"], "采购员A")
        self.assertEqual(holders[0]["运输单号"], "S-12")
        self.assertEqual(holders[0]["申报吨数"], 12.0)
        # 并发提交 9 吨的另一个采购员也能看到谁先占用。
        second = self.svc.confirm_quote(
            quote_ref="Q-4", tons=4, slot_code="SLOT-JIA-NOON-01",
            owner="采购员B", shipment="S-4",
        )
        holders = self.svc.allocations(slot_code="SLOT-JIA-NOON-01")
        self.assertEqual({h["采购员"] for h in holders}, {"采购员A", "采购员B"})
        self.assertEqual(second["可用余量"], 0.0)


class CapacityScenarioTests(unittest.TestCase):
    """复现题面场景：先查 12 吨，再并发提交释放 10 吨与认领 9 吨。"""

    def setUp(self):
        temp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(
            patch.dict(os.environ, {"WORKBENCH_DB": str(Path(temp) / "scenario.sqlite3")})
        )
        self.svc = CapacityService()

    def test_twelve_then_release_and_nine(self):
        # 1. 采购员查 12 吨车：甲早班 18 吨被暂占 10 吨，余 8 吨，不满足。
        self.assertEqual(self.svc.list_slots(carrier=JIA, shift="早班", min_tons=12), [])
        with self.assertRaises(CapacityError):
            self.svc.confirm_quote(
                quote_ref="S-12", tons=12, slot_code=JIA_AM_SLOT,
                owner="采购员A", shipment="S-12",
            )
        # 2. 撤销生效：10 吨回到甲早班余量，下一次筛选能找回 18 吨。
        self.svc.release_quote("LEG-10")
        found = self.svc.list_slots(carrier=JIA, shift="早班", min_tons=12)
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0]["可用余量"], 18.0)
        # 3. 认领 9 吨，占用同一班余量。
        nine = self.svc.confirm_quote(
            quote_ref="S-9", tons=9, slot_code=JIA_AM_SLOT,
            owner="采购员B", shipment="S-9",
        )
        self.assertEqual(nine["载量编号"], JIA_AM_SLOT)
        self.assertEqual(nine["承运企业"], JIA)
        self.assertEqual(nine["可用余量"], 9.0)
        # 9 吨认领后，另一笔 10 吨不能再提交同一班余额。
        with self.assertRaises(CapacityError) as raised:
            self.svc.confirm_quote(
                quote_ref="S-10", tons=10, carrier=JIA, shift="早班", shipment="S-10"
            )
        self.assertEqual(raised.exception.status_code, 409)
        self.assertIn("没有能接", raised.exception.message)
        # 4. 重复确认 9 吨报价只拿回同一笔载量。
        again = self.svc.confirm_quote(
            quote_ref="S-9", tons=9, slot_code=JIA_AM_SLOT,
            owner="采购员B", shipment="S-9",
        )
        self.assertEqual(again["载量结果编号"], nine["载量结果编号"])
        self.assertTrue(again["幂等重放"])
        self.assertEqual(self.svc.get_slot(JIA_AM_SLOT)["已占载量"], 9.0)

    def test_failed_twelve_quote_leaks_nothing(self):
        with self.assertRaises(CapacityError):
            self.svc.confirm_quote(
                quote_ref="S-12", tons=12, slot_code=JIA_AM_SLOT, owner="采购员A"
            )
        self.assertEqual(self.svc.get_slot(JIA_AM_SLOT)["已占载量"], 10.0)
        self.assertEqual(self.svc.allocations(quote_ref="S-12", include_released=True), [])


if __name__ == "__main__":
    unittest.main()
