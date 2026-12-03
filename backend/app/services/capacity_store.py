"""班次载量台账的持久层。

载量按「承运企业 + 发车时段（班次）+ 车辆」登记实际车载吨数，报价确认时以申报吨数
占用同一班次余量。所有读写都在 SQLite ``BEGIN IMMEDIATE`` 事务内完成，避免并发报价
读到过期余量而超卖。
"""
from __future__ import annotations

from contextlib import contextmanager
import os
from pathlib import Path
import sqlite3
import time

# 示例台账：甲企业早班 18 吨，其中 10 吨已被另一票暂占（LEG-10）；
# 乙企业早班 12 吨只属于乙，任何甲的报价都不得借用。
SEED_SLOTS = [
    # (slot_code, carrier, shift, vehicle, capacity, departure)
    ("SLOT-JIA-AM-01", "甲企业", "早班", "甲车", 18.0, "2026-12-03 08:00"),
    ("SLOT-YI-AM-01", "乙企业", "早班", "乙车", 12.0, "2026-12-03 08:00"),
    ("SLOT-JIA-NOON-01", "甲企业", "午班", "甲车二队", 16.0, "2026-12-03 13:00"),
]
SEED_QUOTATIONS = [
    # (quote_ref, slot_code, tons, owner, shipment, status)
    ("LEG-10", "SLOT-JIA-AM-01", 10.0, "王五", "另一票", "占用"),
]


def database_path() -> Path:
    """与工作台共用数据库，便于测试通过 WORKBENCH_DB 隔离。"""
    configured = os.environ.get("CAPACITY_DB") or os.environ.get("WORKBENCH_DB")
    return Path(configured or "runtime/workbench.sqlite3")


class CapacityStore:
    def __init__(self) -> None:
        # 路径在每次连接时重新解析，避免导入时固定路径，测试可切换 WORKBENCH_DB。
        pass

    def _resolve_path(self) -> Path:
        return database_path()

    def connect(self) -> sqlite3.Connection:
        path = self._resolve_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(path, timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=10000")
        return conn

    def _ensure_schema(self, conn: sqlite3.Connection) -> None:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS capacity_slots ("
            "id INTEGER PRIMARY KEY, "
            "slot_code TEXT UNIQUE NOT NULL, "
            "carrier TEXT NOT NULL, "
            "shift TEXT NOT NULL, "
            "vehicle TEXT NOT NULL, "
            "capacity REAL NOT NULL, "
            "departure TEXT, "
            "status TEXT NOT NULL DEFAULT '可报价', "
            "created REAL NOT NULL DEFAULT 0)"
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS capacity_quotations ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "quote_ref TEXT UNIQUE NOT NULL, "
            "slot_id INTEGER NOT NULL, "
            "tons REAL NOT NULL, "
            "owner TEXT, "
            "shipment TEXT, "
            "vehicle TEXT, "
            "status TEXT NOT NULL, "
            "result_ref TEXT, "
            "created REAL NOT NULL, "
            "updated REAL NOT NULL)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_capacity_quotes_slot "
            "ON capacity_quotations(slot_id, status)"
        )

    def seed(self, conn: sqlite3.Connection) -> None:
        now = time.time()
        for code, carrier, shift, vehicle, capacity, departure in SEED_SLOTS:
            exists = conn.execute(
                "SELECT id FROM capacity_slots WHERE slot_code=?", (code,)
            ).fetchone()
            if exists is None:
                conn.execute(
                    "INSERT INTO capacity_slots(slot_code,carrier,shift,vehicle,capacity,departure,status,created) "
                    "VALUES (?,?,?,?,?,?,?,?)",
                    (code, carrier, shift, vehicle, capacity, departure, "可报价", now),
                )
        for quote_ref, slot_code, tons, owner, shipment, status in SEED_QUOTATIONS:
            exists = conn.execute(
                "SELECT id FROM capacity_quotations WHERE quote_ref=?", (quote_ref,)
            ).fetchone()
            if exists is None:
                slot = conn.execute(
                    "SELECT id FROM capacity_slots WHERE slot_code=?", (slot_code,)
                ).fetchone()
                if slot is not None:
                    conn.execute(
                        "INSERT INTO capacity_quotations"
                        "(quote_ref,slot_id,tons,owner,shipment,vehicle,status,result_ref,created,updated) "
                        "VALUES (?,?,?,?,?,?,?,?,?,?)",
                        (
                            quote_ref,
                            slot["id"],
                            tons,
                            owner,
                            shipment,
                            None,
                            status,
                            f"ALLOC-{quote_ref}",
                            now,
                            now,
                        ),
                    )

    @contextmanager
    def transaction(self):
        conn = self.connect()
        try:
            with conn:
                # 建表和示例数据都属于写入，统一用 IMMEDIATE 串行化，读请求也不会
                # 与首次初始化或其他报价占用交错。
                conn.execute("BEGIN IMMEDIATE")
                self._ensure_schema(conn)
                self.seed(conn)
                yield conn
        finally:
            conn.close()

    @contextmanager
    def reader(self):
        with self.transaction() as conn:
            yield conn


capacity_store = CapacityStore()
