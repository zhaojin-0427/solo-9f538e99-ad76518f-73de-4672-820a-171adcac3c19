"""SQLite 存储层：许可登记与核准单（含入账时的许可快照）。"""
from __future__ import annotations

import json
import os
import secrets
import threading
from contextlib import contextmanager
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator

from .models import LicenseRecord
from .scheduling import first_missing_date, merge_intervals

DEFAULT_DB_PATH = Path(os.environ.get("APP_DB_PATH", "/data/approvals.db"))


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


class NoScheduleError(Exception):
    """按当前有效许可排不出可用展期。"""


class NotFoundError(Exception):
    """资源不存在。"""


class Repository:
    def __init__(self, db_path: str | Path | None = None) -> None:
        self.db_path = Path(db_path) if db_path else DEFAULT_DB_PATH
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        # SQLite 的 WAL 支持多读单写；再用进程内锁串行化写事务。
        self._write_lock = threading.Lock()
        # 测试钩子：续签增量刷新事务开启后、读取原始明细前回调一次。
        self.on_refresh: Callable[[], None] | None = None
        self._init_schema()

    # ------------------------------------------------------------------
    # 连接与建表
    # ------------------------------------------------------------------
    def _connect(self):
        import sqlite3

        # isolation_level=None 即 autocommit 模式（Python 3.11 起可用；
        # 3.12 的 autocommit= 关键字在 3.11 不存在）：关闭驱动的隐式事务，
        # 事务边界全部由代码显式 BEGIN/COMMIT 控制，避免驱动在 SELECT 后隐式
        # 开启的事务与连接上下文管理器的自动 COMMIT 互相干扰。
        conn = sqlite3.connect(str(self.db_path), timeout=30, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=30000")
        return conn

    @contextmanager
    def _write_tx(self) -> Iterator[Any]:
        """串行化的显式写事务：BEGIN IMMEDIATE 一把拿写锁，异常即回滚。"""
        with self._write_lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                yield conn
                conn.commit()
            except BaseException:
                conn.rollback()
                raise
            finally:
                conn.close()

    @contextmanager
    def _read_conn(self) -> Iterator[Any]:
        """只读连接：autocommit 模式下每条 SELECT 即独立语句，用完即关。"""
        conn = self._connect()
        try:
            yield conn
        finally:
            conn.close()

    def _init_schema(self) -> None:
        conn = self._connect()
        try:
            # executescript 自带 COMMIT；建表语句幂等，单独执行即可。
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS licenses (
                    id          INTEGER PRIMARY KEY AUTOINCREMENT,
                    gallery_id  TEXT NOT NULL,
                    image_id    TEXT NOT NULL,
                    start_date  TEXT NOT NULL,
                    end_date    TEXT NOT NULL,
                    voided      INTEGER NOT NULL DEFAULT 0,
                    created_at  TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_licenses_lookup
                    ON licenses (gallery_id, image_id, voided);

                CREATE TABLE IF NOT EXISTS approvals (
                    order_id        TEXT PRIMARY KEY,
                    status          TEXT NOT NULL,
                    request_json    TEXT NOT NULL,
                    plan_json       TEXT NOT NULL,
                    license_snapshot TEXT NOT NULL,
                    swap_count      INTEGER NOT NULL,
                    scheduled_at    TEXT NOT NULL,
                    last_checked_at TEXT NOT NULL
                );

                -- 续签催办清单的物化结果：每个馆 / 图合并后的连续许可区间。
                -- 仅在该馆 / 图“尚未整理或许可有变”时重读原始明细重建。
                -- 许可全部作废的组合区间为空，但仍在 renewal_pairs 中留痕，
                -- 避免每轮查询都被当作“未整理”重复扫描。
                CREATE TABLE IF NOT EXISTS renewal_coverage (
                    gallery_id   TEXT NOT NULL,
                    image_id     TEXT NOT NULL,
                    seg_index    INTEGER NOT NULL,
                    start_date   TEXT NOT NULL,
                    end_date     TEXT NOT NULL,
                    updated_at   TEXT NOT NULL,
                    PRIMARY KEY (gallery_id, image_id, seg_index)
                );

                -- 已整理过的馆 / 图组合（即使当前没有任何有效区间也算已整理）。
                CREATE TABLE IF NOT EXISTS renewal_pairs (
                    gallery_id TEXT NOT NULL,
                    image_id   TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (gallery_id, image_id)
                );

                -- 脏标记：许可补录 / 作废的同一写事务内登记，供增量刷新消费。
                CREATE TABLE IF NOT EXISTS renewal_dirty (
                    gallery_id TEXT NOT NULL,
                    image_id   TEXT NOT NULL,
                    PRIMARY KEY (gallery_id, image_id)
                );
                """
            )
        finally:
            conn.close()

    # ------------------------------------------------------------------
    # 许可
    # ------------------------------------------------------------------
    def create_license(
        self, gallery_id: str, image_id: str, start: date, end: date
    ) -> LicenseRecord:
        created_at = _utc_now_iso()
        with self._write_tx() as conn:
            cur = conn.execute(
                """
                INSERT INTO licenses (gallery_id, image_id, start_date, end_date,
                                      voided, created_at)
                VALUES (?, ?, ?, ?, 0, ?)
                """,
                (gallery_id, image_id, start.isoformat(), end.isoformat(), created_at),
            )
            self._mark_dirty(conn, gallery_id, image_id)
            row = conn.execute(
                "SELECT * FROM licenses WHERE id = ?", (cur.lastrowid,)
            ).fetchone()
        return self._row_to_license(row)

    def void_license(self, license_id: int) -> dict[str, Any]:
        """作废误录许可，并返回因此变为缺许可的核准单号列表。"""
        with self._write_tx() as conn:
            row = conn.execute(
                "SELECT * FROM licenses WHERE id = ?", (license_id,)
            ).fetchone()
            if row is None:
                raise NotFoundError(f"许可 {license_id} 不存在")
            if row["voided"]:
                return {"id": license_id, "voided": True, "affected_order_ids": []}
            conn.execute(
                "UPDATE licenses SET voided = 1 WHERE id = ?", (license_id,)
            )
            # 作废即“许可有变”，与作废同一事务登记脏标记，保证后续刷新可见。
            self._mark_dirty(conn, row["gallery_id"], row["image_id"])
            affected = [
                r["order_id"]
                for r in conn.execute(
                    "SELECT order_id FROM approvals ORDER BY scheduled_at"
                ).fetchall()
            ]
        return {"id": license_id, "voided": True, "affected_order_ids": affected}

    def list_licenses(self, *, include_voided: bool = True) -> list[LicenseRecord]:
        sql = "SELECT * FROM licenses"
        if not include_voided:
            sql += " WHERE voided = 0"
        sql += " ORDER BY id"
        with self._read_conn() as conn:
            rows = conn.execute(sql).fetchall()
        return [self._row_to_license(row) for row in rows]

    def active_licenses(self) -> list[LicenseRecord]:
        return self.list_licenses(include_voided=False)

    @staticmethod
    def _row_to_license(row) -> LicenseRecord:
        return LicenseRecord(
            id=row["id"],
            gallery_id=row["gallery_id"],
            image_id=row["image_id"],
            start_date=date.fromisoformat(row["start_date"]),
            end_date=date.fromisoformat(row["end_date"]),
            voided=bool(row["voided"]),
            created_at=row["created_at"],
        )

    # ------------------------------------------------------------------
    # 续签催办清单（物化的合并许可区间 + 增量刷新）
    # ------------------------------------------------------------------
    @staticmethod
    def _mark_dirty(conn, gallery_id: str, image_id: str) -> None:
        """在当前写事务内登记一个“许可有变”的馆 / 图组合。"""
        conn.execute(
            """
            INSERT INTO renewal_dirty (gallery_id, image_id) VALUES (?, ?)
            ON CONFLICT(gallery_id, image_id) DO NOTHING
            """,
            (gallery_id, image_id),
        )

    def _refresh_renewals_locked(
        self, conn, *, gallery_id: str | None = None
    ) -> tuple[list[dict[str, Any]], str]:
        """增量刷新物化区间。调用方必须已持有 ``_write_lock`` 与一个开启的事务。

        只为两类馆 / 图重读原始许可明细：
        1. ``renewal_dirty`` 中登记的“许可有变”组合；
        2. 已存在许可但还没在 ``renewal_pairs`` 登记过的未整理组合。
        其余组合直接沿用上次合并结果，不读原始明细。
        """
        if self.on_refresh is not None:
            self.on_refresh()

        if gallery_id is not None:
            dirty_rows = conn.execute(
                "SELECT gallery_id, image_id FROM renewal_dirty WHERE gallery_id = ?",
                (gallery_id,),
            ).fetchall()
        else:
            dirty_rows = conn.execute(
                "SELECT gallery_id, image_id FROM renewal_dirty"
            ).fetchall()
        pairs: set[tuple[str, str]] = {(r["gallery_id"], r["image_id"]) for r in dirty_rows}

        # 已入账许可却从未整理的组合（首次查询 / 历史库升级）也要补建。
        missing_sql = (
            """
            SELECT DISTINCT l.gallery_id, l.image_id
            FROM licenses l
            WHERE NOT EXISTS (
                SELECT 1 FROM renewal_pairs p
                WHERE p.gallery_id = l.gallery_id AND p.image_id = l.image_id
            )
            """
        )
        params: tuple[str, ...] = ()
        if gallery_id is not None:
            missing_sql += " AND l.gallery_id = ?"
            params = (gallery_id,)
        for row in conn.execute(missing_sql, params).fetchall():
            pairs.add((row["gallery_id"], row["image_id"]))

        refreshed: list[dict[str, Any]] = []
        now = _utc_now_iso()
        for pair_gallery, pair_image in sorted(pairs):
            license_rows = conn.execute(
                """
                SELECT start_date, end_date FROM licenses
                WHERE gallery_id = ? AND image_id = ? AND voided = 0
                """,
                (pair_gallery, pair_image),
            ).fetchall()
            intervals = merge_intervals(
                [
                    (
                        date.fromisoformat(row["start_date"]),
                        date.fromisoformat(row["end_date"]),
                    )
                    for row in license_rows
                ]
            )
            # 重建该组合的物化区间（许可全部作废时区间清空，组合保留为空结果）。
            conn.execute(
                "DELETE FROM renewal_coverage WHERE gallery_id = ? AND image_id = ?",
                (pair_gallery, pair_image),
            )
            for seg_index, (seg_start, seg_end) in enumerate(intervals):
                conn.execute(
                    """
                    INSERT INTO renewal_coverage
                        (gallery_id, image_id, seg_index, start_date, end_date, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        pair_gallery,
                        pair_image,
                        seg_index,
                        seg_start.isoformat(),
                        seg_end.isoformat(),
                        now,
                    ),
                )
            # 无论区间是否为空都登记为“已整理”，空结果组合不再被重复扫描。
            conn.execute(
                """
                INSERT INTO renewal_pairs (gallery_id, image_id, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(gallery_id, image_id)
                DO UPDATE SET updated_at = excluded.updated_at
                """,
                (pair_gallery, pair_image, now),
            )
            conn.execute(
                "DELETE FROM renewal_dirty WHERE gallery_id = ? AND image_id = ?",
                (pair_gallery, pair_image),
            )
            refreshed.append(
                {
                    "gallery_id": pair_gallery,
                    "image_id": pair_image,
                    "segment_count": len(intervals),
                }
            )
        return refreshed, now

    def refresh_renewals(
        self, *, gallery_id: str | None = None
    ) -> dict[str, Any]:
        """显式触发一次增量刷新（维护接口；GET 查询内部也会自动刷新）。"""
        with self._write_tx() as conn:
            refreshed, computed_at = self._refresh_renewals_locked(
                conn, gallery_id=gallery_id
            )
        return {"refreshed_pairs": refreshed, "computed_at": computed_at}

    def renewal_list(
        self, *, gallery_id: str, check_date: date, deadline: date
    ) -> dict[str, Any]:
        """生成续签催办清单。

        刷新与读取在同一个 ``BEGIN IMMEDIATE`` 事务内完成，整份清单按同一时点
        已入账的许可计算：事务期间外部的补录 / 作废会被 SQLite 写锁阻塞，
        待本次清单提交后才入账，并由之后发起的新查询看到。
        """
        with self._write_tx() as conn:
            refreshed, computed_at = self._refresh_renewals_locked(
                conn, gallery_id=gallery_id
            )

            coverage_rows = conn.execute(
                """
                SELECT image_id, start_date, end_date
                FROM renewal_coverage
                WHERE gallery_id = ?
                ORDER BY image_id, seg_index
                """,
                (gallery_id,),
            ).fetchall()

        intervals_by_image: dict[str, list[tuple[date, date]]] = {}
        for row in coverage_rows:
            intervals_by_image.setdefault(row["image_id"], []).append(
                (
                    date.fromisoformat(row["start_date"]),
                    date.fromisoformat(row["end_date"]),
                )
            )

        items: list[dict[str, Any]] = []
        for image_id, intervals in sorted(intervals_by_image.items()):
            missing = first_missing_date(intervals, check_date, deadline)
            if missing is not None:
                items.append(
                    {
                        "gallery_id": gallery_id,
                        "image_id": image_id,
                        "first_missing_date": missing,
                    }
                )
        return {
            "gallery_id": gallery_id,
            "check_date": check_date,
            "deadline": deadline,
            "computed_at": computed_at,
            "items": items,
            "refreshed_pairs": refreshed,
        }

    # ------------------------------------------------------------------
    # 核准单
    # ------------------------------------------------------------------
    def create_approval(
        self,
        *,
        request_payload: dict[str, Any],
        plan: dict[str, Any],
        license_snapshot: list[dict[str, Any]],
        swap_count: int,
    ) -> dict[str, Any]:
        now = _utc_now_iso()
        with self._write_tx() as conn:
            order_id = self._generate_order_id(conn)
            conn.execute(
                """
                INSERT INTO approvals (order_id, status, request_json, plan_json,
                                       license_snapshot, swap_count,
                                       scheduled_at, last_checked_at)
                VALUES (?, 'valid', ?, ?, ?, ?, ?, ?)
                """,
                (
                    order_id,
                    json.dumps(request_payload, ensure_ascii=False),
                    json.dumps(plan, ensure_ascii=False),
                    json.dumps(license_snapshot, ensure_ascii=False),
                    swap_count,
                    now,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM approvals WHERE order_id = ?", (order_id,)
            ).fetchone()
        return self._row_to_approval(row)

    def get_approval(self, order_id: str) -> dict[str, Any] | None:
        with self._read_conn() as conn:
            row = conn.execute(
                "SELECT * FROM approvals WHERE order_id = ?", (order_id,)
            ).fetchone()
        return self._row_to_approval(row) if row else None

    def list_approvals(self) -> list[dict[str, Any]]:
        with self._read_conn() as conn:
            rows = conn.execute(
                "SELECT * FROM approvals ORDER BY scheduled_at"
            ).fetchall()
        return [self._row_to_approval(row) for row in rows]

    def update_approval_status(
        self, order_id: str, status: str, checked_at: str | None = None
    ) -> str:
        checked_at = checked_at or _utc_now_iso()
        with self._write_tx() as conn:
            conn.execute(
                "UPDATE approvals SET status = ?, last_checked_at = ? WHERE order_id = ?",
                (status, checked_at, order_id),
            )
        return checked_at

    @staticmethod
    def _row_to_approval(row) -> dict[str, Any]:
        return {
            "order_id": row["order_id"],
            "status": row["status"],
            "request": json.loads(row["request_json"]),
            "plan": json.loads(row["plan_json"]),
            "license_snapshot": json.loads(row["license_snapshot"]),
            "swap_count": row["swap_count"],
            "scheduled_at": row["scheduled_at"],
            "last_checked_at": row["last_checked_at"],
        }

    @staticmethod
    def _generate_order_id(conn) -> str:
        stamp = date.today().strftime("%Y%m%d")
        for _ in range(5):
            candidate = f"ORD-{stamp}-{secrets.token_hex(3).upper()}"
            exists = conn.execute(
                "SELECT 1 FROM approvals WHERE order_id = ?", (candidate,)
            ).fetchone()
            if not exists:
                return candidate
        raise RuntimeError("订单号生成冲突，请重试")
