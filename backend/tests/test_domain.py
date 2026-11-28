import json

import pytest
from pydantic import ValidationError

from src.domain.engine import compute
from src.domain.fixtures import SAMPLE
from src.domain.inputs import Payload
from src.services.evidence import make_export


def replay(payload: dict) -> dict:
    return compute(Payload.model_validate(payload), None)


def pages(*codes: str, read_ms: int = 3, write_ms: int = 9) -> list[dict]:
    return [{"code": code, "read_ms": read_ms, "write_ms": write_ms} for code in codes]


def statuses(result: dict) -> list[str]:
    return [entry["status"] for entry in result["trace"]]


def test_eviction_and_flush_share_round_quota():
    result = replay(SAMPLE)
    round1 = result["handoff"]["rounds"][0]
    # 两个回写名额都被淘汰回写用掉，冲刷只能让铅白留在缓存。
    assert [w["code"] for w in round1["writebacks"]] == ["CQ-朱砂", "CQ-石青"]
    assert all(w["reason"] == "eviction" for w in round1["writebacks"])
    flush_entry = result["trace"][12]
    assert flush_entry["op"] == "flush"
    assert flush_entry["flushed"] == []
    assert flush_entry["quota_deferred"] == ["CQ-铅白"]
    assert round1["pending_corrections"] == [{"code": "CQ-铅白", "generation": 1}]


def test_batched_writeback_across_rounds():
    result = replay(SAMPLE)
    rounds = result["handoff"]["rounds"]
    assert [r["closed_by"] for r in rounds] == ["flush", "flush", "flush"]
    # 第二轮：淘汰回写上一轮顺延的铅白，冲刷落盘矿绿，赭石名额不足顺延到第三轮。
    assert [(w["code"], w["reason"]) for w in rounds[1]["writebacks"]] == [
        ("CQ-铅白", "eviction"), ("CQ-矿绿", "flush"),
    ]
    assert rounds[1]["pending_corrections"] == [{"code": "CQ-赭石", "generation": 1}]
    assert [(w["code"], w["reason"]) for w in rounds[2]["writebacks"]] == [("CQ-赭石", "flush")]
    assert rounds[2]["pending_corrections"] == []
    assert result["handoff"]["durable_generations"] == {code: 1 for code in (
        "CQ-石青", "CQ-朱砂", "CQ-矿绿", "CQ-赭石", "CQ-铅白")}


def test_quota_exhaustion_keeps_corrections_cached():
    result = replay({
        "frames": 1,
        "write_quota": 1,
        "pages": pages("A", "B"),
        "events": [
            {"op": "write", "code": "A"},
            {"op": "read", "code": "B"},   # 淘汰 A 用掉唯一名额
            {"op": "write", "code": "B"},  # B 变脏
            {"op": "read", "code": "A"},   # 名额用尽，B 不能被淘汰
            {"op": "read", "code": "B"},   # 校正仍留在缓存，命中新版
        ],
    })
    assert statuses(result) == ["miss", "miss", "hit", "writeback_quota_exhausted", "hit"]
    assert result["trace"][4]["generation"] == 1
    assert result["metrics"]["quota_blocked_loads"] == 1
    assert result["metrics"]["blocked_loads"] == 1
    assert result["handoff"]["rounds"][0]["pending_corrections"] == [{"code": "B", "generation": 1}]


def test_read_after_eviction_returns_persisted_version():
    result = replay({
        "frames": 1,
        "pages": pages("A", "B"),
        "events": [
            {"op": "write", "code": "A"},  # A 校正到版次 1
            {"op": "read", "code": "B"},   # A 落盘后被淘汰
            {"op": "read", "code": "A"},   # 班内再读仍读到新版
        ],
    })
    assert statuses(result) == ["miss", "miss", "miss"]
    assert result["trace"][2]["generation"] == 1


def test_archive_waits_for_complete_corrected_set():
    result = replay({
        "frames": 2,
        "pages": pages("A", "B"),
        "events": [
            {"op": "write", "code": "A"},
            {"op": "flush"},               # 只有 A 校正，档案岗仍看整套旧版
            {"op": "write", "code": "B"},
            {"op": "flush"},               # 全部校正且落盘，一次性切换
        ],
    })
    rounds = result["handoff"]["rounds"]
    assert rounds[0]["archive_generations"] == {"A": 0, "B": 0}
    assert rounds[0]["archive_switched"] is False
    assert rounds[1]["archive_generations"] == {"A": 1, "B": 1}
    assert rounds[1]["archive_switched"] is True
    archive = result["handoff"]["archive"]
    assert archive["visible_generations"] == {"A": 1, "B": 1}
    assert archive["switches"] == [{"step": 4, "round": 2, "generations": {"A": 1, "B": 1}}]
    assert result["trace"][3]["archive_switched"] is True


def test_archive_waits_for_latest_versions_on_disk():
    result = replay({
        "frames": 2,
        "pages": pages("A", "B"),
        "events": [
            {"op": "write", "code": "A"},
            {"op": "write", "code": "B"},  # 全部校正但都未落盘
            {"op": "pin", "code": "B"},
            {"op": "flush"},               # B 被固定，冲刷顺延，仍不切换
            {"op": "unpin", "code": "B"},
            {"op": "flush"},               # 最新版全部落盘，切换
        ],
    })
    rounds = result["handoff"]["rounds"]
    assert rounds[0]["archive_switched"] is False
    assert rounds[0]["archive_generations"] == {"A": 0, "B": 0}
    assert result["trace"][3]["deferred"] == ["B"]
    assert rounds[1]["archive_generations"] == {"A": 1, "B": 1}
    assert result["handoff"]["archive"]["switches"][0]["step"] == 6


def test_archive_switches_once_per_complete_cycle():
    result = replay({
        "frames": 2,
        "pages": pages("A", "B"),
        "events": [
            {"op": "write", "code": "A"},
            {"op": "write", "code": "B"},
            {"op": "flush"},               # 第一套新套切换
            {"op": "write", "code": "A"},
            {"op": "flush"},               # 只有 A 再次校正，不切换
            {"op": "write", "code": "B"},
            {"op": "flush"},               # 第二套新套切换
        ],
    })
    archive = result["handoff"]["archive"]
    assert [switch["generations"] for switch in archive["switches"]] == [
        {"A": 1, "B": 1}, {"A": 2, "B": 2},
    ]
    assert result["metrics"]["archive_switches"] == 2


def test_handover_sheet_per_round_costs_and_archive_view():
    result = replay(SAMPLE)
    handoff = result["handoff"]
    rounds = handoff["rounds"]
    assert result["metrics"]["rounds"] == 3
    # 每轮开销合计等于台账总开销。
    assert sum(r["cost_ms"]["total"] for r in rounds) == handoff["cost_ms"]
    assert all(r["cost_ms"]["total"] == r["cost_ms"]["read"] + r["cost_ms"]["write"] for r in rounds)
    # 档案岗直到最后一轮才看到新套。
    assert rounds[0]["archive_generations"] == {code: 0 for code in handoff["durable_generations"]}
    assert rounds[2]["archive_generations"] == handoff["durable_generations"]
    # 实际回写版次与台账流水一致。
    flat = [w for r in rounds for w in r["writebacks"]]
    assert [(w["code"], w["generation"]) for w in flat] == [
        (e["code"], e["generation"]) for e in handoff["events"] if e["operation"] == "write"
    ]


def test_trailing_events_close_open_round_at_end_of_shift():
    result = replay({
        "frames": 2,
        "pages": pages("A", "B"),
        "events": [
            {"op": "write", "code": "A"},
            {"op": "flush"},
            {"op": "write", "code": "B"},  # 最后一轮没有冲刷收尾
        ],
    })
    rounds = result["handoff"]["rounds"]
    assert [r["closed_by"] for r in rounds] == ["flush", "end_of_shift"]
    assert rounds[1]["first_step"] == 3
    assert rounds[1]["last_step"] == 3
    assert rounds[1]["pending_corrections"] == [{"code": "B", "generation": 1}]


def test_without_quota_matches_legacy_behaviour():
    legacy = {
        "frames": 2,
        "pages": SAMPLE["pages"],
        "events": [
            {"op": "read", "code": "CQ-石青"}, {"op": "pin", "code": "CQ-石青"},
            {"op": "write", "code": "CQ-朱砂"}, {"op": "read", "code": "CQ-矿绿"},
            {"op": "pin", "code": "CQ-矿绿"}, {"op": "read", "code": "CQ-赭石"},
            {"op": "unpin", "code": "CQ-石青"}, {"op": "write", "code": "CQ-石青"},
            {"op": "unpin", "code": "CQ-矿绿"}, {"op": "read", "code": "CQ-铅白"},
            {"op": "read", "code": "CQ-朱砂"}, {"op": "write", "code": "CQ-铅白"},
            {"op": "flush"},
        ],
    }
    result = replay(legacy)
    assert result["write_quota"] is None
    assert statuses(result).count("all_frames_pinned") == 1
    flush_entry = result["trace"][-1]
    assert flush_entry["flushed"] == ["CQ-铅白"]
    assert flush_entry["quota_deferred"] == []
    assert result["metrics"]["rounds"] == 1
    assert result["metrics"]["quota_blocked_loads"] == 0
    # 未限定名额时一次冲刷即可落盘全部脏帧，矿绿/赭石未校正所以档案岗不切换。
    assert result["handoff"]["archive"]["visible_generations"] == {
        code: 0 for code in result["handoff"]["durable_generations"]
    }


def test_write_quota_validation():
    base = {"frames": 1, "pages": pages("A"), "events": [{"op": "read", "code": "A"}]}
    with pytest.raises(ValidationError):
        Payload.model_validate({**base, "write_quota": 0})
    assert Payload.model_validate(base).write_quota is None
    assert Payload.model_validate({**base, "write_quota": 3}).write_quota == 3


def test_export_carries_handover_sheet():
    result = replay(SAMPLE)
    document = make_export(
        {"project": "p", "direction": "d"},
        {"id": "r", "input_id": "i", "checksum": "c", "evidence": result},
    )
    exported = json.loads(document)
    handoff = exported["evidence"]["handoff"]
    assert len(handoff["rounds"]) == 3
    assert handoff["archive"]["visible_generations"] == handoff["durable_generations"]
    assert handoff["write_quota"] == 2
