"""站位布设领域服务：布设站位需校验航次计划状态、气象海况和人员可用性。

开工仍按现有海况和布设人可用性判断；站位跳过时引用已办采样，
并把交接依据（能否沿用该次采样凭据）写回站位记录。
"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.services.work_eligibility import (
    WORKFLOW_LOCK,
    build_handover_summary,
    handle_station_skip,
    station_start_work_eligibility,
)
from app.store import store


class StationDeployService(BaseModuleService):
    MODULE = "station_deploy"
    ENTITY = "站位记录"
    OPERATION_TERM = "确认站位"
    LIST_FIELDS = ["站位编号", "经纬度坐标", "水深数据", "采样类型", "计划作业时间", "实际作业时间", "布设人", "备注说明"]
    REQUIRED_FIELDS = ["站位编号", "经纬度坐标", "水深数据"]
    STATUS_ORDER = ["待布设", "已布设", "已作业", "已跳过"]
    ACTION_RULES = {"确认站位": "已布设", "开始作业": "已作业", "跳过站位": "已跳过"}
    NEGATIVE_ACTIONS = ["跳过站位"]

    def run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        # 采样受理与站位跳过在同一把锁内线性化，保证交接时结果明确。
        with WORKFLOW_LOCK:
            entry = store.find(self.MODULE, entry_id)
            if entry is None:
                return None, f"{self.ENTITY} {entry_id} 不存在或已归档"

            target = self.ACTION_RULES.get(action)
            if target is None:
                return None, f"动作「{action}」不属于{self.MODULE}可执行范围"

            # 幂等检查
            idempotent_key = f"{self.MODULE}:{entry_id}:{action}"
            if store.is_idempotent(idempotent_key):
                return None, f"动作「{action}」已执行，请勿重复操作"

            # 站位布设前置条件：检查航次计划是否已批准
            if action == "确认站位":
                cruise_rows = store.rows("cruise_plan")
                if not any(r.get("status") == "已批准" for r in cruise_rows):
                    return None, "航次计划尚未批准，无法布设站位"

            # 站位作业前置条件：保持原有海况与人员规则
            if action == "开始作业":
                error = station_start_work_eligibility(entry)
                if error:
                    return None, error

            # 保存操作前快照，支持回滚
            tx_id = f"{self.MODULE}:{entry_id}:{action}:tx"
            store.save_snapshot(tx_id, self.MODULE, entry_id)

            entry["status"] = target
            entry["pending"] = target in ("待布设", "已布设")
            entry["abnormal"] = action in self.NEGATIVE_ACTIONS
            entry["action_timestamp"] = str(Any)

            store.mark_idempotent(idempotent_key)

            # 正式跳过：引用已办采样，未受理的旧请求落一份明确结果
            if action == "跳过站位":
                handle_station_skip(entry)

            return entry, f"{self.ENTITY}已{action}"

    def get_handover(self, entry_id: int) -> dict[str, Any] | None:
        """交接依据：该站位实际绑定的采样受理结果和待办。"""
        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return None
        summary = build_handover_summary(entry)
        entry["handover"] = summary
        return summary

    def get_operable_stations(self) -> list[dict[str, Any]]:
        """返回当前可作业的站位列表（排除恶劣海况和人员不足影响）。"""
        weather_rows = store.rows("weather_obs")
        severe = any(r.get("status") == "恶劣海况" for r in weather_rows)
        rows = store.rows(self.MODULE)
        operable = []
        for r in rows:
            if severe and r.get("status") not in ("待布设", "已布设"):
                continue
            if r.get("status") == "已跳过":
                continue
            # 检查布设人可用性
            deployer = r.get("布设人", "")
            if deployer:
                crew_rows = store.find_by("crew_schedule", "队员姓名", deployer)
                for crew in crew_rows:
                    if crew.get("unavailable") or crew.get("diving_aborted"):
                        r["crew_blocked"] = True
                        r["crew_block_reason"] = f"布设人{deployer}不可用"
            operable.append(r)
        return operable
