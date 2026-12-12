"""科考出海放行台：单机 SQLite 关系库。

管辖对象：
- 上游最近合规浮标快照（风、冰读数，按快照号版本化）；
- 各极地海区冰架崩解封航令；
- 破冰船护航席位（按海区计额度）；
- 科考航次及其多轮放行推演；
- 出海许可（证号回读，永久封存所绑快照号与放行缘由，只读触发器保护）。

决策优先级（evaluate_voyage）：
1. 锁定快照里任一浮标风速超标或冰厚超标 -> 气象滞留 STAY；
2. 海区存在生效封航令                         -> 拦截 HOLD（封航）；
3. 护航席位为 0 或不足                        -> 暂缓 HOLD（护航）；
4. 全部满足                                   -> 准予起航 GO，核发许可。
"""

import sqlite3
import time

WIND_LIMIT = 25.0          # m/s，含等于即超标
ICE_LIMIT = 3.0            # m，含等于即超标

_SCHEMA = """
CREATE TABLE IF NOT EXISTS buoy_snapshots(
    snapshot_id INTEGER PRIMARY KEY,
    received_at REAL NOT NULL,
    note TEXT
);
CREATE TABLE IF NOT EXISTS buoy_readings(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    snapshot_id INTEGER NOT NULL REFERENCES buoy_snapshots(snapshot_id),
    station TEXT NOT NULL,
    seq INTEGER NOT NULL,
    wind REAL NOT NULL,
    ice REAL NOT NULL,
    UNIQUE(snapshot_id, station, seq)
);
CREATE TABLE IF NOT EXISTS ice_areas(
    area_code TEXT PRIMARY KEY,
    name TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS closure_orders(
    order_id INTEGER PRIMARY KEY AUTOINCREMENT,
    area_code TEXT NOT NULL REFERENCES ice_areas(area_code),
    reason TEXT NOT NULL,
    issued_at REAL NOT NULL,
    revoked_at REAL
);
CREATE TABLE IF NOT EXISTS escort_quota(
    area_code TEXT PRIMARY KEY REFERENCES ice_areas(area_code),
    icebreaker TEXT NOT NULL,
    seats INTEGER NOT NULL CHECK(seats >= 0)
);
CREATE TABLE IF NOT EXISTS voyages(
    voyage_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    area_code TEXT NOT NULL REFERENCES ice_areas(area_code),
    need_seats INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS clearance_decisions(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    voyage_id TEXT NOT NULL,
    round_no INTEGER NOT NULL,
    snapshot_id INTEGER NOT NULL,
    decision TEXT NOT NULL CHECK(decision IN ('GO','STAY','HOLD')),
    reason TEXT NOT NULL,
    decided_at REAL NOT NULL,
    UNIQUE(voyage_id, round_no)
);
CREATE TABLE IF NOT EXISTS permits(
    permit_no TEXT PRIMARY KEY,
    voyage_id TEXT NOT NULL,
    snapshot_id INTEGER NOT NULL,
    reason TEXT NOT NULL,
    issued_at REAL NOT NULL
);

-- 出海许可永久封存：禁止改、禁止删，只许追加
CREATE TRIGGER IF NOT EXISTS trg_permit_no_update
BEFORE UPDATE ON permits BEGIN
    SELECT RAISE(ABORT, '出海许可已永久封存，禁止修改');
END;
CREATE TRIGGER IF NOT EXISTS trg_permit_no_delete
BEFORE DELETE ON permits BEGIN
    SELECT RAISE(ABORT, '出海许可已永久封存，禁止删除');
END;
-- 决策台账同样只许追加，防止事后篡改推演轮次
CREATE TRIGGER IF NOT EXISTS trg_decision_no_update
BEFORE UPDATE ON clearance_decisions BEGIN
    SELECT RAISE(ABORT, '放行决策台账只读');
END;
CREATE TRIGGER IF NOT EXISTS trg_decision_no_delete
BEFORE DELETE ON clearance_decisions BEGIN
    SELECT RAISE(ABORT, '放行决策台账只读');
END;
"""


class ClearancePlatform:
    def __init__(self, path: str = ":memory:") -> None:
        # check_same_thread=False 不影响单核测试；默认隔离级别走显式事务
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(_SCHEMA)
        self.db.commit()

    def close(self) -> None:
        self.db.close()

    # ---------------- 基础登记 ----------------
    def add_area(self, area_code: str, name: str) -> None:
        self.db.execute(
            "INSERT INTO ice_areas(area_code, name) VALUES(?,?)",
            (area_code, name))
        self.db.commit()

    def add_voyage(self, voyage_id: str, name: str, area_code: str,
                   need_seats: int = 1) -> None:
        self.db.execute(
            "INSERT INTO voyages(voyage_id, name, area_code, need_seats)"
            " VALUES(?,?,?,?)", (voyage_id, name, area_code, need_seats))
        self.db.commit()

    def set_escort(self, area_code: str, icebreaker: str, seats: int) -> None:
        self.db.execute(
            "INSERT INTO escort_quota(area_code, icebreaker, seats)"
            " VALUES(?,?,?) ON CONFLICT(area_code) DO UPDATE SET"
            " icebreaker=excluded.icebreaker, seats=excluded.seats",
            (area_code, icebreaker, seats))
        self.db.commit()

    def issue_closure(self, area_code: str, reason: str) -> int:
        cur = self.db.execute(
            "INSERT INTO closure_orders(area_code, reason, issued_at)"
            " VALUES(?,?,?)", (area_code, reason, time.time()))
        self.db.commit()
        return cur.lastrowid

    def revoke_closure(self, order_id: int) -> None:
        self.db.execute(
            "UPDATE closure_orders SET revoked_at=? WHERE order_id=?",
            (time.time(), order_id))
        self.db.commit()

    # ---------------- 上游快照接入 ----------------
    def ingest_snapshot(self, snapshot_id: int, readings: list,
                        note: str = "") -> None:
        """readings: [(station, seq, wind, ice), ...]，均为合规解码结果。"""
        with self.db:
            self.db.execute(
                "INSERT INTO buoy_snapshots(snapshot_id, received_at, note)"
                " VALUES(?,?,?)", (snapshot_id, time.time(), note))
            self.db.executemany(
                "INSERT INTO buoy_readings(snapshot_id, station, seq,"
                " wind, ice) VALUES(?,?,?,?,?)",
                [(snapshot_id, s, q, w, i) for s, q, w, i in readings])

    def latest_snapshot_id(self) -> int | None:
        row = self.db.execute(
            "SELECT MAX(snapshot_id) AS m FROM buoy_snapshots").fetchone()
        return row["m"]

    # ---------------- 核心推演 ----------------
    def evaluate_voyage(self, voyage_id: str, round_no: int,
                        snapshot_id: int | None = None,
                        consume_seat: bool = True) -> dict:
        """对单个航次执行一轮推演，结果追加进只读台账；GO 时核发许可。"""
        v = self.db.execute(
            "SELECT * FROM voyages WHERE voyage_id=?", (voyage_id,)).fetchone()
        if v is None:
            raise KeyError(voyage_id)
        if snapshot_id is None:
            snapshot_id = self.latest_snapshot_id()
        if snapshot_id is None:
            raise RuntimeError("尚无任何浮标快照")

        # 1) 风冰骤变：以绑定的快照版本为准（旧版平静海况不会自动翻盘）
        bad = self.db.execute(
            "SELECT COUNT(*) AS c FROM buoy_readings"
            " WHERE snapshot_id=? AND (wind > ? OR ice > ?)",
            (snapshot_id, WIND_LIMIT, ICE_LIMIT)).fetchone()["c"]
        if bad:
            worst = self.db.execute(
                "SELECT station, wind, ice FROM buoy_readings"
                " WHERE snapshot_id=? AND (wind > ? OR ice > ?)"
                " ORDER BY wind DESC, ice DESC LIMIT 1",
                (snapshot_id, WIND_LIMIT, ICE_LIMIT)).fetchone()
            decision, reason = "STAY", (
                f"气象滞留：快照#{snapshot_id} 浮标{worst['station']}"
                f" 风速{worst['wind']:.1f}m/s、冰厚{worst['ice']:.2f}m 超标")
        else:
            # 2) 生效封航令
            clo = self.db.execute(
                "SELECT order_id, reason FROM closure_orders"
                " WHERE area_code=? AND revoked_at IS NULL",
                (v["area_code"],)).fetchone()
            if clo is not None:
                decision, reason = "HOLD", (
                    f"拦截：海区{v['area_code']} 封航令#{clo['order_id']}"
                    f"（{clo['reason']}）生效中")
            else:
                # 3) 护航席位
                q = self.db.execute(
                    "SELECT seats, icebreaker FROM escort_quota"
                    " WHERE area_code=?", (v["area_code"],)).fetchone()
                seats = q["seats"] if q else 0
                if seats < v["need_seats"]:
                    decision, reason = "HOLD", (
                        f"暂缓：海区{v['area_code']} 护航席位{seats}"
                        f" 不足本航次需求{v['need_seats']}")
                else:
                    decision = "GO"
                    reason = (
                        f"准予起航：快照#{snapshot_id} 风冰均在阈值内，"
                        f"无生效封航令，护航席位{seats}充裕")

        with self.db:
            self.db.execute(
                "INSERT INTO clearance_decisions(voyage_id, round_no,"
                " snapshot_id, decision, reason, decided_at)"
                " VALUES(?,?,?,?,?,?)",
                (voyage_id, round_no, snapshot_id, decision, reason,
                 time.time()))
            if decision == "GO":
                permit_no = f"POLAR-{snapshot_id}-{voyage_id}-R{round_no:02d}"
                if consume_seat:
                    self.db.execute(
                        "UPDATE escort_quota SET seats = seats - ?"
                        " WHERE area_code=?",
                        (v["need_seats"], v["area_code"]))
                self.db.execute(
                    "INSERT INTO permits(permit_no, voyage_id, snapshot_id,"
                    " reason, issued_at) VALUES(?,?,?,?,?)",
                    (permit_no, voyage_id, snapshot_id, reason, time.time()))
            else:
                permit_no = None
        return {"voyage_id": voyage_id, "round": round_no,
                "snapshot_id": snapshot_id, "decision": decision,
                "reason": reason, "permit_no": permit_no}

    # ---------------- 证号回读（只读视图） ----------------
    def read_permit(self, permit_no: str) -> dict | None:
        row = self.db.execute(
            "SELECT * FROM permits WHERE permit_no=?", (permit_no,)).fetchone()
        return dict(row) if row else None

    def list_permits(self, voyage_id: str | None = None) -> list:
        if voyage_id is None:
            rows = self.db.execute(
                "SELECT * FROM permits ORDER BY issued_at").fetchall()
        else:
            rows = self.db.execute(
                "SELECT * FROM permits WHERE voyage_id=? ORDER BY issued_at",
                (voyage_id,)).fetchall()
        return [dict(r) for r in rows]

    def decision_history(self, voyage_id: str) -> list:
        rows = self.db.execute(
            "SELECT * FROM clearance_decisions WHERE voyage_id=?"
            " ORDER BY round_no", (voyage_id,)).fetchall()
        return [dict(r) for r in rows]
