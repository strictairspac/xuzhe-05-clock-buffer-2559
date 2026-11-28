_CODES = ["CQ-石青", "CQ-朱砂", "CQ-矿绿", "CQ-赭石", "CQ-铅白"]
_ORDERS = [
    ("read", 0), ("pin", 0), ("write", 1), ("read", 2), ("pin", 2),
    ("read", 3), ("unpin", 0), ("write", 0), ("unpin", 2), ("read", 4),
    ("read", 1), ("write", 4),
]
_EXTRA = [("write", 2), ("write", 3)]

SAMPLE = {
    "frames": 2,
    "write_quota": 2,
    "pages": [
        {"code": code, "read_ms": 4 + index, "write_ms": 10 + index}
        for index, code in enumerate(_CODES)
    ],
    "events": [
        *[{"op": kind, "code": _CODES[index]} for kind, index in _ORDERS],
        {"op": "flush"},
        *[{"op": kind, "code": _CODES[index]} for kind, index in _EXTRA],
        {"op": "flush"},
        {"op": "flush"},
    ],
}
