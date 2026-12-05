"""展教子系统安全不变量测试。

覆盖题面全部展教规则：
- 两趟回柜只认最近一次有效回柜，同号旧回条不能补当前归还的证；
- 复检部件覆盖与窗口内部件级修订（外壳旧验仍有依据）；
- 一体陈列 vs 按部件签装；重组对不上封标/部件边界须实测确认；
- 预约/开箱/收回只走展务入口，口头授权不能登记已展示；
- 唯一透明罩罩上即服务到散场，重叠场次欠办；
- 拿掉真实归还链关键事实后履历与准备单失效，可凭其余来件复办；
- 仅取消场次的授权不能开箱；两班结束可回查回柜与欠办；
- 筹备台与台面台账全程哈希链可验。
"""
from __future__ import annotations

import os
import shutil
import tempfile
import unittest

from drill_dispatch.codec import read_json
from drill_dispatch.exhibit.booth import (
    BoothError,
    VIEW_PROFILE,
    VIEW_SEALED,
    ExhibitService,
)
from drill_dispatch.exhibit.prep import PrepDesk, PrepError
from drill_dispatch.exhibit.provenance import (
    LINER,
    SHELL,
    ProvenanceError,
    ProvenanceReader,
)

RUNTIME = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "runtime",
)


class ExhibitTest(unittest.TestCase):
    def setUp(self) -> None:
        # 展教域只读正式域：复制一份正式台账到临时根，演练/证据目录不复制，
        # 证明展教依据只来自正式回条。
        self.root = tempfile.mkdtemp(prefix="exhibit-test-")
        shutil.copytree(
            os.path.join(RUNTIME, "prod"),
            os.path.join(self.root, "prod"),
        )
        self.reader = ProvenanceReader(self.root)
        self.desk = PrepDesk(self.root, self.reader)
        self.booth = ExhibitService(self.root, self.desk)

    def tearDown(self) -> None:
        shutil.rmtree(self.root, ignore_errors=True)

    def _intake_a(self) -> dict:
        return self.desk.intake_item("ITEM-A")

    def _ready_order(self, order_id: str, mode: str = "by_part",
                     parts: list[str] | None = None) -> dict:
        self._intake_a()
        self.desk.open_prep_order(order_id, "ITEM-A", mode, parts)
        return self.desk.decide_hang(order_id)

    # ---- 实物履历 ---------------------------------------------------
    def test_only_latest_return_is_current_proof(self) -> None:
        cycle = self.reader.item_cycle("ITEM-A")
        self.assertEqual(
            cycle["steps"],
            [("take", 1), ("return", 3), ("take", 4), ("return", 5)],
        )
        self.assertEqual(
            cycle["latest_return_receipt"],
            "prod-vault-main-return-000005",
        )
        # 较早那趟回柜可查但不是当前证；同号旧回条同样不能补。
        self.assertFalse(
            self.reader.is_current_return(
                "ITEM-A", "prod-vault-main-return-000003"
            )
        )
        self.assertTrue(
            self.reader.is_current_return(
                "ITEM-A", "prod-vault-main-return-000005"
            )
        )

    def test_intake_basis_is_latest_return_and_latest_job_check(self) -> None:
        record = self._intake_a()
        self.assertEqual(
            record["current_return_receipt"],
            "prod-vault-main-return-000005",
        )
        self.assertEqual(
            record["check_receipt"], "prod-reinspect-1-check-000003"
        )
        # 较晚作业引用自己的复检回条 check-000003，与较早作业 disjoint。
        self.assertEqual(
            record["check_coverage"]["latest_check_receipt"],
            "prod-reinspect-1-check-000003",
        )
        self.assertIn(
            "prod-reinspect-1-check-000003",
            record["check_coverage"]["check_receipts"],
        )
        self.assertEqual(set(record["part_status"]), {SHELL, LINER})
        # 幂等：重复接手不产生第二张履历回条。
        again = self._intake_a()
        self.assertEqual(again["receipt_id"], record["receipt_id"])
        self.assertEqual(self.desk.state["seq"], 1)

    def test_drill_and_evidence_receipts_cannot_be_cited(self) -> None:
        # 正式域里根本查不到演练回条；引用即拒绝。
        with self.assertRaises(Exception):
            self.reader.receipt("drill-shadow-vault-1-take-000001")
        # 旧领物条号不是柜/复检回条，同样不能作为履历依据。
        with self.assertRaises(ProvenanceError):
            self.reader.receipt("prod-slip-JOB-P1")

    # ---- 复检修订与部件边界 -----------------------------------------
    def test_liner_only_revision_keeps_shell_check_valid(self) -> None:
        self._intake_a()
        view_before = self.desk.item_view("ITEM-A")
        self.desk.register_check_revision(
            "ITEM-A", [LINER], "REV-LINER-1", "窗口内仅里扣复检修订"
        )
        view = self.desk.item_view("ITEM-A")
        self.assertEqual(view["part_status"][LINER]["valid_check"], "REV-LINER-1")
        # 外壳未被修订触及，旧验仍有依据。
        self.assertEqual(
            view["part_status"][SHELL]["valid_check"],
            view_before["part_status"][SHELL]["valid_check"],
        )
        with self.assertRaises(PrepError):
            self.desk.register_check_revision(
                "ITEM-A", ["PART-X"], "REV-X", "越界部件"
            )

    def test_part_boundary_rejects_unknown_parts(self) -> None:
        self._intake_a()
        with self.assertRaises(PrepError):
            self.desk.open_prep_order("PO-BAD", "ITEM-A", "by_part",
                                      ["SHELL", "GHOST"])

    # ---- 准备单与挂出 -----------------------------------------------
    def test_integral_order_requires_all_parts(self) -> None:
        self._intake_a()
        with self.assertRaises(PrepError):
            self.desk.open_prep_order("PO-HALF", "ITEM-A", "integral", [SHELL])
        self.desk.open_prep_order("PO-FULL", "ITEM-A", "integral")
        # 一体陈列不能直接继承部件合格，实测确认当前封标与完整边界后挂出。
        with self.assertRaises(PrepError):
            self.desk.decide_hang("PO-FULL")
        hang = self.desk.decide_hang(
            "PO-FULL", measured_confirmation=True,
            measured_parts=[SHELL, LINER],
        )
        self.assertEqual(hang["decision_basis"], "MEASURED_CONFIRMATION")
        self.assertEqual(
            self.desk.prep_order("PO-FULL")["status"], "READY_TO_HANG"
        )

    def test_by_part_order_can_show_shell_alone(self) -> None:
        self._intake_a()
        self.desk.open_prep_order("PO-SHELL", "ITEM-A", "by_part", [SHELL])
        hang = self.desk.decide_hang("PO-SHELL")
        self.assertEqual(hang["decision_basis"], "INHERITED_PART_CHECKS")

    def test_recombined_assembly_needs_measured_confirmation(self) -> None:
        self._intake_a()
        # 登记封标变化：重组实装对不上本次实际封标。
        self.desk.register_seal_change(
            "ITEM-A", "SEAL-R2", "里扣改动后重新封标"
        )
        self.desk.open_prep_order("PO-RECOMB", "ITEM-A", "integral")
        # 不实测直接继承 -> 拒绝（部件各自合格不能合成整件合格）。
        with self.assertRaises(PrepError):
            self.desk.decide_hang("PO-RECOMB")
        # 用旧封标做实测确认 -> 实测对不上当前封标，同样不通过。
        with self.assertRaises(PrepError):
            self.desk.decide_hang(
                "PO-RECOMB", measured_confirmation=True,
                measured_seal={"seal_id": "ORIGINAL"},
            )
        # 按本次实际封标与完整部件边界实测确认后可挂出。
        hang = self.desk.decide_hang(
            "PO-RECOMB", measured_confirmation=True,
            measured_seal={"seal_id": "SEAL-R2"},
            measured_parts=[SHELL, LINER],
        )
        self.assertEqual(hang["decision_basis"], "MEASURED_CONFIRMATION")

    # ---- 台面规则 ---------------------------------------------------
    def _reserve(self, res_id: str, order_id: str = "PO-1", **over):
        params = dict(
            res_id=res_id, order_id=order_id, visitor="甲",
            slot_start="2026-12-06T09:00:00+00:00",
            slot_end="2026-12-06T10:00:00+00:00",
            view_mode=VIEW_SEALED, requested_parts=[SHELL, LINER],
            needs_cover=False,
        )
        params.update(over)
        return self.booth.reserve(**params)

    def test_legal_plain_order_is_fulfilled(self) -> None:
        self._ready_order("PO-1")
        self._reserve("R-1")
        self.booth.open_session("R-1")
        self.booth.close_session("R-1")
        self.assertEqual(
            self.booth.pending_reservations(), []
        )
        returned = self.booth.returned_items()
        self.assertEqual(len(returned), 1)
        self.assertEqual(returned[0]["item_id"], "ITEM-A")

    def test_reservation_needs_ready_prep_basis(self) -> None:
        self._intake_a()
        self.desk.open_prep_order("PO-NOTREADY", "ITEM-A", "by_part", [SHELL])
        with self.assertRaises(BoothError):
            self._reserve("R-X", order_id="PO-NOTREADY")

    def test_view_parts_cannot_exceed_approved_boundary(self) -> None:
        self._ready_order("PO-1")
        with self.assertRaises(BoothError):
            self._reserve("R-X", requested_parts=[SHELL, LINER, "CORE"])

    def test_verbal_authorization_cannot_register_display(self) -> None:
        self._ready_order("PO-1")
        with self.assertRaises(BoothError):
            self.booth.verbal_claim_display("R-VERBAL")
        # 台面上没有任何场次/回条被登记。
        self.assertEqual(self.booth.actions(), [])

    def test_cancelled_reservation_cannot_open(self) -> None:
        self._ready_order("PO-1")
        self._reserve("R-C")
        self.booth.cancel_reservation("R-C")
        with self.assertRaises(BoothError):
            self.booth.open_session("R-C")
        # 取消场次仍列为欠办之外：CANCELLED 不在 pending。
        self.assertEqual(
            [r["reservation_id"] for r in self.booth.pending_reservations()], []
        )

    def test_single_cover_serves_until_session_end(self) -> None:
        self._ready_order("PO-1")
        # 甲：下午早场，用罩；乙：晚场操作另一件教具也要罩，时段重叠。
        self._reserve(
            "R-A", visitor="甲", needs_cover=True,
            slot_start="2026-12-06T13:00:00+00:00",
            slot_end="2026-12-06T14:00:00+00:00",
        )
        self._reserve(
            "R-B", visitor="乙", needs_cover=True,
            slot_start="2026-12-06T13:30:00+00:00",
            slot_end="2026-12-06T14:30:00+00:00",
            view_mode=VIEW_PROFILE,
        )
        self.booth.open_session("R-A")
        # 罩已罩上，重叠的乙场拿不到罩 -> 欠办，且不能抢罩。
        with self.assertRaises(BoothError):
            self.booth.open_session("R-B")
        # 甲场正在办，不算欠办；只有被罩挡住的乙场欠办。
        pending = {r["reservation_id"] for r in self.booth.pending_reservations()}
        self.assertEqual(pending, {"R-B"})
        # 甲散场前罩不释放；散场后乙场可办。
        self.assertEqual(self.booth.state["covers"]["COVER-1"]["status"], "IN_USE")
        self.booth.close_session("R-A")
        # 甲已办结，欠办只剩乙；乙随后凭同一入口补办成功。
        self.assertEqual(
            {r["reservation_id"] for r in self.booth.pending_reservations()},
            {"R-B"},
        )
        self.booth.open_session("R-B")
        self.booth.close_session("R-B")
        self.assertEqual(
            self.booth.state["covers"]["COVER-1"]["status"], "FREE"
        )
        self.assertEqual(self.booth.pending_reservations(), [])
        # 两班都有展品回柜实录。
        self.assertEqual(
            sorted(r["reservation_id"] for r in self.booth.returned_items()),
            ["R-A", "R-B"],
        )

    def test_stand_allocation_and_release(self) -> None:
        self._ready_order("PO-1")
        self._reserve("R-S", stand_id="STAND-1")
        self.booth.open_session("R-S")
        self.assertEqual(
            self.booth.state["stands"]["STAND-1"]["status"], "IN_USE"
        )
        self.booth.close_session("R-S")
        self.assertEqual(
            self.booth.state["stands"]["STAND-1"]["status"], "FREE"
        )

    # ---- 依据失效与复办 ---------------------------------------------
    def test_invalidated_basis_recalls_orders_and_reintake_works(self) -> None:
        self._ready_order("PO-1")
        self._reserve("R-1")
        # 拿掉真实归还链的一项关键事实。
        self.desk.invalidate_basis("ITEM-A", "最近回柜回条事实被撤回")
        self.assertEqual(
            self.desk.prep_order("PO-1")["status"], "RECALLLED"
        )
        # 失效履历上不能再开新准备单，也不能凭旧预约开箱。
        with self.assertRaises(PrepError):
            self.desk.open_prep_order("PO-2", "ITEM-A", "by_part", [SHELL])
        with self.assertRaises(BoothError):
            self.booth.open_session("R-1")
        # 正式域当前事实仍在（其余来件保留），重新接手后可复办。
        self.desk.reintake_after_recall("ITEM-A")
        view = self.desk.item_view("ITEM-A")
        self.assertTrue(view["basis_valid"])
        self.assertEqual(
            view["current_return_receipt"],
            "prod-vault-main-return-000005",
        )
        self.desk.open_prep_order("PO-2", "ITEM-A", "by_part", [SHELL])
        self.desk.decide_hang("PO-2")
        # 旧准备单号不能复用，复办必须是新单。
        with self.assertRaises(PrepError):
            self.desk.open_prep_order("PO-1", "ITEM-A", "by_part", [SHELL])

    def test_chains_verify(self) -> None:
        self._ready_order("PO-1")
        self.desk.register_seal_change("ITEM-A", "SEAL-R1", "封标变化")
        self._reserve("R-1")
        self.booth.open_session("R-1")
        self.booth.close_session("R-1")
        self.assertEqual(self.desk.verify(), [])
        self.assertEqual(self.booth.verify(), [])
        # 篡改筹备台账即断链。
        with open(self.desk.ledger_path, "a", encoding="utf-8") as f:
            f.write('{"seq": 99, "kind": "forgery"}\n')
        self.assertTrue(self.desk.verify())


if __name__ == "__main__":
    unittest.main()
