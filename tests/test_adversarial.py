"""对抗性等价性测试：多随机种子 × 多喂入粒度 × 多噪声形态。

不依赖固定用例，用大量确定性随机流把两条解码路线逼到边角，
要求 good/bad/noise/读数集合/摘要全部逐位一致。
"""

import random
import unittest

from polar_telemetry import (
    StreamLink, encode_frame, build_payload, DOLLAR, STAR, ESC,
)
from polar_telemetry.protocol import CRLF
from polar_telemetry.framesynth import make_frame, corrupt_frame, noise_blob


def adversarial_stream(seed: int, n: int = 400) -> bytes:
    r = random.Random(seed)
    out = bytearray()
    for seq in range(n):
        roll = r.random()
        if roll < 0.18:
            # 噪声段，刻意塞入伪起始符、伪星号、孤立转义符
            blob = bytearray(noise_blob(r, r.randrange(0, 14)))
            for _ in range(r.randrange(0, 3)):
                blob.insert(r.randrange(len(blob) + 1), DOLLAR)
            for _ in range(r.randrange(0, 2)):
                blob.insert(r.randrange(len(blob) + 1), STAR)
            blob += bytes([ESC]) + bytes([r.choice(b"$*X\\\r\n")])
            out += blob
        if roll < 0.12:
            out += corrupt_frame(make_frame(seq, rng=r), r)
            # 坏帧后紧贴警报
            out += make_frame(seq + 5_000_000, rng=r, wind=30.0, ice=4.0,
                              remarks="狂风厚冰红色警报")
        if roll < 0.08:
            f = make_frame(seq, rng=r)
            out += f + f                      # 重叠重发
        else:
            # 正文中含全部需要转义的特殊字符
            out += make_frame(seq, rng=r,
                              remarks=r.choice([
                                  "$*\\特殊", "换行\r\n测试", "正常备注",
                                  "\\D\\A\\B\\R\\N"]))
    return bytes(out)


def feed_chunks(data: bytes, mode: str, r: random.Random):
    if mode == "whole":
        return [data]
    if mode == "byte":
        return [bytes([b]) for b in data]
    if mode == "fixed":
        k = r.choice([1, 2, 3, 5, 7, 13, 64])
        return [data[i:i + k] for i in range(0, len(data), k)]
    # 随机长度包，含零长哑包
    chunks, i = [], 0
    while i < len(data):
        if r.random() < 0.1:
            chunks.append(b"")
        step = r.randrange(0, 9)
        chunks.append(data[i:i + step])
        i += step
    return chunks


class TestAdversarialEquivalence(unittest.TestCase):
    def test_seeds_and_granularities(self):
        r = random.Random(99)
        for seed in range(8):
            stream = adversarial_stream(1000 + seed)
            for mode in ("whole", "byte", "fixed", "random"):
                chunks = feed_chunks(stream, mode, r)
                lb = StreamLink("buffer")
                lf = StreamLink("fsm")
                for c in chunks:
                    lb.feed(c)
                    lf.feed(c)
                lb.close()
                lf.close()
                with self.subTest(seed=seed, mode=mode):
                    self.assertEqual(lb.digest(), lf.digest())
                    self.assertEqual(lb.stats["good"], lf.stats["good"])
                    self.assertEqual(lb.stats["bad"], lf.stats["bad"])
                    self.assertEqual(lb.stats["noise_bytes"],
                                     lf.stats["noise_bytes"])
                    # 噪声 + 好帧覆盖 = 总字节，恒等式自检
                    good_bytes = sum(e.length for e in lf.decoder.events)
                    self.assertEqual(
                        lf.stats["noise_bytes"] + good_bytes, len(stream))
                    # 所有贴坏帧的警报都被救回
                    alerts = [x for x in lf.readings
                              if x.remarks == "狂风厚冰红色警报"]
                    self.assertTrue(len(alerts) >= 1)

    def test_truncated_every_position(self):
        """在每条帧的每个字节位置劈开，两路线都必须无损重组。"""
        f = make_frame(7, station="昆仑站",
                       remarks="全转义$星号*反斜\\回车\r换行\n")
        for cut in range(1, len(f)):
            for route in ("buffer", "fsm"):
                link = StreamLink(route)
                link.feed(f[:cut])
                link.feed(f[cut:])
                link.close()
                self.assertEqual(len(link.readings), 1,
                                 f"{route} cut={cut}")
                self.assertEqual(link.readings[0].remarks,
                                 "全转义$星号*反斜\\回车\r换行\n")

    def test_garbage_between_close_and_next(self):
        """收口 CRLF 与下一帧起始符之间任意乱码不影响对齐。"""
        r = random.Random(77)
        f1 = make_frame(1)
        f2 = make_frame(2)
        stream = f1 + noise_blob(r, 30) + f2
        for route in ("buffer", "fsm"):
            link = StreamLink(route)
            for c in feed_chunks(stream, "random", r):
                link.feed(c)
            link.close()
            self.assertEqual([x.seq for x in link.readings], [1, 2])


if __name__ == "__main__":
    unittest.main(verbosity=2)
