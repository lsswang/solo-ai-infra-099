"""旧版值班程序：按换行符硬切文本块，块内任何报错即整块作废。

用于复现题目描述的历史故障：
- 跨包拆开的转义符/汉字被拼碎；
- 坏帧若丢失自己的换行，会和紧随其后的完好海冰警报粘成一块，
  整块作废 -> 狂风厚冰预警被连带吞没。
"""

from .protocol import (
    STAR, ESC, ESC_DECODE,
    checksum_xor, is_hex_pair, hex_value, parse_payload,
)


class LegacyBlockDecoder:
    def __init__(self) -> None:
        self._buf = bytearray()
        self.events: list = []
        self.dropped_blocks = 0
        self.dropped_bytes = 0
        self.swallowed_alert_frames = 0   # 被粘块连累吞掉的完好帧数

    def feed(self, data: bytes) -> None:
        self._buf.extend(data)
        while True:
            nl = self._buf.find(b"\n")
            if nl < 0:
                return
            block = bytes(self._buf[:nl + 1])
            del self._buf[:nl + 1]
            self._handle_block(block)

    def _handle_block(self, block: bytes) -> None:
        # 块内恰好一个帧、起止齐全、校验通过才算数，否则整块作废
        stripped = block.rstrip(b"\r\n")
        if not stripped.startswith(b"$") or block.count(b"$") != 1:
            self._drop(block, glued=block.count(b"$") > 1)
            return
        star = stripped.find(b"*")
        if star < 0 or len(stripped) - star != 3:
            self._drop(block, glued=False)
            return
        if not is_hex_pair(stripped[star + 1], stripped[star + 2]):
            self._drop(block, glued=False)
            return
        body = bytearray()
        k = 1
        ok = True
        while k < star:
            b = stripped[k]
            if b == ESC:
                k += 1
                if k >= star or stripped[k] not in ESC_DECODE:
                    ok = False
                    break
                body.append(ESC_DECODE[stripped[k]])
            else:
                body.append(b)
            k += 1
        if not ok or checksum_xor(body) != hex_value(stripped[star + 1],
                                                     stripped[star + 2]):
            self._drop(block, glued=False)
            return
        reading = parse_payload(bytes(body), 0, len(block))
        if reading is None:
            self._drop(block, glued=False)
            return
        self.events.append(reading)

    def _drop(self, block: bytes, glued: bool) -> None:
        self.dropped_blocks += 1
        self.dropped_bytes += len(block)
        if glued:
            # 一个块里粘进多个起始符：除坏帧外的完好帧全部被连累
            self.swallowed_alert_frames += block.count(b"$") - 1

    def flush(self) -> None:
        if self._buf:
            self.dropped_blocks += 1
            self.dropped_bytes += len(self._buf)
            self._buf.clear()
