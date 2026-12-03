"""班次剩余运力接口：筛选可报价载量、确认/撤销报价、受理派车与占用明细。"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter
from pydantic import AliasChoices, BaseModel, ConfigDict, Field

from app.services.capacity import CapacityError, capacity_service

router = APIRouter(prefix="/api/capacity", tags=["班次运力"])


def _aliases(name: str, *english: str) -> AliasChoices:
    return AliasChoices(name, *english)


class SlotInput(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    slot_code: str = Field(
        validation_alias=_aliases("载量编号", "slot_code"), serialization_alias="载量编号"
    )
    carrier: str = Field(
        validation_alias=_aliases("承运企业", "carrier"), serialization_alias="承运企业"
    )
    shift: str = Field(
        validation_alias=_aliases("发车时段", "shift"), serialization_alias="发车时段"
    )
    vehicle: str = Field(
        validation_alias=_aliases("车辆编号", "vehicle"), serialization_alias="车辆编号"
    )
    capacity: float = Field(
        gt=0,
        validation_alias=_aliases("车辆容量", "capacity", "实际车载吨数"),
        serialization_alias="车辆容量",
    )
    departure: str | None = Field(
        default=None,
        validation_alias=_aliases("发车时间", "departure"),
        serialization_alias="发车时间",
    )
    status: str = Field(
        default="可报价",
        validation_alias=_aliases("状态", "status"),
        serialization_alias="状态",
    )


class CapacityInput(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    capacity: float = Field(
        gt=0,
        validation_alias=_aliases("车辆容量", "capacity", "实际车载吨数"),
        serialization_alias="车辆容量",
    )

    def value(self) -> float:
        return self.capacity


class QuoteInput(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    quote_ref: str = Field(
        validation_alias=_aliases("报价编号", "quote_ref", "quote_id", "reference"),
        serialization_alias="报价编号",
    )
    tons: float = Field(
        gt=0,
        validation_alias=_aliases("申报吨数", "tons", "declared_tons", "requested_tons"),
        serialization_alias="申报吨数",
    )
    slot_code: str | None = Field(
        default=None,
        validation_alias=_aliases("载量编号", "slot_code"),
        serialization_alias="载量编号",
    )
    carrier: str | None = Field(
        default=None,
        validation_alias=_aliases("承运企业", "carrier"),
        serialization_alias="承运企业",
    )
    shift: str | None = Field(
        default=None,
        validation_alias=_aliases("发车时段", "shift"),
        serialization_alias="发车时段",
    )
    vehicle: str | None = Field(
        default=None,
        validation_alias=_aliases("车辆编号", "vehicle"),
        serialization_alias="车辆编号",
    )
    owner: str | None = Field(
        default=None,
        validation_alias=_aliases("采购员", "owner", "buyer"),
        serialization_alias="采购员",
    )
    shipment: str | None = Field(
        default=None,
        validation_alias=_aliases("运输单号", "shipment", "shipment_id"),
        serialization_alias="运输单号",
    )


class QuoteAction(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    action: str = Field(
        validation_alias=_aliases("action", "动作"), serialization_alias="动作"
    )
    vehicle: str | None = Field(
        default=None,
        validation_alias=_aliases("车辆编号", "vehicle"),
        serialization_alias="车辆编号",
    )


@router.get("/slots")
def list_slots(
    carrier: str | None = None,
    shift: str | None = None,
    vehicle: str | None = None,
    min_tons: float | None = None,
    承运企业: str | None = None,
    发车时段: str | None = None,
    车辆编号: str | None = None,
    可接吨数: float | None = None,
    include_inactive: bool = False,
) -> dict[str, Any]:
    """可报价载量清单：按发车时段 / 承运企业 / 车辆筛选，只暴露当班真实余量。"""
    items = capacity_service.quote_catalog(
        carrier=carrier or 承运企业,
        shift=shift or 发车时段,
        vehicle=vehicle or 车辆编号,
        min_tons=min_tons if min_tons is not None else 可接吨数,
        include_inactive=include_inactive,
    )
    return {"items": items, "total": len(items)}


# 载量清单的语义别名。
@router.get("/loads")
def list_loads(
    carrier: str | None = None,
    shift: str | None = None,
    vehicle: str | None = None,
    min_tons: float | None = None,
    承运企业: str | None = None,
    发车时段: str | None = None,
    车辆编号: str | None = None,
    可接吨数: float | None = None,
) -> dict[str, Any]:
    return list_slots(
        carrier, shift, vehicle, min_tons, 承运企业, 发车时段, 车辆编号, 可接吨数
    )


@router.get("/available")
def list_available(
    carrier: str | None = None,
    shift: str | None = None,
    vehicle: str | None = None,
    min_tons: float | None = None,
) -> dict[str, Any]:
    return list_slots(carrier, shift, vehicle, min_tons, None, None, None, None)


@router.get("/slots/{slot_code}")
def get_slot(slot_code: str) -> dict[str, Any]:
    slot = capacity_service.get_slot(slot_code)
    if slot is None:
        raise CapacityError(f"载量编号「{slot_code}」不存在", status_code=404)
    return slot


@router.get("/slots/{slot_code}/remaining")
def get_remaining(slot_code: str) -> dict[str, Any]:
    slot = capacity_service.get_slot(slot_code)
    if slot is None:
        raise CapacityError(f"载量编号「{slot_code}」不存在", status_code=404)
    return {
        "载量编号": slot["载量编号"],
        "承运企业": slot["承运企业"],
        "发车时段": slot["发车时段"],
        "车辆容量": slot["车辆容量"],
        "已占载量": slot["已占载量"],
        "可用余量": slot["可用余量"],
        "可报价吨数": slot["可报价吨数"],
    }


@router.post("/slots", status_code=201)
def create_slot(payload: SlotInput) -> dict[str, Any]:
    values = payload.model_dump(by_alias=True)
    return capacity_service.create_slot(
        slot_code=values["载量编号"],
        carrier=values["承运企业"],
        shift=values["发车时段"],
        vehicle=values["车辆编号"],
        capacity=values["车辆容量"],
        departure=values.get("发车时间"),
        status=values.get("状态") or "可报价",
    )


@router.patch("/slots/{slot_code}")
@router.put("/slots/{slot_code}")
def update_slot(slot_code: str, payload: CapacityInput) -> dict[str, Any]:
    return capacity_service.update_capacity(slot_code, payload.value())


@router.get("/allocations")
@router.get("/occupancies")
def list_allocations(
    slot_code: str | None = None,
    quote_ref: str | None = None,
    status: str | None = None,
    include_released: bool = False,
    载量编号: str | None = None,
    报价编号: str | None = None,
) -> dict[str, Any]:
    """占用明细：并发竞争同一班余额时，可查到采购员、运输单号与申报吨数。"""
    items = capacity_service.allocations(
        slot_code=slot_code or 载量编号,
        quote_ref=quote_ref or 报价编号,
        status=status,
        include_released=include_released,
    )
    return {"items": items, "total": len(items)}


@router.post("/quotes")
@router.post("/confirmations")
def confirm_quote(payload: QuoteInput) -> dict[str, Any]:
    """报价确认：把申报吨数关联到可报价载量清单并占用同班余量。"""
    values = payload.model_dump(by_alias=True)
    return capacity_service.confirm_quote(
        quote_ref=values["报价编号"],
        tons=values["申报吨数"],
        slot_code=values.get("载量编号"),
        carrier=values.get("承运企业"),
        shift=values.get("发车时段"),
        vehicle=values.get("车辆编号"),
        owner=values.get("采购员"),
        shipment=values.get("运输单号"),
    )


@router.get("/quotes/{quote_ref}")
def get_quote(quote_ref: str) -> dict[str, Any]:
    items = capacity_service.allocations(quote_ref=quote_ref, include_released=True)
    if not items:
        raise CapacityError(f"报价「{quote_ref}」没有载量结果", status_code=404)
    return items[0]


@router.post("/quotes/{quote_ref}/actions")
def run_quote_action(quote_ref: str, payload: QuoteAction) -> dict[str, Any]:
    action = payload.action.strip()
    if action in ("撤销", "撤销报价", "释放", "撤回", "release", "revoke"):
        return capacity_service.release_quote(quote_ref)
    if action in ("受理", "提交受理", "接受", "accept"):
        return capacity_service.accept_quote(quote_ref)
    if action in ("派车", "分配车辆", "下发调度", "dispatch"):
        return capacity_service.dispatch_quote(quote_ref, vehicle=payload.vehicle)
    raise CapacityError(f"动作「{action}」不属于班次运力可执行范围", status_code=422)


# 与既有动作接口并行的便捷入口。
@router.post("/quotes/{quote_ref}/release")
@router.post("/quotes/{quote_ref}/revoke")
def release_quote(quote_ref: str) -> dict[str, Any]:
    return capacity_service.release_quote(quote_ref)


@router.post("/quotes/{quote_ref}/accept")
def accept_quote(quote_ref: str) -> dict[str, Any]:
    return capacity_service.accept_quote(quote_ref)


@router.post("/quotes/{quote_ref}/dispatch")
def dispatch_quote(quote_ref: str, payload: QuoteAction) -> dict[str, Any]:
    return capacity_service.dispatch_quote(quote_ref, vehicle=payload.vehicle)
