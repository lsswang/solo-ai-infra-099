"""路线二：单字节确定性有限状态自动机（DFA）。

每个字节经过一次确定性状态迁移，绝不回退重读，因此：
- 驻留内存恒定：仅一个定长体缓冲（MAX_FRAME）加标量状态；
- 伪起始符/坏帧只把当前候选标记为脏，状态机立刻在后续字节上重新锁定；
- 异或值随正文推进即时折叠，不做第二趟扫描。

关键抗噪约定（与路线一保持同一判定语义）：
- 正文里再遇起始符 ``$``：旧候选就地作废、计一次坏帧，本字节作为新候选起点；
- 转义符后跟非法字母码：**不立即致命**，仅给候选打 ``damaged`` 标记并
  继续状态迁移（若该字母码恰为 ``$`` 等定界字节，定界处理照常进行），
  到收口时统一隔离。这样噪声区孤立的 ``\\$`` 不会吞掉紧随的完好帧；
- 校验失败、收口畸形、超长：脏候选隔离，进入 BADSKIP 等下一个起始符。

状态：
    S_INTER     帧间噪声区，等待起始符
    S_BODY      正文中
    S_ESC       刚收到转义符，等待字母码
    S_CS1/CS2   双字节十六进制校验尾
    S_CR/S_LF   收口 CR/LF
    S_BADSKIP   已判脏的帧，跳到本帧结束，遇新起始符即重新锁定
"""

from .protocol import (
    DOLLAR, STAR, ESC, CR, LF, MAX_FRAME,
    ESC_DECODE, is_hex_pair, hex_value, parse_payload,
)

S_INTER, S_BODY, S_ESC, S_CS1, S_CS2, S_CR, S_LF, S_BADSKIP = range(8)


class FsmRouteDecoder:
    def __init__(self, scan_only: bool = False) -> None:
        self._state = S_INTER
        self._body = bytearray(MAX_FRAME)
        self._blen = 0
        self._xor = 0
        self._cs = 0
        self._start = 0
        self._total = 0          # 已消费字节总数 == 下一字节全局偏移
        self._damaged = False    # 候选帧结构损坏标记（非法转义等）
        self.events: list = []
        self.good = 0
        self.bad = 0
        self.noise_bytes = 0
        # scan_only=True 时不做反转义/异或折叠，用于拆分扫描寻帧账
        self.scan_only = scan_only

    def reset_timing(self) -> None:
        pass

    @property
    def offset(self) -> int:
        return self._total

    def feed(self, data: bytes) -> None:
        state = self._state
        body = self._body
        blen = self._blen
        xor = self._xor
        cs = self._cs
        start = self._start
        total = self._total
        good = self.good
        bad = self.bad
        noise = self.noise_bytes
        damaged = self._damaged
        scan_only = self.scan_only
        dec = ESC_DECODE
        events = self.events

        for b in data:
            total += 1

            if state == S_INTER:
                if b == DOLLAR:
                    state = S_BODY
                    blen = 0
                    xor = 0
                    damaged = False
                    start = total - 1
                else:
                    noise += 1
                continue

            if state == S_BADSKIP:
                # 脏帧隔离中：任何新起始符都立即重新锁定
                if b == DOLLAR:
                    state = S_BODY
                    blen = 0
                    xor = 0
                    damaged = False
                    start = total - 1
                else:
                    noise += 1
                continue

            if state == S_BODY:
                if b == DOLLAR:                 # 伪起始符：就地重启候选帧
                    bad += 1
                    noise += (total - 1) - start  # 旧候选整段隔离（不含本$）
                    state = S_BODY
                    blen = 0
                    xor = 0
                    damaged = False
                    start = total - 1           # 本字节即新候选起点
                    continue
                if b == STAR:
                    state = S_CS1
                    continue
                if b == ESC:
                    state = S_ESC
                    continue
                if b == CR or b == LF:          # 收口前裸换行：断帧
                    bad += 1
                    noise += total - start
                    state = S_INTER
                    continue
                blen += 1
                if blen >= MAX_FRAME:           # 超长：就地判脏
                    bad += 1
                    noise += total - start
                    state = S_BADSKIP
                    continue
                body[blen - 1] = b
                if not scan_only:
                    xor ^= b
                continue

            if state == S_ESC:
                raw = dec.get(b)
                if raw is None:
                    # 非法转义码：不致命，标记损坏后继续迁移；
                    # 若该字节本身是定界符，交给下一轮正常状态处理。
                    damaged = True
                    if b == DOLLAR:
                        bad += 1
                        noise += (total - 1) - start
                        state = S_BODY
                        blen = 0
                        xor = 0
                        damaged = False
                        start = total - 1
                        continue
                    if b == STAR:
                        state = S_CS1
                        continue
                    if b == ESC:
                        state = S_ESC
                        continue
                    if b == CR or b == LF:
                        bad += 1
                        noise += total - start
                        state = S_INTER
                        continue
                    # 普通乱码字节：不进正文，仅保留损坏标记
                    state = S_BODY
                    continue
                blen += 1
                if blen >= MAX_FRAME:
                    bad += 1
                    noise += total - start
                    state = S_BADSKIP
                    continue
                body[blen - 1] = raw
                if not scan_only:
                    xor ^= raw
                state = S_BODY
                continue

            if state == S_CS1:
                if not (0x30 <= b <= 0x39 or 0x41 <= b <= 0x46):
                    # 校验首字节非法：本候选已坏，但继续确定性迁移，
                    # 后续若出现新起始符可立即重锁（与路线一回溯重查等价）
                    bad += 1
                    noise += total - start
                    state = S_BADSKIP
                    if b == DOLLAR:
                        state = S_BODY
                        blen = 0
                        xor = 0
                        damaged = False
                        start = total - 1
                    continue
                cs = b
                state = S_CS2
                continue

            if state == S_CS2:
                if not (0x30 <= b <= 0x39 or 0x41 <= b <= 0x46) \
                        or not is_hex_pair(cs, b):
                    bad += 1
                    noise += total - start
                    state = S_BADSKIP
                    if b == DOLLAR:
                        state = S_BODY
                        blen = 0
                        xor = 0
                        damaged = False
                        start = total - 1
                    continue
                if damaged:
                    # 结构损坏候选即便校验尾合法也必须隔离
                    bad += 1
                    noise += total - start
                    state = S_BADSKIP
                    continue
                if not scan_only and hex_value(cs, b) != xor:
                    bad += 1                      # 异或核验失败
                    noise += total - start        # 截至校验尾整段
                    state = S_BADSKIP             # 收口 CR/LF 在 BADSKIP 计噪声
                    continue
                state = S_CR
                continue

            if state == S_CR:
                if b != CR:
                    bad += 1
                    noise += total - start
                    state = S_BADSKIP
                    continue
                state = S_LF
                continue

            # state == S_LF
            if b != LF:
                bad += 1
                noise += total - start
                state = S_BADSKIP
                continue

            frame_len = total - start
            payload = bytes(body[:blen])
            reading = parse_payload(payload, start, frame_len)
            if reading is None or scan_only:
                bad += 1
                noise += frame_len
            else:
                good += 1
                events.append(reading)
            state = S_INTER
            damaged = False

        # 标量回写
        self._state = state
        self._blen = blen
        self._xor = xor
        self._cs = cs
        self._start = start
        self._total = total
        self._damaged = damaged
        self.good = good
        self.bad = bad
        self.noise_bytes = noise

    def flush(self) -> None:
        """残留在任何非 INTER 状态的半截帧判脏隔离。

        最后用恒等式收口噪声账：流中任一字节要么属于某条合规帧，
        要么是被隔离的噪声；合规帧区间互不重叠，故并集即长度之和。
        这样无论中途经由哪条失败路径，最终噪声计数都精确且两路线一致。
        """
        if self._state not in (S_INTER, S_BADSKIP):
            self.bad += 1
        self._state = S_INTER
        self._blen = 0
        self._damaged = False
        good_bytes = sum(ev.length for ev in self.events)
        self.noise_bytes = self._total - good_bytes
