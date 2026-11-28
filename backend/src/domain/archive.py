from src.domain.inputs import Page


class ArchiveSet:
    """档案岗看到的成套版次。

    切换前沿用整套旧版；组内每块切片都已校正且最新版全部落盘后，
    一次性切换到新套。切换后进入下一轮校正周期。
    """

    def __init__(self, pages: list[Page]):
        self.visible = {page.code: page.generation for page in pages}
        self._codes = set(self.visible)
        self._corrected: set[str] = set()
        self.switches: list[dict] = []

    def mark_corrected(self, code: str) -> None:
        self._corrected.add(code)

    def maybe_switch(self, step: int, round_no: int, durable: dict, latest: dict) -> bool:
        if self._corrected != self._codes:
            return False
        if any(durable[code] != latest[code] for code in self._codes):
            return False
        self.visible = dict(durable)
        self._corrected.clear()
        self.switches.append({"step": step, "round": round_no, "generations": dict(self.visible)})
        return True

    def statement(self) -> dict:
        return {"visible_generations": dict(self.visible), "switches": self.switches}
