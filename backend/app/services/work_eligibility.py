"""作业资格核验：把站位作业与采样受理散落在各模块的判定收拢到一处。

规则概要：
- 开工（开始作业）仍按现有海况和布设人可用性判断；
- 站位已布设或已作业时，普通采样可直接受理，不额外要求先办开工；
- 采样核验始终使用采样单实际引用的那一条站位记录，
  同号但未布设的站位不能借用已布设站位或已受理采样的回执；
- 站位被正式跳过以后，不再受理新的采样；
- 每个采样请求最多只有一份明确的受理结果（有效或未受理）。
"""
from __future__ import annotations

import threading
from datetime import datetime
from typing import Any

from app.store import store

# 采样受理与站位跳过必须线性化：先受理后跳过 -> 沿用原水样；
# 先跳过再受理 -> 旧请求只能得到一份未受理结果，需从待办重新安排。
WORKFLOW_LOCK = threading.RLock()

SAMPLING_MODULE = "sampling_record"
STATION_MODULE = "station_deploy"

SAMPLING_STATION_STATUSES = ("已布设", "已作业")
SKIPPED_STATUS = "已跳过"


def text(value: Any) -> str:
    return str(value or "").strip()


def _linked_station_id(row: dict[str, Any]) -> int | None:
    for key in ("站位记录ID", "站位ID", "station_id", "station_record_id"):
        value = row.get(key)
        if value in (None, ""):
            continue
        try:
            return int(str(value))
        except (TypeError, ValueError):
            continue
    return None


def _row_cruise(row: dict[str, Any]) -> str:
    return text(row.get("航次编号") or row.get("cruise_no") or row.get("航次"))


def resolve_station_rows(entry: dict[str, Any]) -> tuple[list[dict[str, Any]], str | None]:
    """定位采样单实际引用的站位记录。

    单号（站位记录ID）优先；没有单号时按站位编号唯一匹配。
    同号站位出现在不同航次、无法唯一对应时拒绝核验，避免借用别人的回执。
    """
    station_code = text(entry.get("采样站位"))
    linked_id = _linked_station_id(entry)
    if linked_id is not None:
        station = store.find(STATION_MODULE, linked_id)
        if station is None:
            return [], f"采样站位「{station_code}」未在站位布设中登记"
        if station_code and text(station.get("站位编号")) != station_code:
            return [], (
                f"采样站位「{station_code}」与实际引用的站位记录"
                f"{linked_id}（{text(station.get('站位编号'))}）不一致"
            )
        return [station], None

    if not station_code:
        return [], "采样单未填写采样站位，无法核验采样资格"

    station_rows = store.find_by(STATION_MODULE, "站位编号", station_code)
    if not station_rows:
        return [], f"采样站位「{station_code}」未在站位布设中登记"

    if len(station_rows) > 1:
        cruise_no = _row_cruise(entry)
        if cruise_no:
            matched = [row for row in station_rows if _row_cruise(row) == cruise_no]
            if len(matched) == 1:
                return matched, None
        return [], (
            f"采样站位「{station_code}」存在多条站位记录，"
            "无法确定实际引用的站位，不能借用同号站位的采样回执"
        )

    return station_rows, None


def sampling_eligibility(entry: dict[str, Any]) -> tuple[dict[str, Any] | None, str | None]:
    """采样受理资格：站位需实际已布设或已作业，正式跳过的站位不再受理。"""
    station_rows, error = resolve_station_rows(entry)
    if error:
        return None, error
    station = station_rows[0]
    status = text(station.get("status"))
    station_code = text(station.get("站位编号")) or text(entry.get("采样站位"))
    if status == SKIPPED_STATUS:
        return station, f"采样站位「{station_code}」已正式跳过，不再受理新的采样"
    if status not in SAMPLING_STATION_STATUSES:
        return station, f"采样站位「{station_code}」尚未布设，无法采样"
    return station, None


# 便于其他模块按业务语义调用
check_sampling_eligibility = sampling_eligibility


def station_start_work_eligibility(station: dict[str, Any]) -> str | None:
    """开工资格：保持原有海况与人员规则，不因已有采样回执而放行。"""
    weather_rows = store.rows("weather_obs")
    severe_weather = any(r.get("status") == "恶劣海况" for r in weather_rows)
    if severe_weather:
        return "当前存在恶劣海况标记，无法开始站位作业"

    deployer = text(station.get("布设人"))
    if deployer:
        crew_rows = store.find_by("crew_schedule", "队员姓名", deployer)
        for crew in crew_rows:
            if crew.get("unavailable") or crew.get("diving_aborted"):
                return f"布设人「{deployer}」当前不可用（受排班/潜水中止影响）"
    return None


check_station_start_work = station_start_work_eligibility


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def build_receipt(
    entry: dict[str, Any],
    station: dict[str, Any] | None,
    *,
    valid: bool,
    reason: str = "",
) -> dict[str, Any]:
    """构造采样受理结果。受理单号按采样单固定，重试不会产生第二张有效结果。"""
    try:
        entry_id = int(entry.get("id", 0))
    except (TypeError, ValueError):
        entry_id = 0
    receipt: dict[str, Any] = {
        "receipt_id": f"SAMR-{entry_id:04d}",
        "request_key": f"{SAMPLING_MODULE}:{entry_id}:记录采样",
        "sampling_record_id": entry.get("id"),
        "sample_no": text(entry.get("样品编号")),
        "sample_type": text(entry.get("样品类型")),
        "station_record_id": station.get("id") if station else None,
        "station_code": text(entry.get("采样站位")),
        "recorded_at": _now(),
        "valid": bool(valid),
        "status": "已受理" if valid else "未受理",
        "reusable": bool(valid),
    }
    if valid:
        receipt["station_status_at_accept"] = text((station or {}).get("status"))
        receipt["note"] = "采样已受理，凭据可继续用于原作业"
    else:
        receipt["reason"] = reason or "站位在采样受理前已正式跳过"
        receipt["note"] = "采样未受理，需从待办重新安排"
    return receipt


def _same_code_station_count(station: dict[str, Any]) -> int:
    code = text(station.get("站位编号"))
    if not code:
        return 0
    return len(store.find_by(STATION_MODULE, "站位编号", code))


def _same_code_unique(station: dict[str, Any]) -> bool:
    """站位编号在全库唯一时，同号的另一航次点位也不可能存在。"""
    return _same_code_station_count(station) == 1


def row_refers_to_station(row: dict[str, Any], station: dict[str, Any]) -> bool:
    """判断一条采样单是否实际引用这条站位记录。"""
    linked_id = _linked_station_id(row)
    if linked_id is not None:
        try:
            return linked_id == int(station.get("id"))
        except (TypeError, ValueError):
            return False
    if text(row.get("采样站位")) != text(station.get("站位编号")):
        return False
    # 同号站位无法仅凭编号判断归属时，只接受航次也一致的记录。
    if not _same_code_unique(station):
        row_cruise = _row_cruise(row)
        station_cruise = _row_cruise(station)
        return bool(row_cruise and station_cruise and row_cruise == station_cruise)
    return True


def receipt_refers_to_station(receipt: dict[str, Any], station: dict[str, Any]) -> bool:
    """采样回执必须绑定到实际受理时的站位记录，同号站位不得借用。"""
    station_id = receipt.get("station_record_id")
    if station_id not in (None, ""):
        try:
            return int(station_id) == int(station.get("id"))
        except (TypeError, ValueError):
            return False
    if text(receipt.get("station_code")) != text(station.get("站位编号")):
        return False
    return _same_code_unique(station)


RECORDED_STATUSES = ("已采样", "已入库")
DISCARDED_STATUS = "已废弃"


def derive_receipt_from_recorded(
    entry: dict[str, Any], station: dict[str, Any]
) -> dict[str, Any]:
    """为既有已办采样补记受理结果（应答中断前已写入采样、但未落回执）。

    只用于已经完成采样的记录；待采样请求必须走正常受理核验。
    """
    receipt = build_receipt(entry, station, valid=True)
    # 补记发生在跳过之后时，受理时间是采样记录时间，不是当前站位状态。
    receipt.pop("station_status_at_accept", None)
    receipt["derived_from_status"] = text(entry.get("status"))
    receipt["note"] = "采样在应答中断前已记录，按既有已办采样补记受理结果"
    return receipt


def recorded_without_receipt(entry: dict[str, Any]) -> bool:
    status = text(entry.get("status"))
    if status not in RECORDED_STATUSES:
        return False
    return not (entry.get("受理结果") or entry.get("sampling_receipt"))


def _receipt_summary(receipt: dict[str, Any], row: dict[str, Any]) -> dict[str, Any]:
    return {
        "receipt_id": receipt.get("receipt_id"),
        "sampling_record_id": row.get("id"),
        "sample_no": receipt.get("sample_no") or text(row.get("样品编号")),
        "sample_type": receipt.get("sample_type") or text(row.get("样品类型")),
        "valid": bool(receipt.get("valid")),
        "status": receipt.get("status"),
        "reusable": bool(receipt.get("valid")),
        "station_record_id": receipt.get("station_record_id"),
        "station_code": receipt.get("station_code"),
        "note": receipt.get("note"),
        "reason": receipt.get("reason"),
        "derived_from_status": receipt.get("derived_from_status"),
    }


def _upsert_station_receipt(station: dict[str, Any], receipt: dict[str, Any]) -> None:
    receipts = station.setdefault("sampling_receipts", [])
    for index, existing in enumerate(receipts):
        if existing.get("receipt_id") == receipt.get("receipt_id"):
            receipts[index] = dict(receipt)
            break
    else:
        receipts.append(dict(receipt))
    station["last_sampling_receipt"] = dict(receipt)


def apply_receipt(
    entry: dict[str, Any],
    station: dict[str, Any] | None,
    receipt: dict[str, Any],
) -> None:
    """把唯一的受理结果写回采样单，并同步给实际引用的站位记录。"""
    stored = dict(receipt)
    entry["受理结果"] = stored
    entry["sampling_receipt"] = dict(stored)
    entry["receipt_id"] = stored.get("receipt_id")
    entry["accepted"] = bool(stored.get("valid"))

    if station is None:
        return
    _upsert_station_receipt(station, stored)
    station["采样受理结果"] = dict(stored)
    summary = build_handover_summary(station)
    # 站位级标记取所有实际绑定回执的汇总，避免后到的未受理结果覆盖已受理事实。
    station["sampling_accepted"] = bool(summary.get("can_reuse_sampling"))
    station["handover"] = summary
    station["handover_conflict"] = bool(summary.get("conflict"))


def resolve_receipt_station(receipt: dict[str, Any]) -> tuple[dict[str, Any] | None, str | None]:
    """按回执绑定的站位记录ID找回实际站位；找不到不猜测同号记录。"""
    station_id = receipt.get("station_record_id")
    if station_id in (None, ""):
        return None, None
    try:
        station = store.find(STATION_MODULE, int(station_id))
    except (TypeError, ValueError):
        return None, None
    return station, None


def sync_receipt_to_station(station: dict[str, Any], receipt: dict[str, Any]) -> None:
    """把已确定的受理结果补同步到实际站位，不新增回执。"""
    if not receipt_refers_to_station(receipt, station):
        return
    _upsert_station_receipt(station, receipt)
    station["采样受理结果"] = dict(receipt)
    summary = build_handover_summary(station)
    station["sampling_accepted"] = bool(summary.get("can_reuse_sampling"))
    station["handover"] = summary
    station["handover_conflict"] = bool(summary.get("conflict"))


def accept_sampling(
    entry: dict[str, Any], station: dict[str, Any]
) -> dict[str, Any]:
    """受理一次采样；调用方需持有 WORKFLOW_LOCK 并已完成资格核验。"""
    receipt = build_receipt(entry, station, valid=True)
    apply_receipt(entry, station, receipt)
    return receipt


def build_handover_summary(station: dict[str, Any]) -> dict[str, Any]:
    """生成交接依据：列出实际绑定到该站位的有效/未受理采样与待办。"""
    station_code = text(station.get("站位编号"))
    station_status = text(station.get("status"))
    accepted: list[dict[str, Any]] = []
    invalid: list[dict[str, Any]] = []
    pending: list[dict[str, Any]] = []

    for row in store.rows(SAMPLING_MODULE):
        if not row_refers_to_station(row, station):
            continue
        receipt = row.get("受理结果") or row.get("sampling_receipt")
        if receipt:
            if receipt.get("valid") and receipt_refers_to_station(receipt, station):
                summary = _receipt_summary(receipt, row)
                summary["reusable"] = True
                accepted.append(summary)
                continue
            if not receipt.get("valid"):
                invalid.append(_receipt_summary(receipt, row))
        elif recorded_without_receipt(row):
            # 旧记录已在应答中断前完成采样，交接时按已办采样处理。
            summary = _receipt_summary(derive_receipt_from_recorded(row, station), row)
            summary["derived_from_status"] = text(row.get("status"))
            summary["reusable"] = True
            accepted.append(summary)
            continue
        if text(row.get("status")) == "待采样":
            pending.append({
                "sampling_record_id": row.get("id"),
                "sample_no": text(row.get("样品编号")),
                "sample_type": text(row.get("样品类型")),
                "station_code": text(row.get("采样站位")),
                "status": row.get("status"),
                "action": "从待办重新安排",
            })

    can_reuse = bool(accepted)
    if can_reuse:
        if station_status == SKIPPED_STATUS:
            decision = "领取原水样"
            message = "采样在站位跳过前已经受理，凭据有效，可继续用于原作业并领取原水样"
        else:
            decision = "沿用原采样凭据"
            message = "采样已受理，凭据有效，可继续用于原作业"
    elif station_status == SKIPPED_STATUS:
        decision = "从待办重新安排"
        message = "站位在采样受理前已正式跳过，没有有效采样结果，需从待办重新安排"
    else:
        decision = "等待采样"
        message = "尚无有效的采样受理结果"

    return {
        "station_record_id": station.get("id"),
        "station_code": station_code,
        "station_status": station_status,
        "basis": "sampling_accepted" if can_reuse else "no_accepted_sampling",
        "can_reuse_sampling": can_reuse,
        "reusable": can_reuse,
        "can_continue_original_work": can_reuse,
        "requires_reboarding": not can_reuse,
        "decision": decision,
        "message": message,
        "accepted_receipts": accepted,
        "invalid_receipts": invalid,
        "pending_sampling_records": pending,
        "conflict": can_reuse and station_status == SKIPPED_STATUS,
    }


def handle_station_skip(station: dict[str, Any]) -> dict[str, Any]:
    """站位正式跳过：引用已办采样；未受理的旧请求落一份明确结果。

    调用方需持有 WORKFLOW_LOCK，并已把站位状态改为“已跳过”。
    """
    accepted_ids: list[str] = []
    accepted_record_ids: list[Any] = []
    pending_invalid: list[tuple[dict[str, Any], dict[str, Any]]] = []

    for row in store.rows(SAMPLING_MODULE):
        if not row_refers_to_station(row, station):
            continue
        receipt = row.get("受理结果") or row.get("sampling_receipt")
        if receipt and receipt.get("valid") and receipt_refers_to_station(receipt, station):
            accepted_ids.append(receipt.get("receipt_id"))
            accepted_record_ids.append(row.get("id"))
            continue
        if receipt and not receipt.get("valid"):
            # 已经落过明确结果，不重复生成。
            continue
        if not receipt and recorded_without_receipt(row):
            # 已办采样但没有回执：跳过时补记并把受理单交给站位。
            derived = derive_receipt_from_recorded(row, station)
            accepted_ids.append(derived.get("receipt_id"))
            accepted_record_ids.append(row.get("id"))
            pending_invalid.append((row, derived))
            continue
        # 尚未形成受理结果的采样请求（只对真正待采样的请求落未受理结果）
        # 在跳过时落一份明确的未受理结果，之后不再翻转。
        if not receipt and text(row.get("status")) == "待采样":
            pending_invalid.append((row, build_receipt(
                row,
                station,
                valid=False,
                reason="站位在采样受理前已正式跳过",
            )))

    for row, invalid in pending_invalid:
        apply_receipt(row, station, invalid)

    summary = build_handover_summary(station)
    station["skip_sampling_reference"] = {
        "receipt_ids": [item for item in accepted_ids if item],
        "sampling_record_ids": accepted_record_ids,
        "can_reuse_sampling": summary.get("can_reuse_sampling", False),
        "decision": summary.get("decision"),
        "message": summary.get("message"),
    }
    station["skip_referenced_sampling"] = bool(accepted_ids)
    station["skip_has_valid_sampling"] = bool(accepted_ids)
    station["handover"] = summary
    station["handover_conflict"] = bool(summary.get("conflict"))
    return summary


def refresh_station_handover(entry: dict[str, Any]) -> None:
    """采样单状态变化后刷新实际引用站位的交接依据。"""
    station_rows, _ = resolve_station_rows(entry)
    if not station_rows:
        return
    station = station_rows[0]
    summary = build_handover_summary(station)
    station["sampling_accepted"] = bool(summary.get("can_reuse_sampling"))
    station["handover"] = summary
    station["handover_conflict"] = bool(summary.get("conflict"))


def sampling_receipt_view(entry: dict[str, Any]) -> dict[str, Any]:
    """回查采样受理结果：领队重试时以这里记录的实际受理情况为准。"""
    receipt = entry.get("受理结果") or entry.get("sampling_receipt")
    if not receipt and recorded_without_receipt(entry):
        station_rows, _ = resolve_station_rows(entry)
        if station_rows:
            receipt = derive_receipt_from_recorded(entry, station_rows[0])
    if not receipt:
        # 没有锁定结果时按实际引用的站位给出当前受理资格，不凭同号站位推断。
        station, error = sampling_eligibility(entry)
        return {
            "sampling_record_id": entry.get("id"),
            "sample_no": text(entry.get("样品编号")),
            "station_code": text(entry.get("采样站位")),
            "station_record_id": station.get("id") if station else None,
            "had_result": False,
            "valid": False,
            "reusable": False,
            "status": "尚无受理结果",
            "eligible_now": bool(station is not None and error is None),
            "reason": error or "采样请求尚未形成明确的受理结果",
        }

    view = dict(receipt)
    view["had_result"] = True
    station_rows, _ = resolve_station_rows(entry)
    station = station_rows[0] if station_rows else None

    if view.get("valid"):
        view["reusable"] = True
        view["can_continue_original_work"] = True
        if station is not None and text(station.get("status")) == SKIPPED_STATUS:
            view["station_skipped_after_accept"] = True
            view["note"] = "站位已跳过，但采样在跳过前已受理，可继续用于原作业并领取原水样"
        else:
            view["note"] = "采样已受理，凭据可继续用于原作业"
    else:
        view["reusable"] = False
        view["can_continue_original_work"] = False
        view.setdefault("note", "采样未受理，需从待办重新安排")
    return view
