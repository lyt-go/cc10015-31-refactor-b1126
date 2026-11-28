"""采样记录领域服务：采样入库时自动联动样品登记模块创建或更新对应样品记录。

采样受理资格统一收拢到 work_eligibility：采样单实际引用的站位已布设即可直接采样，
不额外要求先办开工；被正式跳过的站位不再受理。受理结果同时回写采样单和站位记录。
"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.services.work_eligibility import (
    WORKFLOW_LOCK,
    accept_sampling,
    apply_receipt,
    build_receipt,
    refresh_station_handover,
    resolve_receipt_station,
    sampling_eligibility,
    sampling_receipt_view,
    sync_receipt_to_station,
)
from app.store import store


class SamplingRecordService(BaseModuleService):
    MODULE = "sampling_record"
    ENTITY = "采样单"
    OPERATION_TERM = "记录采样"
    LIST_FIELDS = ["采样站位", "采样深度", "样品类型", "样品编号", "采样器型号", "采样人", "采样时间", "备注说明"]
    REQUIRED_FIELDS = ["采样站位", "采样深度", "样品类型"]
    STATUS_ORDER = ["待采样", "已采样", "已入库", "已废弃"]
    ACTION_RULES = {"记录采样": "已采样", "样品入库": "已入库", "废弃样品": "已废弃"}
    NEGATIVE_ACTIONS = ["废弃样品"]

    def run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        # 采样受理与站位跳过线性化，交接时不会出现半截结果。
        with WORKFLOW_LOCK:
            entry = store.find(self.MODULE, entry_id)
            if entry is None:
                return None, f"{self.ENTITY} {entry_id} 不存在或已归档"

            target = self.ACTION_RULES.get(action)
            if target is None:
                return None, f"动作「{action}」不属于{self.MODULE}可执行范围"

            # 幂等检查：保留原接口对已办采样的重复提交判定。
            # 应答中断后重试同一请求时，受理结果已写在采样单和站位记录上，
            # 调用方可经受理结果回查；重复提交本身仍被拒绝，不会产生第二张有效采样单。
            idempotent_key = f"{self.MODULE}:{entry_id}:{action}"
            if store.is_idempotent(idempotent_key):
                receipt = entry.get("受理结果") or entry.get("sampling_receipt") or {}
                if receipt and receipt.get("valid"):
                    # 已受理但应答中断：补同步到实际站位，回执本身不重建。
                    receipt_station, _ = resolve_receipt_station(receipt)
                    if receipt_station is not None:
                        sync_receipt_to_station(receipt_station, receipt)
                if receipt:
                    return None, (
                        f"动作「{action}」已执行，请勿重复操作；"
                        f"受理单 {receipt.get('receipt_id')} {receipt.get('status')}"
                    )
                return None, f"动作「{action}」已执行，请勿重复操作"

            # 采样前验证对应站位：始终按采样单实际引用的站位核验。
            if action == "记录采样":
                receipt = entry.get("受理结果") or entry.get("sampling_receipt")
                if receipt and not receipt.get("valid"):
                    # 已有明确未受理结果（例如站位先被跳过），不再重复受理。
                    return None, (
                        f"动作「{action}」未受理："
                        f"{receipt.get('reason') or receipt.get('note')}"
                    )
                if receipt and receipt.get("valid"):
                    # 已受理：应答中断时站位侧可能还没收到结果，
                    # 按回执绑定的实际站位补同步，仍沿用同一张受理单。
                    receipt_station, _ = resolve_receipt_station(receipt)
                    if receipt_station is not None:
                        sync_receipt_to_station(receipt_station, receipt)
                    store.mark_idempotent(idempotent_key)
                    return None, (
                        f"动作「{action}」已执行，请勿重复操作"
                        f"；受理单 {receipt.get('receipt_id')} {receipt.get('status')}"
                    )
                if str(entry.get("status") or "") in ("已采样", "已入库", "已废弃"):
                    # 旧记录已完成采样（例如应答中断前已写入），再次提交按重复处理，
                    # 不重新受理，也不产生第二张有效采样单。
                    store.mark_idempotent(idempotent_key)
                    return None, f"动作「{action}」已执行，请勿重复操作"

                station, error = sampling_eligibility(entry)
                if error:
                    if station is not None and station.get("status") == "已跳过":
                        # 被正式跳过的站位：给这个旧请求落一份明确未受理结果。
                        invalid = build_receipt(entry, station, valid=False, reason=error)
                        apply_receipt(entry, station, invalid)
                    return None, error

                # 先受理后跳过：跳过会引用这份回执；先跳过则上面直接拒绝。
                accept_sampling(entry, station)
                store.mark_idempotent(idempotent_key)

            entry["status"] = target
            entry["pending"] = target in ("待采样", "已采样")
            entry["abnormal"] = action in self.NEGATIVE_ACTIONS

            # 标记幂等
            store.mark_idempotent(idempotent_key)

            # 样品入库后自动联动样品登记模块
            if action == "样品入库":
                self._sync_to_registry(entry)

            # 废弃样品后原受理凭据不再有效，交接依据随之更新。
            if action == "废弃样品":
                receipt = entry.get("受理结果") or entry.get("sampling_receipt")
                if receipt and receipt.get("valid"):
                    invalid = dict(receipt)
                    invalid["valid"] = False
                    invalid["reusable"] = False
                    invalid["status"] = "已失效"
                    invalid["reason"] = "采样单已废弃，原受理凭据不再有效"
                    invalid["note"] = "采样单已废弃，需从待办重新安排"
                    station, _ = resolve_receipt_station(invalid)
                    apply_receipt(entry, station, invalid)

            if action == "记录采样":
                refresh_station_handover(store.find(self.MODULE, entry_id))

            return entry, f"{self.ENTITY}已{action}"

    def get_receipt(self, entry_id: int) -> dict[str, Any] | None:
        """回查采样受理结果：领队重试时据此判断能否沿用。"""
        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return None
        return sampling_receipt_view(entry)

    def _sync_to_registry(self, entry: dict[str, Any]) -> None:
        """采样入库后自动在样品登记中创建或更新记录。"""
        sample_no = entry.get("样品编号", "")
        sample_type = entry.get("样品类型", "")
        station = entry.get("采样站位", "")

        # 查找是否已存在
        existing = store.find_one_by("sample_registry", "样品编号", sample_no)
        if existing:
            existing["status"] = "已登记"
            existing["pending"] = True
            existing["synced_from"] = "sampling_record"
        else:
            rows = store.rows("sample_registry")
            new_id = max((int(r.get("id", 0)) for r in rows), default=0) + 1
            new_entry = {
                "id": new_id,
                "样品编号": sample_no,
                "样品类型": sample_type,
                "采集站位": station,
                "保存方式": "待确认",
                "存放位置": "待分配",
                "登记人": entry.get("采样人", ""),
                "登记日期": entry.get("采样时间", ""),
                "备注说明": "由采样记录自动创建",
                "status": "待登记",
                "pending": True,
                "abnormal": False,
                "synced_from": "sampling_record",
            }
            rows.append(new_entry)
