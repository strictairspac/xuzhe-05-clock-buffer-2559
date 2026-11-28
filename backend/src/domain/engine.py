from sqlalchemy import Engine

from src.domain.archive import ArchiveSet
from src.domain.clock import Clock
from src.domain.inputs import Payload
from src.domain.replay import run
from src.domain.storage import SliceStore


def compute(payload: Payload, db: Engine) -> dict:
    store = SliceStore(payload.pages)
    buffer = Clock(payload.frames, store, payload.write_quota)
    archive = ArchiveSet(payload.pages)
    evidence, metrics, rounds = run(buffer, store, archive, payload.events)
    return {
        "capacity": payload.frames,
        "write_quota": payload.write_quota,
        "metrics": metrics,
        "trace": evidence,
        "buffer": {"hand": buffer.hand, "frames": buffer.snapshot()},
        "handoff": {
            **store.statement(),
            "write_quota": payload.write_quota,
            "rounds": rounds,
            "archive": archive.statement(),
        },
    }
