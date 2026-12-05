"""实物履历：从正式域回条重建单件教具的可开箱履历。

展教组不直接碰保管柜，而是凭正式域已经落账的回条回答三个问题：
1. 同一件教具领过两次时，哪一次回柜才是“最近一次有效回柜”；
2. 复检覆盖了哪些部件，哪张复检回条是较晚作业真正引用的；
3. 自最近一次回柜以来，封标发生过哪些变化（由筹备台登记）。

只读正式域，绝不写入；演练域回条与 evidence/ 里的历史见证都不能
充当当前归还的证——同号旧回条同样不能补当前归还。
"""
from __future__ import annotations

import os

from ..codec import read_json
from ..inspector import query_service


class ProvenanceError(Exception):
    """履历依据不成立（引用不到正式回柜、回柜链不闭合等）。"""


# ITEM-A 的部件边界：外壳与里扣可分别签装，也可组成一个实装。
SHELL = "SHELL"
LINER = "LINER"
ITEM_PARTS = {
    "ITEM-A": [SHELL, LINER],
}


class ProvenanceReader:
    """只读正式柜/复检站台账，重建某件的实物履历。"""

    def __init__(self, runtime_root: str, cabinet: str = "vault-main",
                 station: str = "reinspect-1"):
        self.runtime_root = runtime_root
        self.cabinet_name = cabinet
        self.station_name = station
        self.cabinet_dir = os.path.join(runtime_root, "prod", cabinet)
        self.station_dir = os.path.join(runtime_root, "prod", station)

    # ---- 回条装载（只认正式域落账文件） -----------------------------
    def _receipt(self, service_dir: str, seq: int, kind: str) -> dict:
        path = os.path.join(service_dir, "receipts", f"{seq:06d}-{kind}.json")
        if not os.path.exists(path):
            raise ProvenanceError(f"正式回条缺失：{path}")
        receipt = read_json(path)
        if receipt.get("domain") != "prod":
            raise ProvenanceError(f"非 prod 域回条不得作为实物履历依据：{path}")
        return receipt

    def item_cycle(self, item_id: str) -> dict:
        """重建该件在正式柜的取/回循环，并定位最近一次有效回柜。"""
        view = query_service(self.runtime_root, "prod", self.cabinet_name)
        steps = []
        for action in view["actions"]:
            receipt = self._receipt(
                self.cabinet_dir, action["seq"], action["kind"]
            )
            if receipt["item_id"] != item_id:
                continue
            steps.append(receipt)

        kinds = [(r["kind"], r["seq"]) for r in steps]
        takes = [r for r in steps if r["kind"] == "take"]
        returns = [r for r in steps if r["kind"] == "return"]
        if not returns:
            raise ProvenanceError(f"{item_id} 没有任何正式回柜记录，不能开箱引用")
        # 链必须闭合：每次取件都有后续回柜，最后状态是在柜。
        if len(returns) < len(takes):
            raise ProvenanceError(f"{item_id} 存在未闭合的取件，回柜链不完整")
        latest_return = max(returns, key=lambda r: r["seq"])
        # 最近一次回柜之后不允许还有取件（否则件并不在柜）。
        if any(r["seq"] > latest_return["seq"] for r in takes):
            raise ProvenanceError(
                f"{item_id} 最近一次回柜 {latest_return['seq']} 之后又被取走，"
                "当前不存在有效在柜初态"
            )
        return {
            "item_id": item_id,
            "steps": kinds,
            "cycles": list(zip(
                [r["receipt_id"] for r in takes],
                [r["receipt_id"] for r in returns],
            )),
            "all_returns": [r["receipt_id"] for r in returns],
            "latest_return_receipt": latest_return["receipt_id"],
            "latest_return_seq": latest_return["seq"],
            "latest_return_order": latest_return["order_id"],
        }

    def latest_return(self, item_id: str) -> dict:
        """开箱唯一可引用的回柜凭据：最近一次有效回柜回条。"""
        cycle = self.item_cycle(item_id)
        seq = cycle["latest_return_seq"]
        return self._receipt(self.cabinet_dir, seq, "return")

    def is_current_return(self, item_id: str, receipt_id: str) -> bool:
        """同号旧回条不能补当前归还：只有最近回柜回条才算当前证。"""
        return self.latest_return(item_id)["receipt_id"] == receipt_id

    # ---- 复检覆盖 ---------------------------------------------------
    def reinspection_coverage(self, item_id: str) -> dict:
        """正式复检站对该件落过的全部 check 回条（按序号递增）。"""
        view = query_service(self.runtime_root, "prod", self.station_name)
        checks = []
        for action in view["actions"]:
            if action["kind"] != "check":
                continue
            receipt = self._receipt(
                self.station_dir, action["seq"], "check"
            )
            if receipt["item_id"] == item_id:
                checks.append(receipt)
        if not checks:
            raise ProvenanceError(f"{item_id} 没有正式复检回条")
        latest = max(checks, key=lambda r: r["seq"])
        # 早期整件验默认覆盖该件的全部部件；部件级修订由筹备台收窄。
        parts = ITEM_PARTS.get(item_id, [item_id])
        return {
            "item_id": item_id,
            "check_receipts": [r["receipt_id"] for r in checks],
            "latest_check_receipt": latest["receipt_id"],
            "latest_check_seq": latest["seq"],
            "covered_parts": list(parts),
            "latest_check_order": latest["order_id"],
        }

    def receipt(self, receipt_id: str) -> dict:
        """按回执号在正式柜/复检站里取回条原文，找不到即拒绝。"""
        for service_dir in (self.cabinet_dir, self.station_dir):
            rid_dir = os.path.join(service_dir, "receipts")
            if not os.path.isdir(rid_dir):
                continue
            for fname in os.listdir(rid_dir):
                if not fname.endswith(".json"):
                    continue
                receipt = read_json(os.path.join(rid_dir, fname))
                if receipt.get("receipt_id") == receipt_id:
                    if receipt.get("domain") != "prod":
                        raise ProvenanceError(
                            f"回条 {receipt_id} 不属于正式域，不能引用"
                        )
                    return receipt
        raise ProvenanceError(f"正式域查无回条 {receipt_id}")
