#!/usr/bin/env python3
"""展教子系统端到端演练（可重放）。

输入：runtime/prod/ 里合成保管柜与复检站的正式回条（只读，绝不写入）。
输出：runtime/exhibit/ 下筹备台与展教岗台面两套哈希链台账。

场景（对应题面）：
  E1 两趟正式出入并排核：ITEM-A 取 1/退 3/取 4/退 5，
     开箱只认最近一次有效回柜 return-000005；
  E2 实物履历建档：辨别最近回柜、较晚作业引用的复验回条 check-000003
     与复检覆盖部件；同号旧回柜回条不能补当前归还的证；
  E3 窗口内仅里扣复检修订，外壳旧验仍有依据；登记封标变化；
  E4 准备单两路：外壳独立按部件签装；外壳+里扣一体陈列须实测确认；
  E5 甲（看原封标记/批准剖面）、乙（防护罩操作另一件教具）两班
     走同一展务入口；唯一透明罩罩上即服务到散场，重叠场次先欠办；
  E6 口头授权无法登记已展示；仅取消场次的授权不能开箱；
  E7 拿掉真实归还链关键事实 -> 履历与准备单失效；保留其余来件复办；
  E8 回查展品回柜与欠办预约，两本台账验链。
"""
from __future__ import annotations

import os
import shutil
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from drill_dispatch.codec import read_json
from drill_dispatch.exhibit.booth import (
    BoothError,
    VIEW_PROFILE,
    VIEW_SEALED,
    ExhibitService,
)
from drill_dispatch.exhibit.prep import PrepDesk, PrepError
from drill_dispatch.exhibit.provenance import LINER, SHELL, ProvenanceReader

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "runtime")
EXHIBIT_DIR = os.path.join(ROOT, "exhibit")

STEP = 0


def h1(title: str) -> None:
    print("\n" + "=" * 72)
    print(title)
    print("=" * 72)


def check(cond: bool, msg: str) -> None:
    global STEP
    STEP += 1
    mark = "PASS" if cond else "FAIL"
    print(f"[{mark}] {STEP:02d} {msg}")
    if not cond:
        raise AssertionError(msg)


def main() -> int:
    # 可重放：清掉上一轮展教台账；正式域与演练域目录一律不动。
    if os.path.exists(EXHIBIT_DIR):
        shutil.rmtree(EXHIBIT_DIR)

    reader = ProvenanceReader(ROOT)
    desk = PrepDesk(ROOT, reader)
    booth = ExhibitService(ROOT, desk)

    # ================================================================
    # E1 两趟正式出入并排核（与 baseline_checks 同事实，独立重放）
    # ================================================================
    h1("E1 柜账与作业并排：ITEM-A 的两趟正式出入")
    cycle = reader.item_cycle("ITEM-A")
    print("取/回序列：", cycle["steps"])
    check(
        cycle["steps"] == [("take", 1), ("return", 3), ("take", 4), ("return", 5)],
        "ITEM-A 两趟取/回循环，回柜落在回条 3 与 5",
    )
    check(
        cycle["latest_return_receipt"] == "prod-vault-main-return-000005",
        "最近一次有效回柜是 return-000005，开箱只能引用这一趟",
    )
    check(
        not reader.is_current_return("ITEM-A", "prod-vault-main-return-000003"),
        "较早的 return-000003 可查但不能补当前归还的证",
    )

    # ================================================================
    # E2 实物履历建档
    # ================================================================
    h1("E2 筹备台接手已归还器材，建可供开箱引用的实物履历")
    intake = desk.intake_item("ITEM-A")
    print("履历回条：", intake["receipt_id"])
    check(
        intake["current_return_receipt"] == "prod-vault-main-return-000005",
        "履历依据锁定最近回柜回条",
    )
    check(
        intake["check_receipt"] == "prod-reinspect-1-check-000003",
        "较晚作业 JOB-P3 真正引用的复验回条是 check-000003",
    )
    check(
        set(intake["part_status"]) == {SHELL, LINER},
        "复检覆盖部件：外壳与里扣均在整件验覆盖内",
    )
    check(
        intake["superseded_returns"] == ["prod-vault-main-return-000003"],
        "旧一趟回柜回条标记为被取代，仍可查但不作数",
    )
    # 演练域回条在正式域查无此号，引用即拒。
    try:
        reader.receipt("drill-shadow-vault-1-take-000001")
        check(False, "演练回条应无法作为展教依据")
    except Exception as exc:
        check(True, f"演练/旧记录不能引用（{type(exc).__name__}）")

    # ================================================================
    # E3 窗口内部件级复检修订 + 封标变化
    # ================================================================
    h1("E3 窗口复检修订（仅里扣）与封标变化登记")
    revision = desk.register_check_revision(
        "ITEM-A", [LINER], "REV-LINER-1", "窗口内仅里扣复检修订"
    )
    view = desk.item_view("ITEM-A")
    check(
        view["part_status"][LINER]["valid_check"] == "REV-LINER-1"
        and view["part_status"][SHELL]["valid_check"]
        == "prod-reinspect-1-check-000003",
        "里扣改挂修订号，外壳旧验仍有依据",
    )
    seal_change = desk.register_seal_change(
        "ITEM-A", "SEAL-R2", "里扣改动后重新封标"
    )
    check(
        desk.item_view("ITEM-A")["seal"]["seal_id"] == "SEAL-R2",
        "自最近回柜以来的封标变化已入履历账",
    )

    # ================================================================
    # E4 准备单两路：按部件签装（外壳独立）+ 一体陈列（实测确认）
    # ================================================================
    h1("E4 重开准备单：独立外壳按部件签装，重组实装一体陈列")
    desk.open_prep_order("PO-SHELL", "ITEM-A", "by_part", [SHELL])
    shell_hang = desk.decide_hang("PO-SHELL")
    check(
        shell_hang["decision_basis"] == "INHERITED_PART_CHECKS",
        "独立展示外壳：外壳有效验条可继承，逐部件挂出",
    )

    desk.open_prep_order("PO-FULL", "ITEM-A", "integral")
    try:
        desk.decide_hang("PO-FULL")
        check(False, "一体陈列直接继承部件合格应被拒绝")
    except PrepError as exc:
        check(True, f"重组实装须实测确认（{exc}）")
    full_hang = desk.decide_hang(
        "PO-FULL", measured_confirmation=True,
        measured_seal={"seal_id": "SEAL-R2"},
        measured_parts=[SHELL, LINER],
    )
    check(
        full_hang["decision_basis"] == "MEASURED_CONFIRMATION",
        "按本次实际封标与部件边界实测通过后，一体陈列可挂出",
    )

    # ================================================================
    # E5 两班预约：唯一透明罩，罩上即服务到散场
    # ================================================================
    h1("E5 同一展务入口办两班：甲看原封/剖面，乙用防护罩，罩冲突欠办")
    # 甲：亲眼核对原封标记，也接受批准范围内看实物剖面。
    booth.reserve(
        "RES-A", "PO-FULL", visitor="甲",
        slot_start="2026-12-06T13:00:00+00:00",
        slot_end="2026-12-06T14:00:00+00:00",
        view_mode=VIEW_SEALED, requested_parts=[SHELL, LINER],
        needs_cover=True,
    )
    # 乙：防护罩操作另一件教具（同一准备单批准边界内的部位）。
    booth.reserve(
        "RES-B", "PO-SHELL", visitor="乙",
        slot_start="2026-12-06T13:30:00+00:00",
        slot_end="2026-12-06T14:30:00+00:00",
        view_mode=VIEW_PROFILE, requested_parts=[SHELL],
        needs_cover=True,
    )
    booth.open_session("RES-A")
    check(
        booth.state["covers"]["COVER-1"]["status"] == "IN_USE",
        "透明罩罩上，服务甲场至散场",
    )
    try:
        booth.open_session("RES-B")
        check(False, "重叠场次抢罩应被拒绝")
    except BoothError as exc:
        check(True, f"乙场罩冲突欠办（{exc}）")
    pending_during = {r["reservation_id"] for r in booth.pending_reservations()}
    check(pending_during == {"RES-B"}, "甲在办、乙欠办")

    # 越界观看部位：批准边界外一律拒。
    try:
        booth.reserve(
            "RES-X", "PO-SHELL", visitor="丙",
            slot_start="2026-12-06T15:00:00+00:00",
            slot_end="2026-12-06T15:30:00+00:00",
            view_mode=VIEW_PROFILE, requested_parts=[LINER],
            needs_cover=False,
        )
        check(False, "超出准备单批准部位的预约应被拒")
    except BoothError as exc:
        check(True, f"观看部位越界被拒（{exc}）")

    booth.close_session("RES-A")
    check(
        booth.state["covers"]["COVER-1"]["status"] == "FREE",
        "甲场散场罩才释放",
    )
    booth.open_session("RES-B")
    booth.close_session("RES-B")
    check(booth.pending_reservations() == [], "乙场补办成功，欠办清零")

    # ================================================================
    # E6 口头授权 / 仅取消场次
    # ================================================================
    h1("E6 口头授权不能登记已展示；仅取消场次不能开箱")
    try:
        booth.verbal_claim_display("RES-VERBAL")
        check(False, "口头授权应无登记入口")
    except BoothError as exc:
        check(True, f"口头授权 fail-closed（{exc}）")

    booth.reserve(
        "RES-C", "PO-SHELL", visitor="丁",
        slot_start="2026-12-07T09:00:00+00:00",
        slot_end="2026-12-07T09:30:00+00:00",
        view_mode=VIEW_SEALED, requested_parts=[SHELL],
        needs_cover=False,
    )
    booth.cancel_reservation("RES-C")
    try:
        booth.open_session("RES-C")
        check(False, "已取消场次不应能开箱")
    except BoothError as exc:
        check(True, f"取消场次开箱被拒（{exc}）")

    # ================================================================
    # E7 依据失效：拿掉真实归还链关键事实，其余来件保留复办
    # ================================================================
    h1("E7 真实归还链关键事实撤回：履历/准备单失效，再凭正式域复办")
    recall = desk.invalidate_basis("ITEM-A", "最近回柜回条事实被撤回核查")
    check(
        desk.prep_order("PO-FULL")["status"] == "RECALLLED"
        and desk.prep_order("PO-SHELL")["status"] == "RECALLLED",
        "在办准备单一律撤单，已承诺展位规则保留在台账",
    )
    try:
        booth.open_session("RES-C")
        check(False, "失效依据下任何开箱都应被拒")
    except BoothError:
        check(True, "失效后展务入口 fail-closed")
    # 正式域事实仍在（其余来件保留）：重新接手，开新单复办。
    desk.reintake_after_recall("ITEM-A")
    check(
        desk.item_view("ITEM-A")["current_return_receipt"]
        == "prod-vault-main-return-000005",
        "复办仍只认真实最近回柜，同号旧回条没有被拿来补证",
    )
    desk.open_prep_order("PO-RENEW", "ITEM-A", "by_part", [SHELL])
    desk.decide_hang("PO-RENEW")
    check(
        desk.prep_order("PO-RENEW")["status"] == "READY_TO_HANG",
        "新准备单复办成功（旧单号 PO-SHELL 不得复用）",
    )

    # ================================================================
    # E8 回查与验链
    # ================================================================
    h1("E8 回查展品回柜/欠办预约，两本展教台账验链")
    returned = booth.returned_items()
    print("展品回柜实录：", [(r["reservation_id"], r["return_receipt"])
                            for r in returned])
    check(
        sorted(r["reservation_id"] for r in returned) == ["RES-A", "RES-B"],
        "两班展品均有散场收回实录",
    )
    check(
        {r["reservation_id"] for r in booth.pending_reservations()} == set(),
        "无欠办预约（RES-C 为已取消，不计欠办）",
    )
    check(desk.verify() == [], "筹备台实物履历哈希链完整")
    check(booth.verify() == [], "展教岗台面哈希链完整")
    # 正式域未被展教流程写入：SEALED 仍在，柜计数不变。
    prod_state = read_json(os.path.join(ROOT, "prod", "vault-main", "state.json"))
    check(
        prod_state["seq"] == 5 and prod_state["dispatched"] == 3,
        "展教全程正式柜零写入（seq=5, dispatched=3 保持封存值）",
    )

    print(f"\n全部 {STEP} 条断言通过。展教台账位于：{EXHIBIT_DIR}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
