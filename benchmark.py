"""验收第三道：单核 25000 条含噪浮标帧性能与资源红线。

红线：
- 全流程墙钟 <= 900 ms（单核，含喂包、解码、去重、摘要）；
- 常驻内存峰值 < 128 MiB；
- 分项给出 扫描寻帧(scan) 与 异或校验(xor) 两笔时间；
- 两条路线输出摘要逐位相同。

计时口径：
- buffer 路线内部已按 scan_ns / xor_ns 分账；
- fsm 路线为即时折叠，用同一条流再跑一遍 scan_only 自动机（仅状态迁移、
  不做反转义与异或折叠），两趟之差即异或校验耗时，扫描账即 scan_only 趟。
内存口径：resource.getrusage 读进程 RSS 峰值，并扣除解释器基线。
"""

import resource
import sys
import time

from polar_telemetry import StreamLink
from polar_telemetry.framesynth import make_noisy_stream

N_FRAMES = 25000
TIME_BUDGET_MS = 900.0
MEM_BUDGET_MIB = 128.0


def rss_mib() -> float:
    # Linux: ru_maxrss 单位 KiB
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0


def run_benchmark(n_frames: int = N_FRAMES) -> dict:
    baseline_rss = rss_mib()

    t0 = time.perf_counter()
    stream, meta = make_noisy_stream(n_frames, seed=20261211)
    t_gen = time.perf_counter() - t0
    stream_mib = len(stream) / (1 << 20)

    results = {}
    digests = {}
    for route in ("fsm", "buffer"):
        t0 = time.perf_counter()
        link = StreamLink(route)
        link.feed(stream)              # 整包喂入（等价性已在第一道按多粒度验证）
        link.close()
        digest = link.digest()
        t_total = time.perf_counter() - t0
        digests[route] = digest
        results[route] = {
            "total_ms": t_total * 1000.0,
            "stats": link.stats,
        }
        if route == "buffer":
            dec = link.decoder
            results[route]["scan_ms"] = dec.scan_ns / 1e6
            results[route]["xor_ms"] = dec.xor_ns / 1e6
        else:
            # scan_only 趟：仅状态迁移与定界，不折叠异或
            from polar_telemetry.decoder_fsm import FsmRouteDecoder
            t1 = time.perf_counter()
            scan_dec = FsmRouteDecoder(scan_only=True)
            scan_dec.feed(stream)
            scan_dec.flush()
            t_scan = time.perf_counter() - t1
            results[route]["scan_ms"] = t_scan * 1000.0
            results[route]["xor_ms"] = max(
                0.0, results[route]["total_ms"] - t_scan * 1000.0)

    peak_rss = rss_mib()
    return {
        "n_frames": n_frames,
        "stream_bytes": len(stream),
        "stream_mib": stream_mib,
        "gen_ms": t_gen * 1000.0,
        "baseline_rss_mib": baseline_rss,
        "peak_rss_mib": peak_rss,
        "incremental_rss_mib": peak_rss - baseline_rss,
        "results": results,
        "digests": digests,
        "meta": {k: v for k, v in meta.items() if k != "last_good"},
    }


def main() -> int:
    r = run_benchmark()
    print("=" * 72)
    print(f"单核含噪遥测压测：{r['n_frames']} 帧，"
          f"流长度 {r['stream_bytes']} 字节（{r['stream_mib']:.2f} MiB）")
    print(f"含噪构造：坏帧 {r['meta']['bad']}，噪声段 {r['meta']['noise_runs']}")
    print("-" * 72)
    ok = True
    for route, x in r["results"].items():
        within = x["total_ms"] <= TIME_BUDGET_MS
        ok &= within
        print(f"[{route:6s}] 全流程 {x['total_ms']:8.2f} ms "
              f"(预算 {TIME_BUDGET_MS:.0f} ms, {'PASS' if within else 'FAIL'})")
        print(f"           扫描寻帧 {x['scan_ms']:7.2f} ms | "
              f"异或校验 {x['xor_ms']:7.2f} ms")
        s = x["stats"]
        print(f"           合规 {s['good']}  坏帧 {s['bad']}  "
              f"重发去重 {s['duplicates']}  去重读数 {s['unique_readings']}")
    print("-" * 72)
    same = r["digests"]["fsm"] == r["digests"]["buffer"]
    ok &= same
    print(f"两路线摘要逐位相同：{'PASS' if same else 'FAIL'}")
    print(f"  digest = {r['digests']['fsm']}")
    mem_ok = r["peak_rss_mib"] < MEM_BUDGET_MIB
    ok &= mem_ok
    print(f"RSS 峰值 {r['peak_rss_mib']:.1f} MiB（解释器基线 "
          f"{r['baseline_rss_mib']:.1f}，本任务增量 "
          f"{r['incremental_rss_mib']:.1f}），红线 {MEM_BUDGET_MIB:.0f} MiB："
          f"{'PASS' if mem_ok else 'FAIL'}")
    print("=" * 72)
    print("总判定：", "PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
