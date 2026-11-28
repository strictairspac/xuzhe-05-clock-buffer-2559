from dataclasses import asdict, dataclass

from src.domain.storage import SliceStore


@dataclass
class Frame:
    code: str
    generation: int
    referenced: bool = True
    pins: int = 0
    dirty: bool = False


class Clock:
    def __init__(self, capacity: int, store: SliceStore, write_quota: int | None = None):
        self.frames: list[Frame | None] = [None] * capacity
        self.hand = 0
        self.store = store
        self.write_quota = write_quota
        self.quota_left = write_quota

    def begin_round(self) -> None:
        self.quota_left = self.write_quota

    def _quota_available(self) -> bool:
        return self.quota_left is None or self.quota_left > 0

    def _spend_quota(self) -> None:
        if self.quota_left is not None:
            self.quota_left -= 1

    def find(self, code: str) -> Frame | None:
        return next((frame for frame in self.frames if frame and frame.code == code), None)

    def _choose(self) -> tuple[int | None, list[dict]]:
        visits = []
        for _ in range(2):
            changed = False
            for _ in range(len(self.frames)):
                index = self.hand
                frame = self.frames[index]
                self.hand = (index + 1) % len(self.frames)
                if frame is None:
                    visits.append({"slot": index, "decision": "empty"})
                    return index, visits
                if frame.pins:
                    visits.append({"slot": index, "code": frame.code, "decision": "pinned"})
                elif frame.referenced:
                    frame.referenced = False
                    changed = True
                    visits.append({"slot": index, "code": frame.code, "decision": "second_chance"})
                elif frame.dirty and not self._quota_available():
                    visits.append({"slot": index, "code": frame.code, "decision": "writeback_deferred"})
                else:
                    visits.append({"slot": index, "code": frame.code, "decision": "evict"})
                    return index, visits
            if not changed:
                break
        return None, visits

    def access(self, code: str) -> tuple[Frame | None, dict]:
        frame = self.find(code)
        if frame:
            frame.referenced = True
            return frame, {"status": "hit"}
        index, visits = self._choose()
        if index is None:
            deferred = any(visit["decision"] == "writeback_deferred" for visit in visits)
            status = "writeback_quota_exhausted" if deferred else "all_frames_pinned"
            return None, {"status": status, "visits": visits}
        victim = self.frames[index]
        if victim and victim.dirty:
            self._spend_quota()
            self.store.persist(victim.code, victim.generation, "eviction")
        frame = Frame(code, self.store.load(code))
        self.frames[index] = frame
        return frame, {"status": "miss", "victim": victim.code if victim else None, "visits": visits}

    def flush(self) -> dict:
        flushed, deferred, quota_deferred = [], [], []
        for frame in self.frames:
            if frame is None or not frame.dirty:
                continue
            if frame.pins:
                deferred.append(frame.code)
            elif self._quota_available():
                self._spend_quota()
                self.store.persist(frame.code, frame.generation, "flush")
                frame.dirty = False
                flushed.append(frame.code)
            else:
                quota_deferred.append(frame.code)
        return {
            "status": "flushed",
            "flushed": flushed,
            "deferred": deferred,
            "quota_deferred": quota_deferred,
        }

    def dirty_frames(self) -> list[Frame]:
        return [frame for frame in self.frames if frame is not None and frame.dirty]

    def snapshot(self) -> list[dict]:
        return [
            {"slot": index, "frame": asdict(frame) if frame else None}
            for index, frame in enumerate(self.frames)
        ]
