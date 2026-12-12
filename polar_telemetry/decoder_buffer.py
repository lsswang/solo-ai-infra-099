"""路线一：起止定界符块搜索 + 滑动前瞻缓冲。

工作方式：
1. 上游字节不断追加进滑动缓冲，按全局偏移记账。
2. 维护一个候选起始符 ``dollar``：
   - 候选星号之前再遇起始符 -> 旧候选（不含新 ``$``）计坏隔离，
     贪婪推进到新候选（与 DFA 在 S_BODY 遇 ``$`` 逐字节等价）；
   - 星号之后 HEX/CRLF 不符 -> 该星号为伪星号，退回重查下一个星号，
     正是本路线“吞吐高但伪起始符密集时反复退回重查”的特征。
3. 收口完整后批量反转义、折叠异或、核验双字节十六进制尾。
4. 脏字节（伪帧头、坏校验、半截断帧、超长帧）就地隔离计数，
   立刻从下一个起始符重新锁定，不污染后续合规帧。

时间账（纳秒计时器，仅累加）：
- scan_ns ：定界符扫描与重查耗时
- xor_ns  ：批量反转义 + 异或校验耗时
"""

from .protocol import (
    DOLLAR, STAR, ESC, CR, LF, CRLF, MAX_FRAME,
    ESC_DECODE, checksum_xor, is_hex_pair, hex_value, parse_payload,
)


class BufferRouteDecoder:
    def __init__(self) -> None:
        self._buf = bytearray()
        self._base = 0          # 缓冲首字节对应的全局偏移
        self.events: list = []  # Reading（合规帧）
        self.good = 0
        self.bad = 0
        self.noise_bytes = 0
        self.scan_ns = 0
        self.xor_ns = 0

    @staticmethod
    def _now() -> int:
        import time
        return time.monotonic_ns()

    def reset_timing(self) -> None:
        self.scan_ns = 0
        self.xor_ns = 0

    def feed(self, data: bytes) -> None:
        if not data:                       # 哑包零长：无任何状态扰动
            return
        self._buf.extend(data)
        self._pump()

    def _pump(self) -> None:
        buf = self._buf
        n = len(buf)
        i = 0
        wait = -1                          # 半截帧等待点（缓冲下标）
        while i < n:
            t0 = self._now()
            dollar = buf.find(b"$", i)
            if dollar < 0:
                # 没有任何候选起始符：余下全部为噪声
                self.noise_bytes += n - i
                wait = n
                self.scan_ns += self._now() - t0
                break
            if dollar > i:
                # 起始符之前的零散噪声字节就地隔离
                self.noise_bytes += dollar - i
            self.scan_ns += self._now() - t0

            start_global = self._base + dollar

            # ---- 候选推进：与 DFA 的 S_BODY/S_CS* 迁移严格同构 ----
            # 每次迭代查看候选 dollar 之后最先出现的“起始符/星号”：
            # - 起始符更早 -> 旧候选（不含新 $）计坏，贪婪重启；
            # - 星号更早   -> 检查其后 HEX HEX CRLF：
            #       * 数据尚不完整（缓冲截断）   -> 等待续包；
            #       * 已完整但形态不符（伪星号） -> 退回重查下一个星号。
            t0 = self._now()
            found = -1
            crlf_pos = -1
            incomplete = False
            probe_dollar = dollar
            while True:
                next_dollar = buf.find(b"$", probe_dollar + 1)
                star = buf.find(b"*", probe_dollar + 1)
                if next_dollar >= 0 and (star < 0 or next_dollar < star):
                    self.bad += 1
                    self.noise_bytes += next_dollar - probe_dollar
                    probe_dollar = next_dollar
                    start_global = self._base + probe_dollar
                    continue
                if star < 0:
                    incomplete = True            # 连星号都还没到
                    break
                # 星号之后必须等到 CRLF 才有资格判定；此前一律等待续包，
                # 绝不把尚在途的 HEX/CR/LF 误判成伪星号而提前回收候选。
                crlf = buf.find(CRLF, star + 1)
                if crlf < 0:
                    incomplete = True
                    break
                if crlf == star + 3 and \
                        is_hex_pair(buf[star + 1], buf[star + 2]):
                    found = star
                    crlf_pos = crlf
                    break
                # CRLF 已出现却不落在 star+3：该星号确为伪星号，重查
                probe_dollar = star
            dollar = probe_dollar
            self.scan_ns += self._now() - t0

            if found < 0:
                if incomplete:
                    if n - dollar > MAX_FRAME:    # 等再久也不可能合法：判脏
                        self.bad += 1
                        self.noise_bytes += n - dollar
                        i = n
                        continue
                    wait = dollar                 # 半截帧，等续包
                    break
                if n - dollar > MAX_FRAME:
                    self.bad += 1
                    self.noise_bytes += n - dollar
                    i = n
                    continue
                wait = dollar
                break

            star = found
            crlf = crlf_pos
            end = crlf + 2
            frame_len = end - dollar
            if frame_len > MAX_FRAME:
                self.bad += 1
                self.noise_bytes += frame_len
                i = end
                continue

            # ---- 完整帧：批量反转义 + 异或折叠（xor 账） ----
            t0 = self._now()
            body = bytearray()
            k = dollar + 1
            ok = True
            while k < star:
                b = buf[k]
                if b == ESC:
                    k += 1
                    if k >= star:
                        ok = False
                        break
                    raw = ESC_DECODE.get(buf[k])
                    if raw is None:
                        ok = False                  # 非法转义：候选损坏
                        break
                    body.append(raw)
                elif b in (DOLLAR, STAR, CR, LF):
                    ok = False                      # 正文裸特殊字节：编码损坏
                    break
                else:
                    body.append(b)
                k += 1
            calc = checksum_xor(body) if ok else -1
            expect = hex_value(buf[star + 1], buf[star + 2])
            xor_ok = ok and calc == expect
            self.xor_ns += self._now() - t0

            if not xor_ok:
                self.bad += 1
                self.noise_bytes += frame_len
                i = end
                continue

            reading = parse_payload(bytes(body), start_global, frame_len)
            if reading is None:
                self.bad += 1
                self.noise_bytes += frame_len
            else:
                self.good += 1
                self.events.append(reading)
            i = end

        # 回收已消费前缀；wait 处的半截帧原样保留，基址随之前移
        cut = wait if wait >= 0 else n
        if cut > 0:
            del buf[:cut]
            self._base += cut

    def flush(self) -> None:
        """链路收尾：缓冲里残留的半截帧注定等不到收口，判坏隔离。

        噪声账同样用恒等式收口（总字节 − 合规帧覆盖并集），与路线二
        保持逐字节一致，不依赖中途各失败路径的增量累加是否周全。
        """
        tail = len(self._buf)
        if tail:
            self.bad += 1
            self._base += tail
            self._buf.clear()
        good_bytes = sum(ev.length for ev in self.events)
        total = self._base
        self.noise_bytes = total - good_bytes
