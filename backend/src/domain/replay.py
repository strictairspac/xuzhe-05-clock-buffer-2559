from collections import Counter

from src.domain.archive import ArchiveSet
from src.domain.clock import Clock
from src.domain.inputs import Event, FlushEvent, PageEvent
from src.domain.storage import SliceStore


def _apply(clock: Clock, event: Event) -> dict:
    if isinstance(event, FlushEvent):
        return clock.flush()
    if event.op == "unpin":
        frame = clock.find(event.code)
        if frame is None or frame.pins == 0:
            return {"status": "no_active_pin"}
        frame.pins -= 1
        return {"status": "unpinned", "pins": frame.pins}
    frame, outcome = clock.access(event.code)
    if frame is None:
        return outcome
    if event.op == "pin":
        frame.pins += 1
    if event.op == "write":
        frame.generation += 1
        frame.dirty = True
    return {**outcome, "generation": frame.generation, "pins": frame.pins}


def _latest_generations(clock: Clock, store: SliceStore) -> dict:
    latest = dict(store.durable)
    for frame in clock.frames:
        if frame is not None and frame.generation > latest[frame.code]:
            latest[frame.code] = frame.generation
    return latest


def run(clock: Clock, store: SliceStore, archive: ArchiveSet, events: list[Event]) -> tuple[list[dict], dict, list[dict]]:
    evidence: list[dict] = []
    rounds: list[dict] = []
    current = {"round": 1, "first_step": 1, "io_start": 0, "switched": False}
    clock.begin_round()

    def close_round(step: int, closed_by: str) -> None:
        segment = store.io[current["io_start"]:]
        reads = [entry for entry in segment if entry["operation"] == "read"]
        writes = [entry for entry in segment if entry["operation"] == "write"]
        rounds.append({
            "round": current["round"],
            "closed_by": closed_by,
            "first_step": current["first_step"],
            "last_step": step,
            "writebacks": [
                {
                    "code": entry["code"],
                    "generation": entry["generation"],
                    "reason": entry["reason"],
                    "cost_ms": entry["cost_ms"],
                }
                for entry in writes
            ],
            "reads": len(reads),
            "writes": len(writes),
            "cost_ms": {
                "read": sum(entry["cost_ms"] for entry in reads),
                "write": sum(entry["cost_ms"] for entry in writes),
                "total": sum(entry["cost_ms"] for entry in segment),
            },
            "pending_corrections": [
                {"code": frame.code, "generation": frame.generation}
                for frame in clock.dirty_frames()
            ],
            "archive_generations": dict(archive.visible),
            "archive_switched": current["switched"],
        })

    for position, event in enumerate(events, 1):
        outcome = _apply(clock, event)
        entry = {"step": position, "round": current["round"], **event.model_dump(), **outcome}
        if isinstance(event, PageEvent) and event.op == "write" and "generation" in outcome:
            archive.mark_corrected(event.code)
        if archive.maybe_switch(position, current["round"], store.durable, _latest_generations(clock, store)):
            entry["archive_switched"] = True
            current["switched"] = True
        evidence.append(entry)
        if isinstance(event, FlushEvent):
            close_round(position, "flush")
            current["round"] += 1
            current["first_step"] = position + 1
            current["io_start"] = len(store.io)
            current["switched"] = False
            clock.begin_round()
    if current["first_step"] <= len(events):
        close_round(len(events), "end_of_shift")

    statuses = Counter(item["status"] for item in evidence)
    accesses = statuses["hit"] + statuses["miss"]
    metrics = {
        "hits": statuses["hit"],
        "misses": statuses["miss"],
        "blocked_loads": statuses["all_frames_pinned"] + statuses["writeback_quota_exhausted"],
        "quota_blocked_loads": statuses["writeback_quota_exhausted"],
        "invalid_unpins": statuses["no_active_pin"],
        "hit_rate": round(statuses["hit"] / accesses, 4) if accesses else 0.0,
        "rounds": len(rounds),
        "archive_switches": len(archive.switches),
    }
    return evidence, metrics, rounds
