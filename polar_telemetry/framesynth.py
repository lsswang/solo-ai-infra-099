"""测试与压测用的含噪遥测流生成器（确定性，可复现）。"""

import random

from .protocol import encode_frame, build_payload, DOLLAR

STATIONS = ["长城站", "中山站", "昆仑站", "泰山站", "罗斯海新站", "黄河站"]
REMARKS = [
    "冰架北侧出现裂隙", "能见度良好", "转义$与*符号观测", "阵风夹带雪粒",
    "海冰挤压隆起", "极光干扰强", "例行观测", "冰厚异常\\需复核",
]


def make_frame(seq: int, station: str | None = None,
               wind: float | None = None, ice: float | None = None,
               remarks: str | None = None, rng: random.Random | None = None
               ) -> bytes:
    r = rng or random
    return encode_frame(build_payload(
        station or r.choice(STATIONS), seq,
        f"2026-12-{(seq % 28) + 1:02d}T{(seq % 24):02d}:00:00",
        wind if wind is not None else round(r.uniform(2, 32), 1),
        ice if ice is not None else round(r.uniform(0.3, 4.5), 2),
        remarks if remarks is not None else r.choice(REMARKS)))


def corrupt_frame(frame: bytes, rng: random.Random) -> bytes:
    """制造一个外形像帧但核验必失败的坏帧（改正文不改校验）。"""
    b = bytearray(frame)
    if len(b) > 6:
        pos = rng.randrange(1, len(b) - 4)
        b[pos] ^= 0xFF if b[pos] < 128 else 0x01
        if b[pos] == DOLLAR:
            b[pos] = ord("Z")
    return bytes(b)


def noise_blob(rng: random.Random, n: int) -> bytes:
    """生成不含合法定界结构的噪声字节（可能含伪起始符）。"""
    pool = bytes(range(0x20, 0x7F)) + b"\x00\x01\xff\xfe"
    return bytes(rng.choice(pool) for _ in range(n))


def split_feeds(stream: bytes, size: int = 1) -> list:
    return [stream[i:i + size] for i in range(0, len(stream), size)]


def make_noisy_stream(n_frames: int, seed: int = 20261211,
                      bad_every: int = 37, noise_every: int = 23,
                      duplicate_every: int = 51,
                      rng: random.Random | None = None) -> tuple:
    """生成含噪流与元数据。

    返回 (stream, meta)：
    - meta['valid_seq'] 实际合规帧序号列表（按出现顺序，含重发前的首现）
    - meta['bad'] / meta['noise_runs'] 计数
    """
    r = rng or random.Random(seed)
    chunks: list[bytes] = []
    valid_seq = []
    bad = 0
    noise_runs = 0
    last_good = None
    for seq in range(1, n_frames + 1):
        if seq % noise_every == 0:
            # 噪声区里故意撒伪起始符
            blob = noise_blob(r, r.randrange(1, 12))
            if r.random() < 0.5:
                blob += bytes([DOLLAR]) + noise_blob(r, r.randrange(0, 6))
            chunks.append(blob)
            noise_runs += 1
        if seq % bad_every == 0:
            chunks.append(corrupt_frame(make_frame(seq, rng=r), r))
            bad += 1
            # 坏帧后紧贴一条完好的狂风厚冰警报，考验“不连带吞没”
            alert = make_frame(seq + 10_000_000, rng=r,
                               wind=30.5, ice=4.20,
                               remarks="狂风厚冰红色警报")
            chunks.append(alert)
            valid_seq.append(seq + 10_000_000)
            last_good = alert
        frame = make_frame(seq, rng=r)
        chunks.append(frame)
        valid_seq.append(seq)
        last_good = frame
        if seq % duplicate_every == 0:
            chunks.append(frame)            # 重叠重发
    return b"".join(chunks), {
        "valid_seq": valid_seq, "bad": bad, "noise_runs": noise_runs,
        "last_good": last_good}


def cut_points(total: int, n_cuts: int, seed: int) -> list:
    """三百余点断口：在流上随机挑 n_cuts 个不重复切点。"""
    r = random.Random(seed)
    pts = sorted(r.sample(range(1, total), min(n_cuts, total - 1)))
    return pts
