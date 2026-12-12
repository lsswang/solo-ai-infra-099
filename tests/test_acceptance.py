"""验收第一道 + 第二道：流式解码等价性 与 出海放行台四维核查。"""

import os
import sqlite3
import unittest

from polar_telemetry import (
    StreamLink, LegacyBlockDecoder, ClearancePlatform,
    encode_frame, build_payload, DOLLAR, WIND_LIMIT, ICE_LIMIT,
)
from polar_telemetry.framesynth import (
    make_noisy_stream, make_frame, corrupt_frame, noise_blob, cut_points,
)


def _run(route, stream, feeds=None):
    link = StreamLink(route)
    if feeds is None:
        feeds = [stream]
    for ch in feeds:
        link.feed(ch)
    link.close()
    return link


class Test1StreamingEquivalence(unittest.TestCase):
    def setUp(self):
        self.stream, self.meta = make_noisy_stream(600, seed=42)

    def _assert_equivalent(self, feeds, expect_unique):
        lb = _run("buffer", self.stream, feeds)
        lf = _run("fsm", self.stream, feeds)
        # 逐位相同的输出摘要
        self.assertEqual(lb.digest(), lf.digest())
        # 计数完全一致
        self.assertEqual(lb.stats["good"], lf.stats["good"])
        self.assertEqual(lb.stats["bad"], lf.stats["bad"])
        self.assertEqual(lb.stats["noise_bytes"], lf.stats["noise_bytes"])
        self.assertEqual(len(lb.readings), expect_unique)
        # 偏移、长度、载荷逐字段一致
        for rb, rf in zip(lb.readings, lf.readings):
            self.assertEqual(rb.station, rf.station)
            self.assertEqual(rb.seq, rf.seq)
            self.assertEqual(rb.payload, rf.payload)
            self.assertEqual(rb.offset, rf.offset)
            self.assertEqual(rb.length, rf.length)
            self.assertEqual(rb.wind, rf.wind)
            self.assertEqual(rb.ice, rf.ice)
        return lb, lf

    def test_a_empty_packets(self):
        """零长哑包穿插，结果与整包吞下一致。"""
        feeds = [b"", b"", self.stream, b"", b""]
        whole = _run("fsm", self.stream, [self.stream])
        link = _run("fsm", self.stream, feeds)
        self.assertEqual(link.digest(), whole.digest())
        self.assertEqual(link.stats["packets"], 5)

    def test_b_single_byte_feed(self):
        """一次仅吐一个字节。"""
        feeds = [bytes([b]) for b in self.stream]
        self._assert_equivalent(feeds, _run("fsm", self.stream).stats["unique_readings"])

    def test_c_300plus_cuts(self):
        """三百余点断口随机劈切，含转义符与汉字拦腰砍断。"""
        pts = cut_points(len(self.stream), 333, seed=7)
        feeds, prev = [], 0
        for p in pts:
            feeds.append(self.stream[prev:p])
            prev = p
        feeds.append(self.stream[prev:])
        self.assertEqual(len(feeds), 334)
        self._assert_equivalent(feeds, _run("fsm", self.stream).stats["unique_readings"])

        # 专门构造：转义序列 \D 与三字节汉字在断口两侧
        f = make_frame(9001, station="罗斯海新站",
                       remarks="断$裂*汉\\字\r\n测试")
        for cut in range(1, len(f)):
            link = _run("fsm", f, [f[:cut], f[cut:]])
            self.assertEqual(len(link.readings), 1, f"cut={cut}")
            self.assertEqual(link.readings[0].remarks, "断$裂*汉\\字\r\n测试")

    def test_d_bad_and_pseudo_resync(self):
        """坏帧 + 伪起始符后迅速重锁，且不吞紧贴的完好警报。"""
        rng_stream = self.stream
        link = _run("fsm", rng_stream)
        alerts = [r for r in link.readings if r.remarks == "狂风厚冰红色警报"]
        self.assertEqual(len(alerts), self.meta["bad"])
        # 无畸变读数外泄：所有读数均能回溯到合规帧边界
        for r in link.readings:
            self.assertEqual(rng_stream[r.offset:r.offset + 1], b"$")
            self.assertEqual(rng_stream[r.offset + r.length - 2:
                                        r.offset + r.length], b"\r\n")

        # 密集伪起始符：$$$ 噪声后接真帧
        dense = b"$$$" + noise_blob(__import__("random").Random(1), 20) \
            + b"$PBUOY,NOISE\x00garbage*00\r\n" + make_frame(3, station="长城站")
        lb, lf = _run("buffer", dense), _run("fsm", dense)
        self.assertEqual(lb.digest(), lf.digest())
        self.assertEqual(len(lf.readings), 1)
        self.assertEqual(lf.readings[0].station, "长城站")

    def test_e_overlap_retransmit(self):
        """重叠重发去重，首见帧保留。"""
        f1 = make_frame(11, station="中山站")
        f2 = make_frame(12, station="泰山站")
        overlap = f1 + f2 + f1 + f2 + f2          # 后三帧全为重发
        link = _run("fsm", overlap)
        self.assertEqual(link.stats["duplicates"], 3)
        self.assertEqual(len(link.readings), 2)
        self.assertEqual([r.seq for r in link.readings], [11, 12])

    def test_f_offset_resume(self):
        """断链后凭偏移位与已见序号续接，重叠重发精确去重、偏移对齐。"""
        cut = len(self.stream) // 2
        head, tail = self.stream[:cut], self.stream[cut:]
        link = StreamLink("fsm")
        link.feed(head)
        token = link.resume_token()

        # 重连：从断点前 40 字节处重叠重发，偏移位由链路层重新标定
        overlap = 40
        resume_off = token["offset"] - overlap
        link2 = StreamLink("fsm")
        link2.decoder._total = resume_off
        link2.feed(self.stream[resume_off:])
        link2.close()

        whole = _run("fsm", self.stream)
        # 第二条链路只持有重叠区+尾段；其读数必须与整包流中同帧逐位对齐
        tail_keys = {(r.station, r.seq) for r in link2.readings}
        whole_map = {(r.station, r.seq): r for r in whole.readings}
        self.assertTrue(tail_keys.issubset(set(whole_map)))
        for r in link2.readings:
            w = whole_map[(r.station, r.seq)]
            self.assertEqual(r.offset, w.offset)
            self.assertEqual(r.length, w.length)
            self.assertEqual(r.payload, w.payload)
        # 重叠区内无重复上送
        self.assertEqual(len(link2.readings),
                         len({(r.station, r.seq) for r in link2.readings}))

        # 两段拼接（去重后）与整包吞下的摘要逐位相同
        merged = StreamLink("fsm")
        merged.feed(head)
        merged.feed(self.stream[cut:])
        merged.close()
        self.assertEqual(merged.digest(), whole.digest())

    def test_g_legacy_fault_reproduction(self):
        """复现旧程序按换行丢块、吞没后续海冰警报的故障。"""
        good_alert = make_frame(888, wind=31.0, ice=4.10,
                                remarks="狂风厚冰红色警报")
        # 坏帧被截断、丢掉自己的换行，与完好警报粘在同一块
        bad = corrupt_frame(make_frame(777), __import__("random").Random(3))
        glued = bad[:-2] + good_alert
        legacy = LegacyBlockDecoder()
        legacy.feed(glued)
        legacy.flush()
        self.assertEqual(len(legacy.events), 0)                 # 警报被吞
        self.assertGreaterEqual(legacy.swallowed_alert_frames, 1)

        # 新解码程序：坏帧隔离，警报照常上送
        link = _run("fsm", glued)
        self.assertEqual(len(link.readings), 1)
        self.assertEqual(link.readings[0].remarks, "狂风厚冰红色警报")
        self.assertGreaterEqual(link.stats["bad"], 1)


class Test2ClearancePlatform(unittest.TestCase):
    def setUp(self):
        self.p = ClearancePlatform()
        self.p.add_area("A1", "普里兹湾")
        self.p.add_area("A2", "罗斯海西区")
        self.p.add_voyage("V1", "雪龙-A1航次", "A1", need_seats=2)
        self.p.add_voyage("V2", "雪龙2-A2航次", "A2", need_seats=1)
        self.p.set_escort("A1", "破冰船甲", 3)
        self.p.set_escort("A2", "破冰船乙", 2)
        # 快照 1：平静海况
        self.p.ingest_snapshot(1, [
            ("长城站", 1, 12.0, 1.20),
            ("中山站", 2, 18.0, 2.10),
        ], note="平静")

    def tearDown(self):
        self.p.close()

    def test_rounds_and_weather_flip(self):
        """维度一：风冰骤变，放行即刻从 GO 翻 STAY。"""
        r1 = self.p.evaluate_voyage("V1", 1, snapshot_id=1)
        self.assertEqual(r1["decision"], "GO")
        self.assertIsNotNone(r1["permit_no"])

        # 上游推来快照 2：狂风 + 厚冰超标
        self.p.ingest_snapshot(2, [
            ("长城站", 3, WIND_LIMIT + 0.5, 1.10),
            ("中山站", 4, 10.0, ICE_LIMIT + 0.2),
        ], note="磁暴后骤变")
        r2 = self.p.evaluate_voyage("V1", 2)
        self.assertEqual(self.p.latest_snapshot_id(), 2)
        self.assertEqual(r2["decision"], "STAY")
        self.assertIsNone(r2["permit_no"])
        self.assertIn("气象滞留", r2["reason"])
        # 历史台账保留两轮
        hist = self.p.decision_history("V1")
        self.assertEqual([h["round_no"] for h in hist], [1, 2])

    def test_stale_snapshot_local_closure_and_quota(self):
        """维度二+三：锁定旧版平静快照时，封航令/清零护航仍拦截。"""
        self.p.evaluate_voyage("V1", 1, snapshot_id=1)
        # 即便上游已有恶劣快照 2，本航次仍锁定旧版快照 1
        self.p.ingest_snapshot(2, [("长城站", 9, 30.0, 4.0)])
        self.p.set_escort("A1", "破冰船甲", 3)      # 补足席位，隔离串扰
        r_old = self.p.evaluate_voyage("V1", 2, snapshot_id=1)
        self.assertEqual(r_old["decision"], "GO")  # 旧版平静 -> 本可放行

        # 放行台本地单发封航令
        oid = self.p.issue_closure("A1", "冰架崩解临时封航")
        r_hold = self.p.evaluate_voyage("V1", 3, snapshot_id=1)
        self.assertEqual(r_hold["decision"], "HOLD")
        self.assertIn("封航令", r_hold["reason"])

        # 撤销封航后，把护航额度清零 -> 仍暂缓
        self.p.revoke_closure(oid)
        self.p.set_escort("A1", "破冰船甲", 0)
        r_zero = self.p.evaluate_voyage("V1", 4, snapshot_id=1)
        self.assertEqual(r_zero["decision"], "HOLD")
        self.assertIn("护航席位", r_zero["reason"])

    def test_neighbor_voyage_unaffected(self):
        """维度四：A1 受阻时，邻近畅通且护航充裕的 A2 兄弟船队照常出航。"""
        self.p.issue_closure("A1", "A1 封航")
        hold = self.p.evaluate_voyage("V1", 1, snapshot_id=1)
        go = self.p.evaluate_voyage("V2", 1, snapshot_id=1)
        self.assertEqual(hold["decision"], "HOLD")
        self.assertEqual(go["decision"], "GO")
        # GO 占用一个护航席位，A2 剩余 1
        row = self.p.db.execute(
            "SELECT seats FROM escort_quota WHERE area_code='A2'").fetchone()
        self.assertEqual(row["seats"], 1)

    def test_permit_sealed_and_readonly(self):
        """许可按证号回读，永久封存快照号与缘由，且只读。"""
        r = self.p.evaluate_voyage("V2", 1, snapshot_id=1)
        permit = self.p.read_permit(r["permit_no"])
        self.assertEqual(permit["snapshot_id"], 1)
        self.assertIn("准予起航", permit["reason"])
        with self.assertRaises(sqlite3.IntegrityError):
            self.p.db.execute(
                "UPDATE permits SET reason='x' WHERE permit_no=?",
                (r["permit_no"],))
        with self.assertRaises(sqlite3.IntegrityError):
            self.p.db.execute("DELETE FROM permits WHERE permit_no=?",
                              (r["permit_no"],))
        with self.assertRaises(sqlite3.IntegrityError):
            self.p.db.execute("DELETE FROM clearance_decisions")
        # 回读内容未被篡改
        self.assertEqual(self.p.read_permit(r["permit_no"])["reason"],
                         permit["reason"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
