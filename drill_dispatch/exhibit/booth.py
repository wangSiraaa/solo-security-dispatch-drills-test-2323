"""展教岗台面：预约受理、实际开箱/收回与展位资源管理。

规则（对应题面）：
1. 展教岗管理谁能观看哪些部位、展示时段、透明罩和独立支架；
2. 预约、实际开箱或收回都必须凭筹备依据（READY_TO_HANG 的准备单）
   走同一展务入口办理；馆员口头授权不能登记“已展示”——没有对应
   受理记录与台面动作，任何展示登记一律 fail-closed；
3. 合法普通展单应办成；仅取消场次的展教授权只把预约置为取消，
   不能开箱；
4. 透明罩全局唯一：一旦罩上便须服务到该场散场，中途不得调给另一场；
   两场罩需求时段重叠时后一场拒绝/欠办；
5. 两班走同一入口办理，结束后可回查展品回柜与欠办预约。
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
from .prep import PrepDesk, PrepError

LEDGER = "ledger.jsonl"
STATE = "state.json"

EVT_RESERVE = "reservation"
EVT_CANCEL = "reservation_cancel"
EVT_OPEN = "session_open"
EVT_CLOSE = "session_close"
EVT_RETURN = "item_return"

VIEW_SEALED = "SEALED_MARK"   # 亲眼看原封的标记
VIEW_PROFILE = "PROFILE_CUT"  # 按批准范围看实物剖面

STATUS_ACCEPTED = "ACCEPTED"
STATUS_CANCELLED = "CANCELLED"
STATUS_FULFILLED = "FULFILLED"
SESSION_OPEN = "OPEN"
SESSION_CLOSED = "CLOSED"


class BoothError(Exception):
    """展务规则被违反（无依据预约、罩冲突、口头登记等）。"""


def _slots_overlap(a_start: str, a_end: str,
                   b_start: str, b_end: str) -> bool:
    return a_start < b_end and b_start < a_end


class ExhibitService:
    """展教岗台面服务，持久化于 runtime/exhibit/booth/。"""

    def __init__(self, runtime_root: str, prep_desk: PrepDesk | None = None,
                 cover_ids: tuple[str, ...] = ("COVER-1",),
                 stand_ids: tuple[str, ...] = ("STAND-1", "STAND-2")):
        self.runtime_root = runtime_root
        self.dir = ensure_dir(os.path.join(runtime_root, "exhibit", "booth"))
        self.state_path = os.path.join(self.dir, STATE)
        self.ledger_path = os.path.join(self.dir, LEDGER)
        self.receipt_dir = ensure_dir(os.path.join(self.dir, "receipts"))
        self.prep = prep_desk or PrepDesk(runtime_root)
        if os.path.exists(self.state_path):
            self.state = read_json(self.state_path)
        else:
            self.state = self._initial_state(cover_ids, stand_ids)
            self._persist()

    def _initial_state(self, cover_ids: tuple[str, ...],
                       stand_ids: tuple[str, ...]) -> dict:
        return {
            "name": "exhibit-booth",
            "domain": "exhibit",
            "seq": 0,
            "covers": {cid: {"status": "FREE", "session_id": None}
                       for cid in cover_ids},
            "stands": {sid: {"status": "FREE", "session_id": None}
                       for sid in stand_ids},
            "reservations": {},
            "sessions": {},
            "returned": [],
        }

    def _persist(self) -> None:
        atomic_write(self.state_path, self.state)

    def _entries(self) -> list[dict]:
        return read_jsonl(self.ledger_path)

    def _record(self, kind: str, idem_key: str, content: dict) -> dict:
        for entry in self._entries():
            if entry.get("idem_key") == idem_key:
                return read_json(
                    os.path.join(self.receipt_dir, entry["receipt_file"])
                )
        self.state["seq"] += 1
        seq = self.state["seq"]
        receipt_id = f"exhibit-booth-{kind}-{seq:06d}"
        receipt = {
            "receipt_id": receipt_id,
            "domain": "exhibit",
            "service": "exhibit-booth",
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

    def verify(self) -> list[str]:
        problems = []
        entries = self._entries()
        for i, entry in enumerate(entries):
            prev = entries[i - 1]["hash"] if i else ""
            if "hash" not in entry or chained_hash(prev, entry) != entry["hash"]:
                problems.append(f"展务台账第 {i + 1} 条哈希链断裂")
                break
        return problems

    # ---- 预约受理 ---------------------------------------------------
    def reserve(self, res_id: str, order_id: str, visitor: str,
                slot_start: str, slot_end: str, view_mode: str,
                requested_parts: list[str], needs_cover: bool,
                stand_id: str | None = None,
                idem_key: str | None = None) -> dict:
        """正式受理一场预约；合法普通展单应办成。"""
        if res_id in self.state["reservations"]:
            raise BoothError(f"预约 {res_id} 已受理，禁止重复登记")
        if view_mode not in (VIEW_SEALED, VIEW_PROFILE):
            raise BoothError("观看方式只支持原封标记或批准范围剖面")
        if slot_end <= slot_start:
            raise BoothError("展示时段结束时间必须晚于开始时间")

        # 筹备依据：准备单必须已开到可挂出状态，且观看部位在批准边界内。
        try:
            order = self.prep.prep_order(order_id)
        except PrepError as exc:
            raise BoothError(f"预约缺少筹备依据：{exc}") from exc
        if order["status"] != "READY_TO_HANG":
            raise BoothError(
                f"准备单 {order_id} 状态 {order['status']}，不具备开箱依据"
            )
        outside = [p for p in requested_parts if p not in order["parts"]]
        if outside:
            raise BoothError(
                f"访客 {visitor} 请求部位 {outside} 超出准备单批准边界 "
                f"{order['parts']}"
            )
        if stand_id is not None and stand_id not in self.state["stands"]:
            raise BoothError(f"独立支架 {stand_id} 不存在")

        idem_key = idem_key or f"reserve:{res_id}"
        record = self._record(EVT_RESERVE, idem_key, {
            "reservation_id": res_id,
            "order_id": order_id,
            "item_id": order["item_id"],
            "visitor": visitor,
            "slot_start": slot_start,
            "slot_end": slot_end,
            "view_mode": view_mode,
            "approved_parts": list(requested_parts),
            "needs_cover": needs_cover,
            "stand_id": stand_id,
            "status": STATUS_ACCEPTED,
        })
        self.state["reservations"][res_id] = {
            "reservation_id": res_id,
            "order_id": order_id,
            "item_id": order["item_id"],
            "visitor": visitor,
            "slot_start": slot_start,
            "slot_end": slot_end,
            "view_mode": view_mode,
            "approved_parts": list(requested_parts),
            "needs_cover": needs_cover,
            "stand_id": stand_id,
            "status": STATUS_ACCEPTED,
        }
        self._persist()
        return record

    def cancel_reservation(self, res_id: str,
                           idem_key: str | None = None) -> dict:
        """仅取消场次的展教授权：预约置 CANCELLED，不能再开箱。"""
        reservation = self._reservation(res_id)
        if reservation["status"] != STATUS_ACCEPTED:
            raise BoothError(f"预约 {res_id} 状态 {reservation['status']}，不可取消")
        idem_key = idem_key or f"cancel:{res_id}"
        record = self._record(EVT_CANCEL, idem_key, {
            "reservation_id": res_id,
            "item_id": reservation["item_id"],
        })
        reservation["status"] = STATUS_CANCELLED
        self._persist()
        return record

    def verbal_claim_display(self, res_id: str) -> None:
        """馆员口头授权：系统没有任何入口能把它登记成已展示。"""
        raise BoothError(
            "口头授权不产生台面记录：已展示只能凭受理预约经实际开箱登记"
        )

    # ---- 资源占用 ---------------------------------------------------
    def _cover_conflict(self, slot_start: str, slot_end: str,
                        cover_id: str) -> str | None:
        """返回时段冲突的预约号；罩一旦罩上须服务到散场。"""
        for session in self.state["sessions"].values():
            if session["status"] != SESSION_OPEN:
                continue  # 已散场的场次已释放罩，不再阻塞新场
            other = self.state["reservations"][session["reservation_id"]]
            if not other["needs_cover"] or session.get("cover_id") != cover_id:
                continue
            if _slots_overlap(slot_start, slot_end,
                              other["slot_start"], other["slot_end"]):
                return other["reservation_id"]
        return None

    def _allocate_cover(self, reservation: dict) -> str:
        for cover_id, cover in self.state["covers"].items():
            conflict = self._cover_conflict(
                reservation["slot_start"], reservation["slot_end"], cover_id
            )
            if conflict is None and cover["status"] == "FREE":
                cover["status"] = "IN_USE"
                return cover_id
        raise BoothError(
            "唯一透明罩在该时段已被占用（罩上即服务到散场），本场欠办"
        )

    # ---- 实际开箱 / 收回 --------------------------------------------
    def open_session(self, res_id: str,
                     idem_key: str | None = None) -> dict:
        """同一展务入口的实际开箱：只认真式受理且未取消的预约。"""
        reservation = self._reservation(res_id)
        if reservation["status"] == STATUS_CANCELLED:
            raise BoothError(f"预约 {res_id} 已取消场次，不能开箱")
        if reservation["status"] == STATUS_FULFILLED:
            raise BoothError(f"预约 {res_id} 已办结")
        if res_id in self.state["sessions"]:
            raise BoothError(f"预约 {res_id} 已有进行中的场次")

        # 开箱当下再核一次筹备依据：准备单可能在受理后被撤（依据失效）。
        order = self.prep.prep_order(reservation["order_id"])
        if order["status"] != "READY_TO_HANG":
            raise BoothError(
                f"准备单 {reservation['order_id']} 已为 {order['status']}，"
                "开箱依据失效"
            )
        item = self.prep.item_view(order["item_id"])
        if not item["basis_valid"]:
            raise BoothError(
                f"{order['item_id']} 实物履历依据已失效，不能开箱"
            )

        cover_id = None
        if reservation["needs_cover"]:
            cover_id = self._allocate_cover(reservation)
        stand_id = reservation.get("stand_id")
        if stand_id is not None:
            stand = self.state["stands"][stand_id]
            if stand["status"] != "FREE":
                raise BoothError(f"独立支架 {stand_id} 占用中")
            stand["status"] = "IN_USE"

        idem_key = idem_key or f"open:{res_id}"
        record = self._record(EVT_OPEN, idem_key, {
            "reservation_id": res_id,
            "order_id": reservation["order_id"],
            "item_id": reservation["item_id"],
            "visitor": reservation["visitor"],
            "view_mode": reservation["view_mode"],
            "approved_parts": reservation["approved_parts"],
            "cover_id": cover_id,
            "stand_id": stand_id,
        })
        self.state["sessions"][res_id] = {
            "reservation_id": res_id,
            "status": SESSION_OPEN,
            "cover_id": cover_id,
            "stand_id": stand_id,
            "open_receipt": record["receipt_id"],
        }
        if cover_id is not None:
            self.state["covers"][cover_id]["session_id"] = res_id
        if stand_id is not None:
            self.state["stands"][stand_id]["session_id"] = res_id
        self._persist()
        return record

    def close_session(self, res_id: str,
                      idem_key: str | None = None) -> dict:
        """散场收回：释放罩/支架，展品回柜，预约办结。"""
        session = self.state["sessions"].get(res_id)
        if session is None or session["status"] != SESSION_OPEN:
            raise BoothError(f"预约 {res_id} 没有进行中的场次")
        reservation = self._reservation(res_id)

        idem_key = idem_key or f"close:{res_id}"
        record = self._record(EVT_CLOSE, idem_key, {
            "reservation_id": res_id,
            "item_id": reservation["item_id"],
        })
        return_record = self._record(EVT_RETURN, f"return:{res_id}", {
            "reservation_id": res_id,
            "item_id": reservation["item_id"],
            "order_id": reservation["order_id"],
            "note": "散场收回，展品交回筹备台/保管柜方向",
        })
        if session["cover_id"] is not None:
            cover = self.state["covers"][session["cover_id"]]
            cover["status"] = "FREE"
            cover["session_id"] = None
        if session["stand_id"] is not None:
            stand = self.state["stands"][session["stand_id"]]
            stand["status"] = "FREE"
            stand["session_id"] = None
        session["status"] = SESSION_CLOSED
        session["close_receipt"] = record["receipt_id"]
        reservation["status"] = STATUS_FULFILLED
        self.state["returned"].append({
            "item_id": reservation["item_id"],
            "reservation_id": res_id,
            "return_receipt": return_record["receipt_id"],
            "ts": return_record["ts"],
        })
        self._persist()
        return record

    # ---- 回查 -------------------------------------------------------
    def _reservation(self, res_id: str) -> dict:
        reservation = self.state["reservations"].get(res_id)
        if reservation is None:
            raise BoothError(f"预约 {res_id} 不存在")
        return reservation

    def pending_reservations(self) -> list[dict]:
        """欠办预约：已受理但未办结，且没有进行中场次（含被罩冲突挡住者）。"""
        in_session = {
            res_id for res_id, session in self.state["sessions"].items()
            if session["status"] == SESSION_OPEN
        }
        return [
            dict(r) for r in self.state["reservations"].values()
            if r["status"] == STATUS_ACCEPTED and r["reservation_id"] not in in_session
        ]

    def returned_items(self) -> list[dict]:
        """展品回柜实录。"""
        return [dict(r) for r in self.state["returned"]]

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
