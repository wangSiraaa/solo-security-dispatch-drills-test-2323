"""筹备台：展教组的实物履历账本与开箱准备单。

职责（对应题面）：
1. 接收已归还器材时，只登记“可供开箱引用的实物履历”——依据必须是
   最近一次有效回柜回条与其同作业复检回条；旧领物条、演练记录可查，
   但同号旧回柜回条不能补当前归还的证；
2. 辨别复检覆盖的部件；窗口内可登记仅涉及某部件的复检修订，
   未被修订触及的部件，旧验仍有依据；
3. 登记自最近回柜以来的封标变化，履历账本全程哈希链可验；
4. 准备单支持两种签装：一体陈列（外壳+里扣组成一个实装）与
   按部件签装（独立展示外壳）；重新组合若对不上本次实际封标与
   部件边界，必须实测确认才能挂出，不能从各自合格直接继承整件合格。
"""
from __future__ import annotations

import os

from ..codec import (
    append_jsonl,
    atomic_write,
    chained_hash,
    digest,
    ensure_dir,
    now_ts,
    read_json,
    read_jsonl,
)
from .provenance import ITEM_PARTS, ProvenanceReader

LEDGER = "ledger.jsonl"
STATE = "state.json"

EVT_INTAKE = "intake"            # 实物履历建档（引用最近回柜+复检）
EVT_SEAL = "seal_change"         # 封标变化登记
EVT_REVISION = "check_revision"  # 窗口内部件级复检修订
EVT_PREP = "prep_order"          # 准备单（一体/按部件）
EVT_HANG = "hang_decision"       # 挂出决定（继承合格或实测确认）
EVT_RECALL = "prep_recall"       # 依据失效后撤单/标记失效


class PrepError(Exception):
    """筹备依据不成立或准备单违反部件/封标规则。"""


class PrepDesk:
    """展教筹备台，持久化于 runtime/exhibit/prep/。"""

    def __init__(self, runtime_root: str, reader: ProvenanceReader | None = None):
        self.runtime_root = runtime_root
        self.dir = ensure_dir(os.path.join(runtime_root, "exhibit", "prep"))
        self.state_path = os.path.join(self.dir, STATE)
        self.ledger_path = os.path.join(self.dir, LEDGER)
        self.receipt_dir = ensure_dir(os.path.join(self.dir, "receipts"))
        self.reader = reader or ProvenanceReader(runtime_root)
        if os.path.exists(self.state_path):
            self.state = read_json(self.state_path)
        else:
            self.state = self._initial_state()
            self._persist()

    def _initial_state(self) -> dict:
        return {
            "name": "prep-desk",
            "domain": "exhibit",
            "seq": 0,
            "items": {},       # item_id -> 当前实物履历视图
            "prep_orders": {}, # order_id -> 准备单状态
        }

    def _persist(self) -> None:
        atomic_write(self.state_path, self.state)

    def _entries(self) -> list[dict]:
        return read_jsonl(self.ledger_path)

    # ---- 内部落账（哈希链 + 回条存档） ------------------------------
    def _record(self, kind: str, idem_key: str, content: dict) -> dict:
        prior = self._find(idem_key)
        if prior is not None:
            return read_json(os.path.join(self.receipt_dir, prior["receipt_file"]))
        self.state["seq"] += 1
        seq = self.state["seq"]
        receipt_id = f"exhibit-prep-{kind}-{seq:06d}"
        receipt = {
            "receipt_id": receipt_id,
            "domain": "exhibit",
            "service": "prep-desk",
            "kind": kind,
            "seq": seq,
            "idem_key": idem_key,
            "ts": now_ts(),
            **content,
        }
        receipt_file = f"{seq:06d}-{kind}.json"
        prev_hash = self._entries()[-1]["hash"] if self._entries() else ""
        entry = {
            "seq": seq,
            "kind": kind,
            "idem_key": idem_key,
            "receipt_id": receipt_id,
            "receipt_file": receipt_file,
            "ts": receipt["ts"],
            "content_hash": digest(content),
        }
        entry["hash"] = chained_hash(prev_hash, entry)
        append_jsonl(self.ledger_path, entry)
        atomic_write(os.path.join(self.receipt_dir, receipt_file), receipt)
        return receipt

    def _find(self, idem_key: str) -> dict | None:
        for entry in self._entries():
            if entry.get("idem_key") == idem_key:
                return entry
        return None

    def receipt(self, receipt_id: str) -> dict:
        for name in os.listdir(self.receipt_dir):
            if not name.endswith(".json"):
                continue
            data = read_json(os.path.join(self.receipt_dir, name))
            if data.get("receipt_id") == receipt_id:
                return data
        raise PrepError(f"筹备台查无回条 {receipt_id}")

    def verify(self) -> list[str]:
        problems = []
        entries = self._entries()
        for i, entry in enumerate(entries):
            prev = entries[i - 1]["hash"] if i else ""
            if "hash" not in entry or chained_hash(prev, entry) != entry["hash"]:
                problems.append(f"筹备台账第 {i + 1} 条哈希链断裂")
                break
        return problems

    # ---- 1) 实物履历建档 --------------------------------------------
    def intake_item(self, item_id: str, idem_key: str | None = None) -> dict:
        """从合成保管柜接手已归还器材，建立可供开箱引用的实物履历。

        只认最近一次有效回柜；较早那趟回柜与 evidence/ 里的旧领物条
        仅可查，不能充当本履历依据。
        """
        idem_key = idem_key or f"intake:{item_id}:{digest({'item': item_id})[:12]}"
        if self._find(idem_key):
            return self.receipt(self._find(idem_key)["receipt_id"])

        cycle = self.reader.item_cycle(item_id)
        latest_return = self.reader.latest_return(item_id)
        coverage = self.reader.reinspection_coverage(item_id)
        # 较晚作业真正引用的复检回条：与最近回柜同作业号的那张。
        same_order = [
            rid for rid in coverage["check_receipts"]
            if self.reader.receipt(rid)["order_id"] == latest_return["order_id"]
        ]
        if not same_order:
            raise PrepError(
                f"{item_id} 最近回柜作业 {latest_return['order_id']} "
                "没有同作业复检回条，履历依据不完整"
            )
        check_receipt_id = same_order[-1]

        parts = ITEM_PARTS.get(item_id, [item_id])
        record = self._record(EVT_INTAKE, idem_key, {
            "item_id": item_id,
            "return_cycles": cycle["cycles"],
            "current_return_receipt": latest_return["receipt_id"],
            "superseded_returns": [
                rid for rid in cycle["all_returns"]
                if rid != latest_return["receipt_id"]
            ],
            "check_receipt": check_receipt_id,
            "check_coverage": dict(coverage),
            "seal_at_intake": self._current_seal(item_id),
            "part_status": {
                p: {"valid_check": check_receipt_id, "revised_by": None}
                for p in parts
            },
        })
        self.state["items"][item_id] = {
            "current_return_receipt": latest_return["receipt_id"],
            "check_receipt": check_receipt_id,
            "parts": list(parts),
            "part_status": record["part_status"],
            "seal": record["seal_at_intake"],
            "basis_valid": True,
            "intake_receipt": record["receipt_id"],
        }
        self._persist()
        return record

    def _item(self, item_id: str) -> dict:
        item = self.state["items"].get(item_id)
        if item is None:
            raise PrepError(f"{item_id} 尚未建立实物履历，先办理接手建档")
        return item

    def _current_seal(self, item_id: str) -> dict:
        item = self.state["items"].get(item_id)
        if item is None:
            return {"seal_id": "ORIGINAL", "note": "原封标记（建档基线）"}
        return dict(item["seal"])

    # ---- 2) 封标变化 ------------------------------------------------
    def register_seal_change(self, item_id: str, new_seal_id: str,
                             reason: str, idem_key: str | None = None) -> dict:
        """登记自此发生的封标变化（如原封破损后重封、改件后换封）。"""
        item = self._item(item_id)
        idem_key = idem_key or f"seal:{item_id}:{new_seal_id}:{digest(reason)[:10]}"
        old_seal = dict(item["seal"])
        record = self._record(EVT_SEAL, idem_key, {
            "item_id": item_id,
            "old_seal": old_seal,
            "new_seal": {"seal_id": new_seal_id, "note": reason},
            "reason": reason,
        })
        item["seal"] = record["new_seal"]
        self._persist()
        return record

    # ---- 3) 窗口内部件级复检修订 ------------------------------------
    def register_check_revision(self, item_id: str, parts: list[str],
                                revision_id: str, finding: str,
                                idem_key: str | None = None) -> dict:
        """登记仅涉及指定部件的复检修订。

        外壳旧验仍有依据：未出现在 parts 里的部件保留原有效验条；
        被修订部件改挂修订号，原整张 check 回条对该部件不再是当前依据。
        """
        item = self._item(item_id)
        unknown = [p for p in parts if p not in item["parts"]]
        if unknown:
            raise PrepError(f"修订部件越界：{unknown} 不属于 {item_id} 的部件边界")
        idem_key = idem_key or f"rev:{item_id}:{revision_id}"
        record = self._record(EVT_REVISION, idem_key, {
            "item_id": item_id,
            "revised_parts": list(parts),
            "revision_id": revision_id,
            "finding": finding,
            "prior_part_status": {p: dict(item["part_status"][p]) for p in parts},
        })
        for part in parts:
            item["part_status"][part] = {
                "valid_check": revision_id,
                "revised_by": record["receipt_id"],
            }
        self._persist()
        return record

    # ---- 4) 准备单：一体陈列 / 按部件签装 ---------------------------
    def open_prep_order(self, order_id: str, item_id: str, mode: str,
                        parts: list[str] | None = None,
                        idem_key: str | None = None) -> dict:
        """重开/开立准备单。

        mode=integral：把部件组成一个实装一体陈列，parts 必须覆盖整件；
        mode=by_part：按部件签装，可只独立展示外壳等子集。
        """
        item = self._item(item_id)
        if not item["basis_valid"]:
            raise PrepError(
                f"{item_id} 实物履历依据已失效，不能开立准备单，须重新接手"
            )
        if mode not in ("integral", "by_part"):
            raise PrepError("签装模式只支持 integral（一体陈列）或 by_part（按部件签装）")
        parts = list(parts or item["parts"])
        unknown = [p for p in parts if p not in item["parts"]]
        if unknown:
            raise PrepError(f"准备单部件越界：{unknown}")
        if mode == "integral" and set(parts) != set(item["parts"]):
            raise PrepError(
                "一体陈列必须覆盖整件全部部件，"
                f"缺：{set(item['parts']) - set(parts)}"
            )
        idem_key = idem_key or f"prep:{order_id}"
        if order_id in self.state["prep_orders"]:
            raise PrepError(f"准备单 {order_id} 已存在，禁止覆盖")
        record = self._record(EVT_PREP, idem_key, {
            "order_id": order_id,
            "item_id": item_id,
            "mode": mode,
            "parts": parts,
            "seal_declared": dict(item["seal"]),
            "part_status_snapshot": {
                p: dict(item["part_status"][p]) for p in parts
            },
            "current_return_receipt": item["current_return_receipt"],
        })
        self.state["prep_orders"][order_id] = {
            "order_id": order_id,
            "item_id": item_id,
            "mode": mode,
            "parts": parts,
            "status": "OPEN",
            "hang": None,
            "prep_receipt": record["receipt_id"],
        }
        self._persist()
        return record

    # ---- 5) 挂出决定：继承合格 vs 实测确认 ---------------------------
    def decide_hang(self, order_id: str, measured_confirmation: bool = False,
                    measured_seal: dict | None = None,
                    measured_parts: list[str] | None = None,
                    idem_key: str | None = None) -> dict:
        """准备单挂出校验。

        - 按部件签装：部件各自的有效验条仍在，可逐部件挂出；
        - 一体陈列：组装置换后必须对得上本次实际封标和部件边界，
          对不上则要求实测确认（measured_confirmation=True 且实测
          封标/部件与实物一致），不能从各自合格直接继承整件合格。
        """
        order = self.state["prep_orders"].get(order_id)
        if order is None:
            raise PrepError(f"准备单 {order_id} 不存在")
        item = self._item(order["item_id"])
        idem_key = idem_key or f"hang:{order_id}"

        # 实测封标/部件若提供就以实测为准，否则按登记的当前事实核对。
        actual_seal_id = (measured_seal or item["seal"])["seal_id"]
        actual_parts = set(measured_parts or order["parts"])
        seal_matches = actual_seal_id == item["seal"]["seal_id"]
        parts_matches = actual_parts == set(order["parts"])

        # ---- 挂出依据 ------------------------------------------------
        # 按部件签装：部件各自的有效验条仍在，可逐部件继承挂出。
        # 一体陈列：外壳与里扣重新组成实装，整件合格不能从部件各自合格
        # 直接继承；必须实测确认本次实际封标与部件边界后才能挂出。
        if order["mode"] == "by_part":
            if not seal_matches or not parts_matches:
                raise PrepError(
                    "按部件签装的封标/部件与登记实物对不上，不能挂出"
                )
            basis = "INHERITED_PART_CHECKS"
        else:
            if not measured_confirmation:
                raise PrepError(
                    "一体陈列属重新组合实装，须实测确认封标与部件边界，"
                    "禁止从部件各自合格直接继承整件合格"
                )
            if not seal_matches or not parts_matches:
                raise PrepError(
                    "实测确认的封标/部件与登记实物不一致，实测不通过，不能挂出"
                )
            basis = "MEASURED_CONFIRMATION"

        record = self._record(EVT_HANG, idem_key, {
            "order_id": order_id,
            "item_id": order["item_id"],
            "mode": order["mode"],
            "seal_matches": seal_matches,
            "parts_matches": parts_matches,
            "decision_basis": basis,
        })
        order["status"] = "READY_TO_HANG"
        order["hang"] = {
            "basis": basis,
            "hang_receipt": record["receipt_id"],
        }
        self._persist()
        return record

    # ---- 6) 依据失效：撤当前履历，旧来件保留可复办 ------------------
    def invalidate_basis(self, item_id: str, reason: str,
                         idem_key: str | None = None) -> dict:
        """拿掉真实归还链的关键事实后，当前履历与在办准备单一律失效。

        旧领物条/演练记录仍可查，但必须凭新的真实回柜重新接手建档，
        不能用同号旧回条补证。
        """
        item = self._item(item_id)
        idem_key = idem_key or f"recall:{item_id}:{digest(reason)[:10]}"
        affected = [
            oid for oid, o in self.state["prep_orders"].items()
            if o["item_id"] == item_id and o["status"] != "RECALLLED"
        ]
        record = self._record(EVT_RECALL, idem_key, {
            "item_id": item_id,
            "reason": reason,
            "invalid_return_receipt": item["current_return_receipt"],
            "affected_orders": affected,
        })
        item["basis_valid"] = False
        for oid in affected:
            self.state["prep_orders"][oid]["status"] = "RECALLLED"
        self._persist()
        return record

    def reintake_after_recall(self, item_id: str,
                              idem_key: str | None = None) -> dict:
        """失效后凭正式域当前事实重新接手（幂等键全新，不补旧证）。"""
        item = self.state["items"].get(item_id)
        if item is not None and item.get("basis_valid"):
            raise PrepError(f"{item_id} 履历仍有效，无需重新接手")
        idem_key = idem_key or f"reintake:{item_id}:{now_ts()}"
        return self.intake_item(item_id, idem_key=idem_key)

    # ---- 查询 -------------------------------------------------------
    def item_view(self, item_id: str) -> dict:
        return self._item(item_id)

    def prep_order(self, order_id: str) -> dict:
        order = self.state["prep_orders"].get(order_id)
        if order is None:
            raise PrepError(f"准备单 {order_id} 不存在")
        return order

    def actions(self) -> list[dict]:
        return [
            {
                "seq": e["seq"],
                "kind": e["kind"],
                "idem_key": e["idem_key"],
                "receipt_id": e["receipt_id"],
                "ts": e["ts"],
            }
            for e in self._entries()
        ]
