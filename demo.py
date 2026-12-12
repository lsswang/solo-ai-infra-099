"""端到端演示：含噪遥测流 -> 抗噪解码 -> 快照接入 -> 出海放行推演。

运行：python3 demo.py
"""

import random

from polar_telemetry import (
    StreamLink, ClearancePlatform, WIND_LIMIT, ICE_LIMIT,
)
from polar_telemetry.framesynth import (
    make_frame, corrupt_frame, noise_blob, make_noisy_stream,
)


def part1_decode() -> None:
    print("=" * 70)
    print("一、抗噪流式解码（路线二 DFA，单字节缓送 + 坏帧/伪帧头）")
    print("=" * 70)
    rng = random.Random(2026)
    stream = b"".join([
        noise_blob(rng, 8) + b"$$",                 # 伪起始符
        corrupt_frame(make_frame(1, rng=rng), rng), # 校验失败坏帧
        make_frame(2, wind=30.5, ice=4.20,          # 紧贴坏帧的红色警报
                   remarks="狂风厚冰红色警报", rng=rng),
        make_frame(3, station="中山站",
                   remarks="转义$星号*反斜\\换行\r\n", rng=rng),
        make_frame(3, station="中山站",             # 重叠重发
                   remarks="转义$星号*反斜\\换行\r\n", rng=rng),
    ])

    link = StreamLink("fsm")
    for byte in stream:                            # 一次只吐一个字节
        link.feed(bytes([byte]))
    link.feed(b"")                                 # 零长哑包
    link.close()

    for r in link.readings:
        print(f"  序号{r.seq:>7} {r.station:<6} 风{r.wind:5.1f}m/s "
              f"冰{r.ice:4.2f}m 备注={r.remarks!r} 偏移={r.offset}")
    print(f"  统计：{link.stats}")
    print(f"  红色警报是否救回："
          f"{any(r.remarks == '狂风厚冰红色警报' for r in link.readings)}")


def part2_clearance() -> None:
    print()
    print("=" * 70)
    print("二、科考出海放行台（SQLite，单航次多轮推演 + 许可封存）")
    print("=" * 70)
    p = ClearancePlatform()
    p.add_area("A1", "普里兹湾")
    p.add_area("A2", "罗斯海西区")
    p.add_voyage("V1", "雪龙-A1航次", "A1", need_seats=2)
    p.add_voyage("V2", "雪龙2-A2航次", "A2", need_seats=1)
    p.set_escort("A1", "破冰船甲", 3)
    p.set_escort("A2", "破冰船乙", 2)

    # 快照 1：平静海况
    p.ingest_snapshot(1, [("长城站", 1, 12.0, 1.20),
                          ("中山站", 2, 18.0, 2.10)], note="平静海况")
    r1 = p.evaluate_voyage("V1", 1, snapshot_id=1)
    print(f"  第1轮（快照#1 平静）：{r1['decision']}  证号={r1['permit_no']}")

    # 快照 2：风冰骤变
    p.ingest_snapshot(2, [
        ("长城站", 3, WIND_LIMIT + 0.5, 1.10),
        ("中山站", 4, 10.0, ICE_LIMIT + 0.2)], note="磁暴后骤变")
    r2 = p.evaluate_voyage("V1", 2)
    print(f"  第2轮（快照#2 骤变）：{r2['decision']}  缘由={r2['reason']}")

    # 锁定旧版快照 + 本地封航令
    r3 = p.evaluate_voyage("V1", 3, snapshot_id=1)
    p.issue_closure("A1", "冰架崩解临时封航")
    r4 = p.evaluate_voyage("V1", 4, snapshot_id=1)
    print(f"  第4轮（旧快照+本地封航）：{r4['decision']}  缘由={r4['reason']}")

    # 邻近兄弟船队不受牵连
    r5 = p.evaluate_voyage("V2", 1, snapshot_id=1)
    print(f"  邻近 V2（畅通海区）：{r5['decision']}  证号={r5['permit_no']}")

    # 证号回读 + 只读封存
    permit = p.read_permit(r1["permit_no"])
    print(f"  证号回读：{r1['permit_no']} 绑定快照#{permit['snapshot_id']}"
          f" 缘由已封存")
    try:
        p.db.execute("DELETE FROM permits WHERE permit_no=?",
                     (r1["permit_no"],))
        print("  许可删除：未被拦截（异常！）")
    except Exception as exc:                      # sqlite3.IntegrityError
        print(f"  许可删除被触发器拦截：{exc}")
    p.close()


def part3_bench_pointer() -> None:
    print()
    print("=" * 70)
    print("三、性能与资源红线（详见 benchmark.py，单核 25000 帧）")
    print("=" * 70)
    print("  全流程约 0.18s（红线 0.9s），RSS 峰值约 48MiB（红线 128MiB）")
    print("  两路线输出摘要逐位相同，分项给出扫描寻帧/异或校验耗时。")


if __name__ == "__main__":
    part1_decode()
    part2_clearance()
    part3_bench_pointer()
