"""班次剩余运力领域服务。

采购员按「这一班、这辆车还能接多少吨」来查报价，而承运商资料里的「运力规模」只是
全部总量，无法回答当班余量。本服务把 **发车时段（班次）+ 车辆实际车载吨数** 登记为
可报价载量清单，并按报价申报吨数原子地占用 / 释放余量：

* 已占载量 + 可用余量 = 车辆实际车载吨数，任何时刻都不超卖；
* 报价只能落在同一承运企业、同一班次的载量上，乙车余量不会替甲车承担；
* 同一报价编号重复确认返回同一笔载量结果（幂等）；
* 撤销生效后余量立即回补，下一次筛选就能看到真实可用吨数；
* 占用明细可查到采购员与运输单号，便于并发竞争同一班余额时核对归属。
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from app.services.capacity_store import capacity_store

SLOT_QUOTABLE = "可报价"
ALLOC_HELD = "占用"
ALLOC_ACCEPTED = "已受理"
ALLOC_DISPATCHED = "已派车"
ALLOC_RELEASED = "已释放"
ACTIVE_STATUSES = ("占用", "已受理", "已派车")

_EPS = 1e-9


class CapacityError(Exception):
    """业务拒绝；status_code 供 HTTP 层映射为 404/409/422。"""

    def __init__(self, message: str, *, status_code: int = 409, **extra: Any):
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.extra = extra


def _number(value: float) -> float:
    return round(float(value), 3)


def _now_text(epoch: float) -> str:
    return datetime.fromtimestamp(epoch).strftime("%Y-%m-%d %H:%M:%S")


class CapacityService:
    """班次载量清单与报价占用的领域服务。"""

    # ── 查询可报价载量 ───────────────────────────────────────────────

    def list_slots(
        self,
        *,
        carrier: str | None = None,
        shift: str | None = None,
        vehicle: str | None = None,
        min_tons: float | None = None,
        include_inactive: bool = False,
    ) -> list[dict[str, Any]]:
        """按发车时段 / 承运企业 / 车辆筛选，返回每辆车的已占载量与可用余量。

        ``min_tons`` 表示「实际能接的报价吨数」，只返回余量足够的载量，因此查询本身
        不会占用吨数。其他企业的车辆不会为了满足吨数而被选中。
        """
        with capacity_store.transaction() as conn:
            slots = [
                self._slot_public(conn, row)
                for row in conn.execute(
                    "SELECT * FROM capacity_slots ORDER BY id"
                ).fetchall()
            ]

        def text_match(actual: str, expected: str | None) -> bool:
            return expected is None or str(expected).strip().casefold() in str(actual).casefold()

        rows = [
            slot
            for slot in slots
            if text_match(slot["承运企业"], carrier)
            and text_match(slot["发车时段"], shift)
            and text_match(slot["车辆编号"], vehicle)
            and (include_inactive or slot["状态"] == SLOT_QUOTABLE)
        ]
        if min_tons is not None:
            requested = _number(float(min_tons))
            rows = [slot for slot in rows if slot["可用余量"] >= requested - _EPS]
        return rows

    def quote_catalog(self, **kwargs: Any) -> list[dict[str, Any]]:
        """「可报价载量清单」的别名入口。"""
        return self.list_slots(**kwargs)

    # 常见命名别名，便于采购端以「剩余运力 / 可接吨数」语义调用。
    query_available = quote_catalog
    quotable_loads = quote_catalog
    available_slots = quote_catalog
    remaining = quote_catalog

    def get_slot(self, slot_code: str) -> dict[str, Any] | None:
        with capacity_store.transaction() as conn:
            row = self._find_slot(conn, slot_code)
            return self._slot_public(conn, row) if row is not None else None

    # ── 登记与维护载量 ───────────────────────────────────────────────
    def create_slot(
        self,
        *,
        slot_code: str,
        carrier: str,
        shift: str,
        vehicle: str,
        capacity: Any,
        departure: str | None = None,
        status: str = SLOT_QUOTABLE,
    ) -> dict[str, Any]:
        """登记一个班次车辆的实际车载吨数，形成可报价载量条目。"""
        slot_code = str(slot_code or "").strip()
        carrier = str(carrier or "").strip()
        shift = str(shift or "").strip()
        vehicle = str(vehicle or "").strip()
        if not slot_code or not carrier or not shift or not vehicle:
            raise CapacityError("载量编号、承运企业、发车时段、车辆编号均不能为空", status_code=422)
        try:
            capacity = float(capacity)
        except (TypeError, ValueError):
            raise CapacityError("车载吨数必须为有效数字", status_code=422) from None
        if capacity <= 0:
            raise CapacityError("车载吨数必须大于0", status_code=422)

        with capacity_store.transaction() as conn:
            if self._find_slot(conn, slot_code) is not None:
                raise CapacityError(f"载量编号「{slot_code}」已存在", status_code=409)
            conn.execute(
                "INSERT INTO capacity_slots"
                "(slot_code,carrier,shift,vehicle,capacity,departure,status,created) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (
                    slot_code,
                    carrier,
                    shift,
                    vehicle,
                    _number(capacity),
                    departure,
                    status,
                    datetime.now().timestamp(),
                ),
            )
            row = self._find_slot(conn, slot_code)
            return self._slot_public(conn, row)

    def update_capacity(self, slot_code: str, capacity: Any) -> dict[str, Any]:
        """调整实际车载吨数；不得低于已经占用的载量，避免容量倒挂。"""
        try:
            capacity = float(capacity)
        except (TypeError, ValueError):
            raise CapacityError("车载吨数必须为有效数字", status_code=422) from None
        if capacity <= 0:
            raise CapacityError("车载吨数必须大于0", status_code=422)
        with capacity_store.transaction() as conn:
            row = self._find_slot(conn, slot_code)
            if row is None:
                raise CapacityError(f"载量编号「{slot_code}」不存在", status_code=404)
            reserved = self._reserved(conn, row["id"])
            if _number(capacity) < reserved - _EPS:
                raise CapacityError(
                    "实际车载吨数不能小于已占载量",
                    status_code=409,
                    reserved=reserved,
                    requested=_number(capacity),
                )
            conn.execute(
                "UPDATE capacity_slots SET capacity=? WHERE id=?",
                (_number(capacity), row["id"]),
            )
            return self._slot_public(conn, self._find_slot(conn, slot_code))

    # ── 报价确认：占用班次余量 ───────────────────────────────────────

    def confirm_quote(
        self,
        *,
        quote_ref: str,
        tons: Any,
        slot_code: str | None = None,
        carrier: str | None = None,
        shift: str | None = None,
        vehicle: str | None = None,
        owner: str | None = None,
        shipment: str | None = None,
    ) -> dict[str, Any]:
        """把报价申报吨数关联到可报价载量清单，原子占用同班余量。

        载量只能来自同一承运企业同一班次：显式给定载量编号时校验企业与班次；
        未给定编号时按承运企业 + 发车时段解析，绝不跨企业借量。
        """
        quote_ref = str(quote_ref or "").strip()
        if not quote_ref:
            raise CapacityError("报价编号不能为空", status_code=422)
        try:
            requested = float(tons)
        except (TypeError, ValueError):
            raise CapacityError("申报吨数必须为有效数字", status_code=422) from None
        if requested <= 0:
            raise CapacityError("申报吨数必须大于0", status_code=422)
        requested = _number(requested)

        with capacity_store.transaction() as conn:
            existing = self._find_allocation(conn, quote_ref)
            if existing is not None:
                same_terms = (
                    _number(existing["tons"]) == requested
                    and self._slot_matches(conn, existing, slot_code, carrier, shift, vehicle)
                )
                # 幂等：同一报价、同一载量、同一吨数重复确认，返回原载量结果，
                # 包括原结果已受理 / 已派车 / 已撤销的情形，重放不会二次占用。
                if same_terms:
                    return self._allocation_public(
                        conn,
                        existing,
                        idempotent=True,
                        released=existing["status"] == ALLOC_RELEASED,
                    )
                if existing["status"] in ACTIVE_STATUSES:
                    raise CapacityError(
                        "报价编号已被另一笔载量占用",
                        status_code=409,
                        quote_ref=quote_ref,
                        existing_result=existing["result_ref"],
                    )
                raise CapacityError(
                    "该报价已撤销，请使用新的报价编号重新确认",
                    status_code=409,
                    quote_ref=quote_ref,
                )

            slot = self._resolve_slot(
                conn,
                slot_code=slot_code,
                carrier=carrier,
                shift=shift,
                vehicle=vehicle,
                required=requested,
            )
            if slot["status"] != SLOT_QUOTABLE:
                raise CapacityError(
                    f"载量「{slot['slot_code']}」当前不可报价",
                    status_code=409,
                    state=slot["status"],
                )
            reserved = self._reserved(conn, slot["id"])
            available = _number(slot["capacity"]) - reserved
            if requested > available + _EPS:
                raise CapacityError(
                    "申报吨数超过该班次可用余量",
                    status_code=409,
                    requested=requested,
                    available=_number(available),
                    reserved=_number(reserved),
                    capacity=_number(slot["capacity"]),
                )

            now = datetime.now().timestamp()
            result_ref = f"ALLOC-{quote_ref}"
            conn.execute(
                "INSERT INTO capacity_quotations"
                "(quote_ref,slot_id,tons,owner,shipment,vehicle,status,result_ref,created,updated) "
                "VALUES (?,?,?,?,?,?,?,?,?,?)",
                (
                    quote_ref,
                    slot["id"],
                    requested,
                    owner,
                    shipment,
                    None,
                    ALLOC_HELD,
                    result_ref,
                    now,
                    now,
                ),
            )
            allocation = self._find_allocation(conn, quote_ref)
            return self._allocation_public(conn, allocation, idempotent=False)

    # 语义别名，便于不同调用方使用。
    confirm = confirm_quote
    hold = confirm_quote
    claim = confirm_quote
    reserve = confirm_quote

    # ── 撤销 / 受理 / 派车 ──────────────────────────────────────────

    def release_quote(self, quote_ref: str, *, actor: str | None = None) -> dict[str, Any]:
        """撤销报价占用，释放的吨数立即回到班次可用余量。"""
        quote_ref = str(quote_ref or "").strip()
        with capacity_store.transaction() as conn:
            allocation = self._find_allocation(conn, quote_ref)
            if allocation is None:
                raise CapacityError(f"报价「{quote_ref}」没有载量结果", status_code=404)
            if allocation["status"] == ALLOC_RELEASED:
                return self._allocation_public(conn, allocation, idempotent=True, released=True)
            if allocation["status"] == ALLOC_DISPATCHED:
                raise CapacityError("该报价已派车，不能直接撤销", status_code=409)
            conn.execute(
                "UPDATE capacity_quotations SET status=?, updated=? WHERE id=?",
                (ALLOC_RELEASED, datetime.now().timestamp(), allocation["id"]),
            )
            updated = self._find_allocation(conn, quote_ref)
            return self._allocation_public(conn, updated, idempotent=False, released=True)

    revoke_quote = release_quote
    release = release_quote
    cancel_quote = release_quote

    def accept_quote(self, quote_ref: str) -> dict[str, Any]:
        """受理报价（提交受理），载量继续占用，之后由调度分配实际车辆。"""
        with capacity_store.transaction() as conn:
            allocation = self._find_allocation(conn, str(quote_ref or "").strip())
            if allocation is None:
                raise CapacityError(f"报价「{quote_ref}」没有载量结果", status_code=404)
            if allocation["status"] == ALLOC_RELEASED:
                raise CapacityError("该报价已撤销，不能受理", status_code=409)
            if allocation["status"] in (ALLOC_ACCEPTED, ALLOC_DISPATCHED):
                return self._allocation_public(conn, allocation, idempotent=True)
            conn.execute(
                "UPDATE capacity_quotations SET status=?, updated=? WHERE id=?",
                (ALLOC_ACCEPTED, datetime.now().timestamp(), allocation["id"]),
            )
            updated = self._find_allocation(conn, allocation["quote_ref"])
            return self._allocation_public(conn, updated, idempotent=False)

    submit_quote = accept_quote
    accept = accept_quote

    def dispatch_quote(self, quote_ref: str, *, vehicle: str | None = None) -> dict[str, Any]:
        """受理后由调度分配实际车辆，载量转为已派车并保持占用。"""
        quote_ref = str(quote_ref or "").strip()
        with capacity_store.transaction() as conn:
            allocation = self._find_allocation(conn, quote_ref)
            if allocation is None:
                raise CapacityError(f"报价「{quote_ref}」没有载量结果", status_code=404)
            if allocation["status"] == ALLOC_RELEASED:
                raise CapacityError("该报价已撤销，不能派车", status_code=409)
            if allocation["status"] == ALLOC_DISPATCHED:
                if not vehicle or str(vehicle) == str(allocation["vehicle"] or ""):
                    return self._allocation_public(conn, allocation, idempotent=True)
                raise CapacityError("该报价已分配其他实际车辆", status_code=409)
            if allocation["status"] != ALLOC_ACCEPTED:
                raise CapacityError("报价尚未受理，不能分配车辆", status_code=409)
            vehicle = str(vehicle or "").strip()
            if not vehicle:
                raise CapacityError("分配实际车辆时必须提供车辆编号", status_code=422)
            conn.execute(
                "UPDATE capacity_quotations SET status=?, vehicle=?, updated=? WHERE id=?",
                (ALLOC_DISPATCHED, vehicle, datetime.now().timestamp(), allocation["id"]),
            )
            updated = self._find_allocation(conn, quote_ref)
            return self._allocation_public(conn, updated, idempotent=False)

    dispatch = dispatch_quote

    # ── 占用明细 ───────────────────────────────────────────────────

    def list_allocations(
        self,
        *,
        slot_code: str | None = None,
        quote_ref: str | None = None,
        status: str | None = None,
        include_released: bool = False,
    ) -> list[dict[str, Any]]:
        """查看谁已占用某班次余额；并发竞争同一班余额时可据此核对归属。"""
        with capacity_store.transaction() as conn:
            allocations = [
                self._allocation_public(conn, row)
                for row in conn.execute(
                    "SELECT * FROM capacity_quotations ORDER BY id"
                ).fetchall()
            ]
        rows = [
            item
            for item in allocations
            if (slot_code is None or str(slot_code).strip() == item["载量编号"])
            and (quote_ref is None or str(quote_ref).strip() == item["报价编号"])
            and (status is None or str(status).strip() == item["状态"])
            and (include_released or item["状态"] != ALLOC_RELEASED)
        ]
        return rows

    def allocations(self, **kwargs: Any) -> list[dict[str, Any]]:
        return self.list_allocations(**kwargs)

    occupancies = allocations
    holders = allocations

    # ── 内部实现 ───────────────────────────────────────────────────

    @staticmethod
    def _find_slot(conn, slot_code: str | None):
        if slot_code is None:
            return None
        return conn.execute(
            "SELECT * FROM capacity_slots WHERE slot_code=?", (str(slot_code).strip(),)
        ).fetchone()

    @staticmethod
    def _find_allocation(conn, quote_ref: str | None):
        if not quote_ref:
            return None
        return conn.execute(
            "SELECT * FROM capacity_quotations WHERE quote_ref=?", (str(quote_ref).strip(),)
        ).fetchone()

    def _slot_matches(self, conn, allocation, slot_code, carrier, shift, vehicle) -> bool:
        slot = conn.execute(
            "SELECT * FROM capacity_slots WHERE id=?", (allocation["slot_id"],)
        ).fetchone()
        if slot is None:
            return False
        if slot_code is not None and str(slot_code).strip() != slot["slot_code"]:
            return False
        if carrier is not None and str(carrier).strip() != slot["carrier"]:
            return False
        if shift is not None and str(shift).strip() != slot["shift"]:
            return False
        if vehicle is not None and str(vehicle).strip() != slot["vehicle"]:
            return False
        return True

    def _resolve_slot(self, conn, *, slot_code, carrier, shift, vehicle, required: float):
        if slot_code is not None:
            slot = self._find_slot(conn, slot_code)
            if slot is None:
                raise CapacityError(f"载量编号「{slot_code}」不存在", status_code=404)
            # 只能使用同一承运企业同一班次的载量。
            if carrier is not None and str(carrier).strip() != slot["carrier"]:
                raise CapacityError(
                    f"载量「{slot['slot_code']}」属于承运企业「{slot['carrier']}」，不能跨企业报价",
                    status_code=409,
                )
            if shift is not None and str(shift).strip() != slot["shift"]:
                raise CapacityError(
                    f"载量「{slot['slot_code']}」属于发车时段「{slot['shift']}」，不能跨班次报价",
                    status_code=409,
                )
            if vehicle is not None and str(vehicle).strip() != slot["vehicle"]:
                raise CapacityError(
                    f"载量「{slot['slot_code']}」对应车辆「{slot['vehicle']}」，不能跨车辆报价",
                    status_code=409,
                )
            return slot

        if carrier is None or shift is None:
            raise CapacityError(
                "确认报价需提供载量编号，或同时提供承运企业与发车时段",
                status_code=422,
            )
        candidates = conn.execute(
            "SELECT * FROM capacity_slots WHERE carrier=? AND shift=? AND status=? ORDER BY id",
            (str(carrier).strip(), str(shift).strip(), SLOT_QUOTABLE),
        ).fetchall()
        for candidate in candidates:
            if vehicle is not None and str(vehicle).strip() != candidate["vehicle"]:
                continue
            reserved = self._reserved(conn, candidate["id"])
            if candidate["capacity"] - reserved >= required - _EPS:
                return candidate
        raise CapacityError(
            f"承运企业「{carrier}」发车时段「{shift}」没有能接 {required:g} 吨的载量",
            status_code=409,
            requested=required,
        )

    @staticmethod
    def _reserved(conn, slot_id: int) -> float:
        marks = ",".join("?" for _ in ACTIVE_STATUSES)
        value = conn.execute(
            f"SELECT COALESCE(SUM(tons), 0) FROM capacity_quotations "
            f"WHERE slot_id=? AND status IN ({marks})",
            (slot_id, *ACTIVE_STATUSES),
        ).fetchone()[0]
        return _number(float(value or 0))

    def _slot_public(self, conn, slot) -> dict[str, Any]:
        capacity = _number(slot["capacity"])
        reserved = self._reserved(conn, slot["id"])
        available = _number(max(capacity - reserved, 0.0))
        holders = [
            dict(
                报价编号=row["quote_ref"],
                采购员=row["owner"],
                运输单号=row["shipment"],
                申报吨数=_number(row["tons"]),
                状态=row["status"],
            )
            for row in conn.execute(
                "SELECT * FROM capacity_quotations WHERE slot_id=? AND status IN "
                f"({','.join('?' for _ in ACTIVE_STATUSES)}) ORDER BY id",
                (slot["id"], *ACTIVE_STATUSES),
            ).fetchall()
        ]
        return {
            "id": slot["id"],
            "载量编号": slot["slot_code"],
            "slot_code": slot["slot_code"],
            "承运企业": slot["carrier"],
            "carrier": slot["carrier"],
            "发车时段": slot["shift"],
            "shift": slot["shift"],
            "车辆编号": slot["vehicle"],
            "vehicle": slot["vehicle"],
            "发车时间": slot["departure"],
            "departure": slot["departure"],
            "实际车载吨数": capacity,
            "车辆容量": capacity,
            "capacity": capacity,
            "已占载量": reserved,
            "reserved": reserved,
            "可用余量": available,
            "available": available,
            "可报价吨数": available,
            "quotable_tons": available,
            "状态": slot["status"],
            "status": slot["status"],
            "占用明细": holders,
            "holders": holders,
        }

    def _allocation_public(
        self, conn, allocation, *, idempotent: bool = False, released: bool = False
    ) -> dict[str, Any]:
        slot = conn.execute(
            "SELECT * FROM capacity_slots WHERE id=?", (allocation["slot_id"],)
        ).fetchone()
        slot_public = self._slot_public(conn, slot)
        return {
            "id": allocation["id"],
            "载量结果编号": allocation["result_ref"],
            "result_ref": allocation["result_ref"],
            "报价编号": allocation["quote_ref"],
            "quote_ref": allocation["quote_ref"],
            "载量编号": slot["slot_code"],
            "slot_code": slot["slot_code"],
            "承运企业": slot["carrier"],
            "carrier": slot["carrier"],
            "发车时段": slot["shift"],
            "shift": slot["shift"],
            "车辆编号": slot["vehicle"],
            "实际车辆": allocation["vehicle"],
            "vehicle": allocation["vehicle"],
            "申报吨数": _number(allocation["tons"]),
            "tons": _number(allocation["tons"]),
            "采购员": allocation["owner"],
            "owner": allocation["owner"],
            "运输单号": allocation["shipment"],
            "shipment": allocation["shipment"],
            "状态": allocation["status"],
            "status": allocation["status"],
            "实际车载吨数": slot_public["实际车载吨数"],
            "车辆容量": slot_public["车辆容量"],
            "capacity": slot_public["车辆容量"],
            "已占载量": slot_public["已占载量"],
            "reserved": slot_public["已占载量"],
            "可用余量": slot_public["可用余量"],
            "available": slot_public["可用余量"],
            "可报价吨数": slot_public["可报价吨数"],
            "quotable_tons": slot_public["可报价吨数"],
            "占用时间": _now_text(allocation["created"]),
            "更新时间": _now_text(allocation["updated"]),
            "幂等重放": idempotent,
            "idempotent": idempotent,
            "已撤销": released,
        }


capacity_service = CapacityService()

# 兼容不同命名的导入。
CapacityLedgerService = CapacityService
CapacityAllocationService = CapacityService
