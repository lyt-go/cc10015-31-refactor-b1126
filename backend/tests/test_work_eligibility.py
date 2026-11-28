# -*- coding: utf-8 -*-
"""作业资格核验：站位布设与采样受理的统一链路。

覆盖：S06 已布设直接采样、S05 应答中断后跳过站位的交接判定、
重复提交判定、实际引用站位核验、跳过站位不再受理、单一有效结果。
"""
from __future__ import annotations

import threading

import pytest

from app.store import store


@pytest.fixture(autouse=True)
def reset_store():
    store.reset()


def _station(record_id: int = 1) -> dict:
    return store.find("station_deploy", record_id)


def _sampling(record_id: int = 1) -> dict:
    return store.find("sampling_record", record_id)


def _prepare_station(
    svc,
    *,
    record_id: int,
    code: str,
    status: str = "已布设",
    cruise: str = "CRUI-0003",
    deployer: str = "布设员甲",
) -> dict:
    station = _station(record_id)
    station["站位编号"] = code
    station["status"] = status
    station["航次编号"] = cruise
    station["布设人"] = deployer
    return station


def _prepare_sampling(
    *,
    record_id: int,
    code: str,
    sample_no: str,
    sample_type: str = "水样",
    status: str = "待采样",
    station_record_id: int | None = None,
    cruise: str = "",
) -> dict:
    entry = _sampling(record_id)
    entry["采样站位"] = code
    entry["样品编号"] = sample_no
    entry["样品类型"] = sample_type
    entry["status"] = status
    if station_record_id is not None:
        entry["站位记录ID"] = station_record_id
    else:
        entry.pop("站位记录ID", None)
    if cruise:
        entry["航次编号"] = cruise
    entry.pop("受理结果", None)
    entry.pop("sampling_receipt", None)
    return entry


# ============================================================
# S06：已布设站位可直接记录采样，不额外要求先办开工
# ============================================================
def test_s06_deployed_station_records_sampling_without_start_work():
    from app.services.sampling_record import SamplingRecordService
    from app.services.station_deploy import StationDeployService

    station_svc = StationDeployService()
    sample_svc = SamplingRecordService()

    # 恶劣海况下开工被阻断，但站位本身仍处于已布设。
    for row in store.rows("weather_obs"):
        row["status"] = "恶劣海况"
    station = _prepare_station(station_svc, record_id=1, code="S06", status="已布设")
    _prepare_sampling(record_id=1, code="S06", sample_no="S06-W-01", station_record_id=1)

    start_entry, start_msg = station_svc.run_action(1, "开始作业")
    assert start_entry is None, f"恶劣海况仍应阻止开工: {start_msg}"

    entry, msg = sample_svc.run_action(1, "记录采样")
    assert entry is not None, f"已布设站位应可直接采样: {msg}"
    assert entry["status"] == "已采样"
    assert entry["受理结果"]["valid"] is True
    assert entry["受理结果"]["station_record_id"] == 1

    # 受理结果同时交给站位布设模块
    assert station["sampling_accepted"] is True
    assert station["last_sampling_receipt"]["receipt_id"] == entry["受理结果"]["receipt_id"]

    # 领队回查实际受理结果
    receipt = sample_svc.get_receipt(1)
    assert receipt["had_result"] is True
    assert receipt["valid"] is True
    assert receipt["reusable"] is True
    assert receipt["receipt_id"] == "SAMR-0001"


def test_s06_record_sampling_uses_referenced_station_only():
    """采样核验始终使用实际引用的站位，不能借同号已布设站位。"""
    from app.services.sampling_record import SamplingRecordService

    sample_svc = SamplingRecordService()

    # 记录 1：S05 已布设；记录 2：同一海区另一个未布设站位记录。
    _prepare_station(sample_svc, record_id=1, code="S05")
    _prepare_station(sample_svc, record_id=2, code="S05", status="待布设", cruise="CRUI-0001")

    # 采样单明确引用未布设的记录 2
    _prepare_sampling(record_id=2, code="S05", sample_no="S05-W-02", station_record_id=2)
    entry, msg = sample_svc.run_action(2, "记录采样")
    assert entry is None, f"未布设的同号站位不能借用回执: {msg}"
    assert "尚未布设" in msg
    assert _station(2).get("sampling_accepted") is not True
    assert _station(1).get("sampling_accepted") is not True


# ============================================================
# S05：应答中断后已写入采样，期间站位被跳过，交接时给出明确依据
# ============================================================
def test_s05_sampling_written_then_station_skipped_can_reuse():
    from app.services.sampling_record import SamplingRecordService
    from app.services.station_deploy import StationDeployService

    station_svc = StationDeployService()
    sample_svc = SamplingRecordService()

    _prepare_station(station_svc, record_id=1, code="S05", status="已布设")
    _prepare_sampling(record_id=1, code="S05", sample_no="S05-W-01", station_record_id=1)

    # 采样服务端已经写入受理结果，但应答在网络上中断（调用方未收到）。
    entry, _ = sample_svc.run_action(1, "记录采样")
    assert entry is not None
    receipt_id = entry["受理结果"]["receipt_id"]
    assert len(store.rows("sampling_record")) == 3  # 未产生第二张采样单

    # 同一时段确认跳过这个站位
    station_entry, msg = station_svc.run_action(1, "跳过站位")
    assert station_entry is not None, f"跳过失败: {msg}"
    assert station_entry["status"] == "已跳过"
    assert station_entry["skip_referenced_sampling"] is True
    assert receipt_id in station_entry["skip_sampling_reference"]["receipt_ids"]
    assert station_entry["handover"]["can_reuse_sampling"] is True
    assert station_entry["handover"]["decision"] == "领取原水样"
    assert station_entry["handover_conflict"] is True

    # 交接员回查交接依据：原水样可继续用于原作业
    handover = station_svc.get_handover(1)
    assert handover["basis"] == "sampling_accepted"
    assert handover["reusable"] is True
    assert handover["accepted_receipts"][0]["receipt_id"] == receipt_id

    # 重新连通后领队按原接口重试：重复提交判定仍在，只回查、不再写第二张单
    retry_entry, retry_msg = sample_svc.run_action(1, "记录采样")
    assert retry_entry is None, f"重复提交应被原判定拒绝: {retry_msg}"
    assert "已执行" in retry_msg and receipt_id in retry_msg
    assert len(store.find_by("sampling_record", "样品编号", "S05-W-01")) == 1

    # 再重复一次同样被拒绝，有效采样单数量不变
    duplicate_entry, duplicate_msg = sample_svc.run_action(1, "记录采样")
    assert duplicate_entry is None
    assert "已执行" in duplicate_msg
    assert len([
        row for row in store.rows("sampling_record")
        if (row.get("受理结果") or {}).get("valid")
    ]) == 1

    receipt = sample_svc.get_receipt(1)
    assert receipt["valid"] is True and receipt["reusable"] is True
    assert receipt["station_skipped_after_accept"] is True


def test_s05_skip_before_accept_leaves_single_invalid_result():
    """先跳过再收到采样请求：旧请求只得到一份未受理结果，不能借回执。"""
    from app.services.sampling_record import SamplingRecordService
    from app.services.station_deploy import StationDeployService

    station_svc = StationDeployService()
    sample_svc = SamplingRecordService()

    _prepare_station(station_svc, record_id=1, code="S05", status="已布设")
    _prepare_sampling(record_id=1, code="S05", sample_no="S05-W-01", station_record_id=1)

    station_entry, msg = station_svc.run_action(1, "跳过站位")
    assert station_entry is not None, f"跳过失败: {msg}"

    entry, msg = sample_svc.run_action(1, "记录采样")
    assert entry is None, f"已跳过的站位不再受理新的采样: {msg}"
    assert "已正式跳过" in msg

    stored = _sampling(1)
    assert stored["受理结果"]["valid"] is False
    assert stored["受理结果"]["status"] == "未受理"
    assert stored["受理结果"]["receipt_id"] == "SAMR-0001"

    handover = station_svc.get_handover(1)
    assert handover["can_reuse_sampling"] is False
    assert handover["decision"] == "从待办重新安排"
    assert handover["invalid_receipts"][0]["receipt_id"] == "SAMR-0001"

    # 再重试仍只有这一份明确结果，不会新增有效采样单或翻转状态
    retry_entry, retry_msg = sample_svc.run_action(1, "记录采样")
    assert retry_entry is None
    assert "未受理" in retry_msg
    assert len(store.find_by("sampling_record", "样品编号", "S05-W-01")) == 1
    assert _sampling(1)["受理结果"]["valid"] is False


def test_skipped_station_rejects_new_sampling():
    from app.services.sampling_record import SamplingRecordService
    from app.services.station_deploy import StationDeployService

    station_svc = StationDeployService()
    sample_svc = SamplingRecordService()

    _prepare_station(station_svc, record_id=1, code="S05", status="已布设")
    station_svc.run_action(1, "跳过站位")

    # 另一张新采样单引用同一旋次站位（正式跳过）
    _prepare_sampling(record_id=2, code="S05", sample_no="S05-W-02", sample_type="水样", station_record_id=1)
    entry, msg = sample_svc.run_action(2, "记录采样")
    assert entry is None, f"已跳过站位的新采样应拒绝: {msg}"
    assert "已正式跳过" in msg
    assert _sampling(2)["status"] == "待采样"


def test_same_code_station_other_cruise_cannot_borrow_receipt():
    """其他航次同号但未布设时，仍不能借用这个回执。"""
    from app.services.sampling_record import SamplingRecordService
    from app.services.station_deploy import StationDeployService

    station_svc = StationDeployService()
    sample_svc = SamplingRecordService()

    # 本航次 S05 已布设并已受理采样
    _prepare_station(station_svc, record_id=1, code="S05", status="已布设", cruise="CRUI-0003")
    _prepare_sampling(record_id=1, code="S05", sample_no="S05-W-01", station_record_id=1, cruise="CRUI-0003")
    entry, _ = sample_svc.run_action(1, "记录采样")
    assert entry is not None
    receipt_id = entry["受理结果"]["receipt_id"]

    # 其他航次同号 S05，但未布设
    _prepare_station(station_svc, record_id=2, code="S05", status="待布设", cruise="CRUI-0001")

    # 采样单不带记录ID，只写站位编号与另一航次：不能唯一对应到已布设站位
    _prepare_sampling(record_id=2, code="S05", sample_no="S05-W-02", cruise="CRUI-0001")
    new_entry, msg = sample_svc.run_action(2, "记录采样")
    assert new_entry is None, f"不应借用其他航次同号站位的回执: {msg}"
    assert "无法确定实际引用的站位" in msg or "尚未布设" in msg

    # 明确引用未布设的其他航次站位：也拒绝
    _prepare_sampling(record_id=2, code="S05", sample_no="S05-W-02", cruise="CRUI-0001", station_record_id=2)
    new_entry, msg = sample_svc.run_action(2, "记录采样")
    assert new_entry is None, f"未布设站位应拒绝: {msg}"
    assert "尚未布设" in msg

    # 原受理结果不受影响
    assert sample_svc.get_receipt(1)["receipt_id"] == receipt_id
    assert _sampling(1)["受理结果"]["valid"] is True
    assert _station(2).get("sampling_accepted") is not True


def test_one_valid_result_per_sampling_request_under_concurrent_skip():
    """采样受理与站位跳过并发：一个旧采样请求最多一份明确有效结果。"""
    from app.services.sampling_record import SamplingRecordService
    from app.services.station_deploy import StationDeployService

    station_svc = StationDeployService()
    sample_svc = SamplingRecordService()
    _prepare_station(station_svc, record_id=1, code="S05", status="已布设")
    _prepare_sampling(record_id=1, code="S05", sample_no="S05-W-01", station_record_id=1)

    results: dict[str, tuple] = {}
    barrier = threading.Barrier(2)

    def do_sampling():
        barrier.wait()
        results["sampling"] = sample_svc.run_action(1, "记录采样")

    def do_skip():
        barrier.wait()
        results["skip"] = station_svc.run_action(1, "跳过站位")

    threads = [threading.Thread(target=do_sampling), threading.Thread(target=do_skip)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    station = _station(1)
    receipt = _sampling(1).get("受理结果")
    assert receipt is not None, "并发后必须有一份明确受理结果"
    assert station["status"] == "已跳过"
    assert station["handover"]["can_reuse_sampling"] is receipt["valid"]
    if receipt["valid"]:
        assert station["handover"]["decision"] == "领取原水样"
        assert station["skip_sampling_reference"]["receipt_ids"] == [receipt["receipt_id"]]
    else:
        assert station["handover"]["decision"] == "从待办重新安排"
    assert len(store.find_by("sampling_record", "样品编号", "S05-W-01")) == 1


def test_original_api_duplicate_and_counts_after_recovery():
    """恢复操作不产生第二张有效采样单，原接口与有效记录数量保持。"""
    from app.services.sampling_record import SamplingRecordService

    sample_svc = SamplingRecordService()
    _prepare_station(sample_svc, record_id=1, code="S06", status="已布设")
    _prepare_sampling(record_id=1, code="S06", sample_no="S06-W-01", station_record_id=1)

    baseline_samples = len(store.rows("sampling_record"))

    first_entry, first_msg = sample_svc.run_action(1, "记录采样")
    assert first_entry is not None
    second_entry, second_msg = sample_svc.run_action(1, "记录采样")
    assert second_entry is None
    assert "已执行" in second_msg

    entry, msg = sample_svc.run_action(1, "样品入库")
    assert entry is not None, msg
    # 重试“样品入库”同样被原幂等判定拒绝
    dup_entry, dup_msg = sample_svc.run_action(1, "样品入库")
    assert dup_entry is None and "已执行" in dup_msg

    assert len(store.rows("sampling_record")) == baseline_samples
    assert len(store.find_by("sample_registry", "样品编号", "S06-W-01")) == 1

    valid = [
        row for row in store.rows("sampling_record")
        if (row.get("受理结果") or {}).get("valid")
    ]
    assert len(valid) == 1
    assert valid[0]["id"] == 1


def test_interrupted_response_without_idempotent_marker_reuses_receipt():
    """应答中断且幂等标记未落：重试沿用已写入的受理结果，不新增有效采样单。"""
    from app.services.sampling_record import SamplingRecordService

    sample_svc = SamplingRecordService()
    _prepare_station(sample_svc, record_id=1, code="S05", status="已布设")
    _prepare_sampling(record_id=1, code="S05", sample_no="S05-W-01", station_record_id=1)

    entry, _ = sample_svc.run_action(1, "记录采样")
    assert entry is not None
    receipt_id = entry["受理结果"]["receipt_id"]

    # 模拟连接在“写入受理结果”和“标记幂等”之间断开
    store.clear_idempotent_key("sampling_record:1:记录采样")

    retry_entry, retry_msg = sample_svc.run_action(1, "记录采样")
    assert retry_entry is None, f"重复提交仍按原判定拒绝: {retry_msg}"
    assert "已执行" in retry_msg and receipt_id in retry_msg
    assert store.is_idempotent("sampling_record:1:记录采样")
    assert sample_svc.get_receipt(1)["receipt_id"] == receipt_id
    assert len(store.find_by("sampling_record", "样品编号", "S05-W-01")) == 1
    valid = [r for r in store.rows("sampling_record") if (r.get("受理结果") or {}).get("valid")]
    assert len(valid) == 1
    assert valid[0]["受理结果"]["receipt_id"] == receipt_id


def test_receipt_and_handover_endpoints_and_counts():
    """接口回查：采样受理结果、站位交接依据与快照计数一致。"""
    from app.routers import resource
    from app.services.sampling_record import SamplingRecordService
    from app.services.station_deploy import StationDeployService

    station_svc = StationDeployService()
    sample_svc = SamplingRecordService()
    _prepare_station(station_svc, record_id=1, code="S05", status="已布设")
    _prepare_sampling(record_id=1, code="S05", sample_no="S05-W-01", station_record_id=1)
    sample_svc.run_action(1, "记录采样")
    station_svc.run_action(1, "跳过站位")

    receipt = resource.sampling_receipt(1)
    assert receipt["valid"] is True and receipt["reusable"] is True
    assert receipt["station_record_id"] == 1

    handover = resource.station_handover(1)
    assert handover["can_continue_original_work"] is True
    assert handover["requires_reboarding"] is False
    assert handover["decision"] == "领取原水样"

    sampling_snapshot = resource.module_snapshot("sampling_record")
    counts = sampling_snapshot["cross_reference"]
    assert counts["accepted_sampling_requests"] == 1
    assert counts["rejected_sampling_requests"] == 0

    station_snapshot = resource.module_snapshot("station_deploy")
    station_counts = station_snapshot["cross_reference"]
    assert station_counts["skipped_with_referenced_sampling"] == 1
    assert station_counts["handover_conflicts"] == 1


def test_unhandled_sampling_request_has_single_result_after_skip():
    """没有写过采样的旧请求在跳过时也落一份明确未受理结果。"""
    from app.services.station_deploy import StationDeployService
    from app.services.sampling_record import SamplingRecordService

    station_svc = StationDeployService()
    sample_svc = SamplingRecordService()
    _prepare_station(station_svc, record_id=1, code="S05", status="已布设")
    _prepare_sampling(record_id=1, code="S05", sample_no="S05-W-01", station_record_id=1)

    station_svc.run_action(1, "跳过站位")
    stored = _sampling(1)
    assert stored["受理结果"]["valid"] is False
    assert stored["受理结果"]["receipt_id"] == "SAMR-0001"

    # 状态仍是待采样，但该请求已有明确结果，不会再次翻转或新增
    entry, msg = sample_svc.run_action(1, "记录采样")
    assert entry is None
    assert "未受理" in msg


def test_recovery_resyncs_station_when_response_was_not_received():
    """应答中断且站位端未收到受理结果：重试补同步同一张受理单。"""
    from app.services.sampling_record import SamplingRecordService

    sample_svc = SamplingRecordService()
    station = _prepare_station(sample_svc, record_id=1, code="S05", status="已布设")
    _prepare_sampling(record_id=1, code="S05", sample_no="S05-W-01", station_record_id=1)

    entry, _ = sample_svc.run_action(1, "记录采样")
    receipt_id = entry["受理结果"]["receipt_id"]

    # 站位端完全没有收到受理结果
    for key in (
        "sampling_receipts", "采样受理结果", "last_sampling_receipt",
        "sampling_accepted", "handover", "handover_conflict",
    ):
        station.pop(key, None)
    # 且幂等标记未落（连接在两层写入之间断开）
    store.clear_idempotent_key("sampling_record:1:记录采样")

    retry_entry, retry_msg = sample_svc.run_action(1, "记录采样")
    assert retry_entry is None, retry_msg
    assert receipt_id in retry_msg
    assert station["sampling_accepted"] is True
    assert station["last_sampling_receipt"]["receipt_id"] == receipt_id
    assert station["handover"]["can_reuse_sampling"] is True

    # 之后照常跳过：交接依据仍指向同一张受理单
    from app.services.station_deploy import StationDeployService

    skip_entry, skip_msg = StationDeployService().run_action(1, "跳过站位")
    assert skip_entry is not None, skip_msg
    assert skip_entry["skip_sampling_reference"]["receipt_ids"] == [receipt_id]
    valid = [r for r in store.rows("sampling_record") if (r.get("受理结果") or {}).get("valid")]
    assert len(valid) == 1


def test_s05_legacy_recorded_sampling_without_receipt_is_reusable_after_skip():
    """已有已采样记录但从未落回执：交接按已办采样补记并引用同一单号。"""
    from app.services.sampling_record import SamplingRecordService
    from app.services.station_deploy import StationDeployService

    station_svc = StationDeployService()
    sample_svc = SamplingRecordService()
    _prepare_station(station_svc, record_id=1, code="S05", status="已布设")
    _prepare_sampling(record_id=1, code="S05", sample_no="S05-W-01", station_record_id=1)
    _sampling(1)["status"] = "已采样"  # 采样已写入，但受理结果从未同步

    station_svc.run_action(1, "跳过站位")

    handover = station_svc.get_handover(1)
    assert handover["can_reuse_sampling"] is True
    assert handover["decision"] == "领取原水样"
    assert handover["accepted_receipts"][0]["receipt_id"] == "SAMR-0001"
    assert handover["accepted_receipts"][0]["derived_from_status"] == "已采样"

    # 补记后写回采样单，重复提交判定仍保留
    stored = _sampling(1)
    assert stored["受理结果"]["valid"] is True
    entry, msg = sample_svc.run_action(1, "记录采样")
    assert entry is None
    assert "已执行" in msg
    assert sample_svc.get_receipt(1)["can_continue_original_work"] is True


def test_discarded_sample_invalidates_reused_receipt():
    """采样单废弃后原受理凭据失效，交接改为从待办重新安排。"""
    from app.services.sampling_record import SamplingRecordService
    from app.services.station_deploy import StationDeployService

    station_svc = StationDeployService()
    sample_svc = SamplingRecordService()
    _prepare_station(station_svc, record_id=1, code="S05", status="已布设")
    _prepare_sampling(record_id=1, code="S05", sample_no="S05-W-01", station_record_id=1)
    sample_svc.run_action(1, "记录采样")
    station_svc.run_action(1, "跳过站位")
    assert station_svc.get_handover(1)["decision"] == "领取原水样"

    entry, msg = sample_svc.run_action(1, "废弃样品")
    assert entry is not None, msg
    handover = station_svc.get_handover(1)
    assert handover["can_reuse_sampling"] is False
    assert handover["decision"] == "从待办重新安排"
    assert handover["invalid_receipts"][0]["receipt_id"] == "SAMR-0001"
    receipt = sample_svc.get_receipt(1)
    assert receipt["reusable"] is False
    assert receipt["status"] == "已失效"
