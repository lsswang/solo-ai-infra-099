"""流式链路层：偏移续接、重叠重发去重与对齐摘要。

包装任意一条解码路径，向上提供：
- ``feed(chunk)``        任意粒度喂包（零长哑包、单字节、劈切均可）
- 按 (站名, 序号) 去重，容忍重叠重发；
- 全局偏移单调记账，断链重连后凭偏移位与已见序号续接；
- ``digest()`` 对最终读数集合做规范化 SHA-256，两条路线必须逐位相同。
"""

import hashlib

from .decoder_buffer import BufferRouteDecoder
from .decoder_fsm import FsmRouteDecoder


class StreamLink:
    def __init__(self, route: str = "fsm", **decoder_kwargs) -> None:
        if route == "buffer":
            self.decoder = BufferRouteDecoder(**decoder_kwargs)
        elif route == "fsm":
            self.decoder = FsmRouteDecoder(**decoder_kwargs)
        else:
            raise ValueError("route 仅支持 'buffer' / 'fsm'")
        self.route = route
        self._seen: dict[tuple[str, int], int] = {}   # (站名,序号) -> 首见偏移
        self._dup = 0
        self._packets = 0
        self._bytes_in = 0

    def feed(self, chunk: bytes) -> list:
        self._packets += 1
        self._bytes_in += len(chunk)
        before = len(self.decoder.events)
        self.decoder.feed(chunk)
        new_events = []
        for ev in self.decoder.events[before:]:
            key = (ev.station, ev.seq)
            if key in self._seen:
                # 重叠重发：首见帧保留，重复帧精确丢弃
                self._dup += 1
                continue
            self._seen[key] = ev.offset
            new_events.append(ev)
        return new_events

    def close(self) -> None:
        self.decoder.flush()

    # ---- 续接信息：断链重连时携带 offset 与已见序号集合 ----
    def resume_token(self) -> dict:
        return {
            "offset": self.decoder._total if self.route == "fsm"
            else self.decoder._base + len(self.decoder._buf),
            "seen": set(self._seen.keys()),
        }

    @property
    def readings(self) -> list:
        """按全局偏移排序的去重后读数（断帧导致的缺口自然保留）。"""
        index = {(e.station, e.seq): e for e in self.decoder.events}
        ordered = sorted(self._seen.items(), key=lambda kv: (kv[1], kv[0]))
        return [index[k] for k, _ in ordered]

    @property
    def stats(self) -> dict:
        return {
            "route": self.route,
            "good": self.decoder.good,
            "bad": self.decoder.bad,
            "noise_bytes": self.decoder.noise_bytes,
            "duplicates": self._dup,
            "packets": self._packets,
            "bytes_in": self._bytes_in,
            "unique_readings": len(self._seen),
        }

    def digest(self) -> str:
        h = hashlib.sha256()
        for r in self.readings:
            h.update(r.digest_line().encode("utf-8"))
            h.update(b"\n")
        return h.hexdigest()
