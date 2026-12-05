"""迁移核验子系统的持久化层。

复用主仓库 ``app.store`` 的同一个 SQLite 库文件（由 ``WORKBENCH_DB`` 决定），
但使用独立的 ``mv_*`` 表，避免污染 18 个业务模块的 ``modules`` 快照。

设计要点：

- 清单原文快照（``content_snapshot``）与每行原始列（``raw_row``）永久保留，
  已送达货物的原清单内容和签领时间不因格式转换或撤回转换而改变；
- 签领台账对同一签领事件做唯一去重（``dedup_key`` 唯一），旧新两种文件
  重提只在发运端认一次；
- 转换/撤回只改转换单状态，不删除清单、行和签领记录。
"""
from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import closing
from pathlib import Path
from typing import Any

from app.store import store


SCHEMA = """
CREATE TABLE IF NOT EXISTS mv_manifests (
    manifest_id TEXT PRIMARY KEY,
    shipment_id TEXT NOT NULL DEFAULT '',
    source_format TEXT NOT NULL,
    edition TEXT NOT NULL,
    edition_raw TEXT NOT NULL DEFAULT '',
    version_field TEXT NOT NULL DEFAULT '',
    filename TEXT NOT NULL DEFAULT '',
    submitted_by TEXT NOT NULL DEFAULT '',
    submitted_at TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT '已接收',
    content_snapshot TEXT NOT NULL DEFAULT '{}',
    note TEXT NOT NULL DEFAULT '',
    receipt_no TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS mv_lines (
    line_id INTEGER PRIMARY KEY AUTOINCREMENT,
    manifest_id TEXT NOT NULL,
    shipment_id TEXT NOT NULL DEFAULT '',
    line_no INTEGER NOT NULL DEFAULT 0,
    box_no TEXT NOT NULL DEFAULT '',
    code_text TEXT NOT NULL DEFAULT '',
    code_key TEXT NOT NULL DEFAULT '',
    goods_name TEXT NOT NULL DEFAULT '',
    batch_raw TEXT NOT NULL DEFAULT '',
    source_batch TEXT NOT NULL DEFAULT '',
    resolved_batch TEXT NOT NULL DEFAULT '',
    report_ref TEXT NOT NULL DEFAULT '',
    signer TEXT NOT NULL DEFAULT '',
    sign_time TEXT NOT NULL DEFAULT '',
    qty TEXT NOT NULL DEFAULT '',
    vehicle TEXT NOT NULL DEFAULT '',
    sign_key TEXT NOT NULL DEFAULT '',
    signed INTEGER NOT NULL DEFAULT 0,
    state TEXT NOT NULL DEFAULT 'pending',
    state_label TEXT NOT NULL DEFAULT '待核',
    box_held INTEGER NOT NULL DEFAULT 0,
    reasons_json TEXT NOT NULL DEFAULT '[]',
    checks_json TEXT NOT NULL DEFAULT '{}',
    resolution TEXT NOT NULL DEFAULT 'none',
    signoff_id INTEGER,
    raw_row_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_mv_lines_manifest ON mv_lines(manifest_id);
CREATE INDEX IF NOT EXISTS idx_mv_lines_shipment ON mv_lines(shipment_id);
CREATE INDEX IF NOT EXISTS idx_mv_lines_codekey ON mv_lines(code_key);

CREATE TABLE IF NOT EXISTS mv_signoffs (
    signoff_id INTEGER PRIMARY KEY AUTOINCREMENT,
    dedup_key TEXT NOT NULL UNIQUE,
    event_key TEXT NOT NULL DEFAULT '',
    shipment_id TEXT NOT NULL DEFAULT '',
    manifest_id TEXT NOT NULL DEFAULT '',
    line_id INTEGER,
    box_no TEXT NOT NULL DEFAULT '',
    code_text TEXT NOT NULL DEFAULT '',
    code_key TEXT NOT NULL DEFAULT '',
    goods_name TEXT NOT NULL DEFAULT '',
    signer TEXT NOT NULL DEFAULT '',
    sign_time TEXT NOT NULL DEFAULT '',
    received_at TEXT NOT NULL,
    source_format TEXT NOT NULL DEFAULT '',
    edition TEXT NOT NULL DEFAULT '',
    origin_manifest_id TEXT NOT NULL DEFAULT '',
    origin_line_id INTEGER,
    resubmit_count INTEGER NOT NULL DEFAULT 0,
    resubmissions_json TEXT NOT NULL DEFAULT '[]',
    status TEXT NOT NULL DEFAULT '已认领',
    raw_row_json TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_mv_signoffs_shipment ON mv_signoffs(shipment_id);
CREATE INDEX IF NOT EXISTS idx_mv_signoffs_event ON mv_signoffs(event_key);

CREATE TABLE IF NOT EXISTS mv_code_confirmations (
    code_key TEXT PRIMARY KEY,
    code_text TEXT NOT NULL,
    goods_name TEXT NOT NULL DEFAULT '',
    batch_ref TEXT NOT NULL DEFAULT '',
    trace_code TEXT NOT NULL DEFAULT '',
    report_ref TEXT NOT NULL DEFAULT '',
    confirmed_by TEXT NOT NULL DEFAULT '',
    confirmed_at TEXT NOT NULL DEFAULT '',
    note TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS mv_shipment_boxes (
    shipment_id TEXT NOT NULL,
    box_key TEXT NOT NULL,
    box_no TEXT NOT NULL,
    code_text TEXT NOT NULL DEFAULT '',
    code_key TEXT NOT NULL DEFAULT '',
    report_ref TEXT NOT NULL DEFAULT '',
    batch_ref TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL DEFAULT '实际发运箱单',
    updated_at TEXT NOT NULL,
    PRIMARY KEY (shipment_id, box_key)
);

CREATE TABLE IF NOT EXISTS mv_conversions (
    conversion_id TEXT PRIMARY KEY,
    shipment_id TEXT NOT NULL DEFAULT '',
    from_edition TEXT NOT NULL DEFAULT 'OLD-V1',
    to_edition TEXT NOT NULL DEFAULT 'NEW-V2',
    switched_by TEXT NOT NULL DEFAULT '',
    switched_at TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT '已启用',
    rollback_at TEXT NOT NULL DEFAULT '',
    rollback_by TEXT NOT NULL DEFAULT '',
    rollback_reason TEXT NOT NULL DEFAULT '',
    receipt_no TEXT NOT NULL DEFAULT '',
    note TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_mv_conversions_shipment ON mv_conversions(shipment_id);

CREATE TABLE IF NOT EXISTS mv_receipts (
    receipt_no TEXT PRIMARY KEY,
    kind TEXT NOT NULL DEFAULT 'manifest_ingest',
    manifest_id TEXT NOT NULL DEFAULT '',
    conversion_id TEXT NOT NULL DEFAULT '',
    shipment_id TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    payload_json TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_mv_receipts_manifest ON mv_receipts(manifest_id);
CREATE INDEX IF NOT EXISTS idx_mv_receipts_shipment ON mv_receipts(shipment_id);

CREATE TABLE IF NOT EXISTS mv_sheets (
    sheet_no TEXT PRIMARY KEY,
    shipment_id TEXT NOT NULL DEFAULT '',
    generated_at TEXT NOT NULL,
    payload_json TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_mv_sheets_shipment ON mv_sheets(shipment_id);
"""


def _dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)


def _loads(value: str, default: Any) -> Any:
    try:
        return json.loads(value)
    except (TypeError, json.JSONDecodeError):
        return default


class MigrationStore:
    """mv_* 表的薄仓储：每个方法一个短连接，写操作加进程内锁。"""

    def __init__(self, db_path: Path | str | None = None):
        self.path = Path(db_path) if db_path else Path(store.path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        with closing(self.connect()) as db:
            db.executescript(SCHEMA)
            db.commit()

    def connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(str(self.path), timeout=15)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        return db

    # ------------------------------------------------------------------
    # 通用
    # ------------------------------------------------------------------
    def reset(self) -> None:
        """清空全部迁移核验数据（测试隔离用）；表结构保留。"""
        with self._lock, closing(self.connect()) as db:
            for table in (
                "mv_sheets", "mv_receipts", "mv_conversions", "mv_shipment_boxes",
                "mv_code_confirmations", "mv_signoffs", "mv_lines", "mv_manifests",
            ):
                db.execute(f"DELETE FROM {table}")
            db.commit()

    def count(self, table: str) -> int:
        with closing(self.connect()) as db:
            return int(db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])

    # ------------------------------------------------------------------
    # 清单
    # ------------------------------------------------------------------
    def insert_manifest(self, rec: dict[str, Any]) -> None:
        with self._lock, closing(self.connect()) as db:
            db.execute(
                """INSERT OR REPLACE INTO mv_manifests
                   (manifest_id, shipment_id, source_format, edition, edition_raw,
                    version_field, filename, submitted_by, submitted_at, status,
                    content_snapshot, note, receipt_no)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    rec["manifest_id"], rec.get("shipment_id", ""), rec["source_format"],
                    rec["edition"], rec.get("edition_raw", ""), rec.get("version_field", ""),
                    rec.get("filename", ""), rec.get("submitted_by", ""), rec["submitted_at"],
                    rec.get("status", "已接收"), _dumps(rec.get("content_snapshot", {})),
                    rec.get("note", ""), rec.get("receipt_no", ""),
                ),
            )
            db.commit()

    def update_manifest_receipt(self, manifest_id: str, receipt_no: str, status: str) -> None:
        with self._lock, closing(self.connect()) as db:
            db.execute(
                "UPDATE mv_manifests SET receipt_no=?, status=? WHERE manifest_id=?",
                (receipt_no, status, manifest_id),
            )
            db.commit()

    def get_manifest(self, manifest_id: str) -> dict[str, Any] | None:
        with closing(self.connect()) as db:
            row = db.execute(
                "SELECT * FROM mv_manifests WHERE manifest_id=?", (manifest_id,)
            ).fetchone()
        return self._manifest_row(row) if row else None

    def list_manifests(self, shipment_id: str | None = None) -> list[dict[str, Any]]:
        sql = "SELECT * FROM mv_manifests"
        params: list[Any] = []
        if shipment_id is not None:
            sql += " WHERE shipment_id=?"
            params.append(shipment_id)
        sql += " ORDER BY submitted_at ASC, manifest_id ASC"
        with closing(self.connect()) as db:
            rows = db.execute(sql, params).fetchall()
        return [self._manifest_row(r) for r in rows]

    @staticmethod
    def _manifest_row(row: sqlite3.Row) -> dict[str, Any]:
        data = dict(row)
        data["content_snapshot"] = _loads(data.get("content_snapshot", "{}"), {})
        return data

    # ------------------------------------------------------------------
    # 清单行
    # ------------------------------------------------------------------
    def insert_line(self, rec: dict[str, Any]) -> int:
        with self._lock, closing(self.connect()) as db:
            cur = db.execute(
                """INSERT INTO mv_lines
                   (manifest_id, shipment_id, line_no, box_no, code_text, code_key,
                    goods_name, batch_raw, source_batch, resolved_batch, report_ref,
                    signer, sign_time, qty, vehicle, sign_key, signed, state,
                    state_label, box_held, reasons_json, checks_json, resolution,
                    signoff_id, raw_row_json, created_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    rec["manifest_id"], rec.get("shipment_id", ""), rec.get("line_no", 0),
                    rec.get("box_no", ""), rec.get("code_text", ""), rec.get("code_key", ""),
                    rec.get("goods_name", ""), rec.get("batch_raw", ""),
                    rec.get("source_batch", ""), rec.get("resolved_batch", ""),
                    rec.get("report_ref", ""), rec.get("signer", ""), rec.get("sign_time", ""),
                    rec.get("qty", ""), rec.get("vehicle", ""), rec.get("sign_key", ""),
                    1 if rec.get("signed") else 0, rec.get("state", "pending"),
                    rec.get("state_label", "待核"), 1 if rec.get("box_held") else 0,
                    _dumps(rec.get("reasons", [])), _dumps(rec.get("checks", {})),
                    rec.get("resolution", "none"), rec.get("signoff_id"),
                    _dumps(rec.get("raw_row", {})), rec["created_at"],
                ),
            )
            db.commit()
            return int(cur.lastrowid)

    def update_line_evaluation(self, line_id: int, evaluation: dict[str, Any]) -> None:
        with self._lock, closing(self.connect()) as db:
            db.execute(
                """UPDATE mv_lines SET
                     box_no=?, code_text=?, code_key=?, goods_name=?, batch_raw=?,
                     source_batch=?, resolved_batch=?, report_ref=?, signer=?,
                     sign_time=?, signed=?, state=?, state_label=?, box_held=?,
                     reasons_json=?, checks_json=?, resolution=?, signoff_id=?
                   WHERE line_id=?""",
                (
                    evaluation.get("box_no", ""), evaluation.get("code_text", ""),
                    evaluation.get("code_key", ""), evaluation.get("goods_name", ""),
                    evaluation.get("batch_raw", ""), evaluation.get("source_batch", ""),
                    evaluation.get("resolved_batch", ""), evaluation.get("report_ref", ""),
                    evaluation.get("signer", ""), evaluation.get("sign_time", ""),
                    1 if evaluation.get("signed") else 0,
                    evaluation.get("state", "pending"), evaluation.get("state_label", "待核"),
                    1 if evaluation.get("box_held") else 0,
                    _dumps(evaluation.get("reasons", [])),
                    _dumps(evaluation.get("checks", {})),
                    evaluation.get("resolution", "none"), evaluation.get("signoff_id"),
                    line_id,
                ),
            )
            db.commit()

    def get_line(self, line_id: int) -> dict[str, Any] | None:
        with closing(self.connect()) as db:
            row = db.execute("SELECT * FROM mv_lines WHERE line_id=?", (line_id,)).fetchone()
        return self._line_row(row) if row else None

    def list_lines(self, *, manifest_id: str | None = None,
                   shipment_id: str | None = None) -> list[dict[str, Any]]:
        sql = "SELECT * FROM mv_lines WHERE 1=1"
        params: list[Any] = []
        if manifest_id is not None:
            sql += " AND manifest_id=?"
            params.append(manifest_id)
        if shipment_id is not None:
            sql += " AND shipment_id=?"
            params.append(shipment_id)
        sql += " ORDER BY manifest_id ASC, line_no ASC, line_id ASC"
        with closing(self.connect()) as db:
            rows = db.execute(sql, params).fetchall()
        return [self._line_row(r) for r in rows]

    @staticmethod
    def _line_row(row: sqlite3.Row) -> dict[str, Any]:
        data = dict(row)
        data["reasons"] = _loads(data.pop("reasons_json", "[]"), [])
        data["checks"] = _loads(data.pop("checks_json", "{}"), {})
        data["raw_row"] = _loads(data.pop("raw_row_json", "{}"), {})
        data["signed"] = bool(data.get("signed"))
        data["box_held"] = bool(data.get("box_held"))
        return data

    # ------------------------------------------------------------------
    # 签领台账（发运端唯一认录）
    # ------------------------------------------------------------------
    def get_signoff_by_key(self, dedup_key: str) -> dict[str, Any] | None:
        with closing(self.connect()) as db:
            row = db.execute(
                "SELECT * FROM mv_signoffs WHERE dedup_key=?", (dedup_key,)
            ).fetchone()
        return self._signoff_row(row) if row else None

    def find_signoff_event(self, shipment_id: str, box_no: str, code_key: str) -> dict[str, Any] | None:
        """同一发运范围 + 同一箱 + 同一码视为同一次签领的兜底匹配。"""
        with closing(self.connect()) as db:
            row = db.execute(
                """SELECT * FROM mv_signoffs
                   WHERE shipment_id=? AND box_no=? AND code_key=?
                   ORDER BY signoff_id ASC LIMIT 1""",
                (shipment_id or "", str(box_no or "").strip(), code_key),
            ).fetchone()
        return self._signoff_row(row) if row else None

    def insert_signoff(self, rec: dict[str, Any]) -> int:
        with self._lock, closing(self.connect()) as db:
            cur = db.execute(
                """INSERT INTO mv_signoffs
                   (dedup_key, event_key, shipment_id, manifest_id, line_id, box_no,
                    code_text, code_key, goods_name, signer, sign_time, received_at,
                    source_format, edition, origin_manifest_id, origin_line_id,
                    resubmit_count, resubmissions_json, status, raw_row_json)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    rec["dedup_key"], rec.get("event_key", ""), rec.get("shipment_id", ""),
                    rec.get("manifest_id", ""), rec.get("line_id"), rec.get("box_no", ""),
                    rec.get("code_text", ""), rec.get("code_key", ""),
                    rec.get("goods_name", ""), rec.get("signer", ""), rec.get("sign_time", ""),
                    rec["received_at"], rec.get("source_format", ""), rec.get("edition", ""),
                    rec.get("origin_manifest_id", rec.get("manifest_id", "")),
                    rec.get("origin_line_id", rec.get("line_id")),
                    rec.get("resubmit_count", 0), _dumps(rec.get("resubmissions", [])),
                    rec.get("status", "已认领"), _dumps(rec.get("raw_row", {})),
                ),
            )
            db.commit()
            return int(cur.lastrowid)

    def add_resubmission(self, signoff_id: int, submission: dict[str, Any]) -> dict[str, Any]:
        with self._lock, closing(self.connect()) as db:
            row = db.execute("SELECT * FROM mv_signoffs WHERE signoff_id=?", (signoff_id,)).fetchone()
            data = dict(row)
            subs = _loads(data.get("resubmissions_json", "[]"), [])
            subs.append(submission)
            db.execute(
                "UPDATE mv_signoffs SET resubmit_count=?, resubmissions_json=? WHERE signoff_id=?",
                (len(subs), _dumps(subs), signoff_id),
            )
            db.commit()
        updated = self.get_signoff(signoff_id)
        return updated or {}

    def get_signoff(self, signoff_id: int) -> dict[str, Any] | None:
        with closing(self.connect()) as db:
            row = db.execute("SELECT * FROM mv_signoffs WHERE signoff_id=?", (signoff_id,)).fetchone()
        return self._signoff_row(row) if row else None

    def list_signoffs(self, shipment_id: str | None = None) -> list[dict[str, Any]]:
        sql = "SELECT * FROM mv_signoffs"
        params: list[Any] = []
        if shipment_id is not None:
            sql += " WHERE shipment_id=?"
            params.append(shipment_id)
        sql += " ORDER BY signoff_id ASC"
        with closing(self.connect()) as db:
            rows = db.execute(sql, params).fetchall()
        return [self._signoff_row(r) for r in rows]

    @staticmethod
    def _signoff_row(row: sqlite3.Row) -> dict[str, Any]:
        data = dict(row)
        data["resubmissions"] = _loads(data.pop("resubmissions_json", "[]"), [])
        data["raw_row"] = _loads(data.pop("raw_row_json", "{}"), {})
        return data

    # ------------------------------------------------------------------
    # 旧码文本确认登记（第一条复用码已确认为特定货物）
    # ------------------------------------------------------------------
    def upsert_confirmation(self, rec: dict[str, Any]) -> None:
        with self._lock, closing(self.connect()) as db:
            db.execute(
                """INSERT OR REPLACE INTO mv_code_confirmations
                   (code_key, code_text, goods_name, batch_ref, trace_code, report_ref,
                    confirmed_by, confirmed_at, note, created_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (
                    rec["code_key"], rec["code_text"], rec.get("goods_name", ""),
                    rec.get("batch_ref", ""), rec.get("trace_code", ""),
                    rec.get("report_ref", ""), rec.get("confirmed_by", ""),
                    rec.get("confirmed_at", ""), rec.get("note", ""), rec["created_at"],
                ),
            )
            db.commit()

    def get_confirmation(self, code_key: str) -> dict[str, Any] | None:
        with closing(self.connect()) as db:
            row = db.execute(
                "SELECT * FROM mv_code_confirmations WHERE code_key=?", (code_key,)
            ).fetchone()
        return dict(row) if row else None

    def list_confirmations(self) -> list[dict[str, Any]]:
        with closing(self.connect()) as db:
            rows = db.execute("SELECT * FROM mv_code_confirmations ORDER BY created_at ASC").fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------------
    # 实际发运箱台账（独立于清单的箱单事实）
    # ------------------------------------------------------------------
    def upsert_box(self, rec: dict[str, Any]) -> None:
        with self._lock, closing(self.connect()) as db:
            db.execute(
                """INSERT OR REPLACE INTO mv_shipment_boxes
                   (shipment_id, box_key, box_no, code_text, code_key, report_ref,
                    batch_ref, source, updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?)""",
                (
                    rec.get("shipment_id", ""), rec["box_key"], rec["box_no"],
                    rec.get("code_text", ""), rec.get("code_key", ""),
                    rec.get("report_ref", ""), rec.get("batch_ref", ""),
                    rec.get("source", "实际发运箱单"), rec["updated_at"],
                ),
            )
            db.commit()

    def get_box(self, shipment_id: str, box_key: str) -> dict[str, Any] | None:
        with closing(self.connect()) as db:
            row = db.execute(
                "SELECT * FROM mv_shipment_boxes WHERE shipment_id=? AND box_key=?",
                (shipment_id or "", box_key),
            ).fetchone()
        return dict(row) if row else None

    def list_boxes(self, shipment_id: str | None = None) -> list[dict[str, Any]]:
        sql = "SELECT * FROM mv_shipment_boxes"
        params: list[Any] = []
        if shipment_id is not None:
            sql += " WHERE shipment_id=?"
            params.append(shipment_id)
        sql += " ORDER BY updated_at ASC"
        with closing(self.connect()) as db:
            rows = db.execute(sql, params).fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------------
    # 版次切换 / 撤回转换
    # ------------------------------------------------------------------
    def insert_conversion(self, rec: dict[str, Any]) -> None:
        with self._lock, closing(self.connect()) as db:
            db.execute(
                """INSERT OR REPLACE INTO mv_conversions
                   (conversion_id, shipment_id, from_edition, to_edition, switched_by,
                    switched_at, status, rollback_at, rollback_by, rollback_reason,
                    receipt_no, note)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    rec["conversion_id"], rec.get("shipment_id", ""),
                    rec.get("from_edition", "OLD-V1"), rec.get("to_edition", "NEW-V2"),
                    rec.get("switched_by", ""), rec["switched_at"],
                    rec.get("status", "已启用"), rec.get("rollback_at", ""),
                    rec.get("rollback_by", ""), rec.get("rollback_reason", ""),
                    rec.get("receipt_no", ""), rec.get("note", ""),
                ),
            )
            db.commit()

    def get_conversion(self, conversion_id: str) -> dict[str, Any] | None:
        with closing(self.connect()) as db:
            row = db.execute(
                "SELECT * FROM mv_conversions WHERE conversion_id=?", (conversion_id,)
            ).fetchone()
        return dict(row) if row else None

    def list_conversions(self, shipment_id: str | None = None) -> list[dict[str, Any]]:
        sql = "SELECT * FROM mv_conversions"
        params: list[Any] = []
        if shipment_id is not None:
            sql += " WHERE shipment_id=?"
            params.append(shipment_id)
        sql += " ORDER BY switched_at ASC"
        with closing(self.connect()) as db:
            rows = db.execute(sql, params).fetchall()
        return [dict(r) for r in rows]

    def active_conversion(self, shipment_id: str) -> dict[str, Any] | None:
        """该发运范围当前生效的新格式切换单（精确范围优先，其次全局单）。"""
        with closing(self.connect()) as db:
            row = db.execute(
                """SELECT * FROM mv_conversions
                   WHERE status='已启用' AND (shipment_id=? OR shipment_id='')
                   ORDER BY (shipment_id=?) DESC, switched_at DESC LIMIT 1""",
                (shipment_id or "", shipment_id or ""),
            ).fetchone()
        return dict(row) if row else None

    def set_conversion_receipt(self, conversion_id: str, receipt_no: str) -> None:
        with self._lock, closing(self.connect()) as db:
            db.execute(
                "UPDATE mv_conversions SET receipt_no=? WHERE conversion_id=?",
                (receipt_no, conversion_id),
            )
            db.commit()

    def update_conversion_rollback(self, conversion_id: str, rec: dict[str, Any]) -> None:
        with self._lock, closing(self.connect()) as db:
            db.execute(
                """UPDATE mv_conversions SET status='已撤回', rollback_at=?, rollback_by=?,
                       rollback_reason=?, receipt_no=?
                   WHERE conversion_id=?""",
                (rec.get("rollback_at", ""), rec.get("rollback_by", ""),
                 rec.get("rollback_reason", ""), rec.get("receipt_no", ""), conversion_id),
            )
            db.commit()

    # ------------------------------------------------------------------
    # 回执 / 核验单
    # ------------------------------------------------------------------
    def insert_receipt(self, rec: dict[str, Any]) -> None:
        with self._lock, closing(self.connect()) as db:
            db.execute(
                """INSERT OR REPLACE INTO mv_receipts
                   (receipt_no, kind, manifest_id, conversion_id, shipment_id,
                    created_at, payload_json)
                   VALUES (?,?,?,?,?,?,?)""",
                (
                    rec["receipt_no"], rec.get("kind", "manifest_ingest"),
                    rec.get("manifest_id", ""), rec.get("conversion_id", ""),
                    rec.get("shipment_id", ""), rec["created_at"], _dumps(rec.get("payload", {})),
                ),
            )
            db.commit()

    def get_receipt(self, receipt_no: str) -> dict[str, Any] | None:
        with closing(self.connect()) as db:
            row = db.execute("SELECT * FROM mv_receipts WHERE receipt_no=?", (receipt_no,)).fetchone()
        if not row:
            return None
        data = dict(row)
        data["payload"] = _loads(data.pop("payload_json", "{}"), {})
        return data

    def list_receipts(self, *, manifest_id: str | None = None,
                      shipment_id: str | None = None) -> list[dict[str, Any]]:
        sql = "SELECT * FROM mv_receipts WHERE 1=1"
        params: list[Any] = []
        if manifest_id is not None:
            sql += " AND manifest_id=?"
            params.append(manifest_id)
        if shipment_id is not None:
            sql += " AND shipment_id=?"
            params.append(shipment_id)
        sql += " ORDER BY created_at ASC, receipt_no ASC"
        with closing(self.connect()) as db:
            rows = db.execute(sql, params).fetchall()
        result = []
        for row in rows:
            data = dict(row)
            data["payload"] = _loads(data.pop("payload_json", "{}"), {})
            result.append(data)
        return result

    def insert_sheet(self, sheet_no: str, shipment_id: str, generated_at: str,
                     payload: dict[str, Any]) -> None:
        with self._lock, closing(self.connect()) as db:
            db.execute(
                "INSERT OR REPLACE INTO mv_sheets (sheet_no, shipment_id, generated_at, payload_json) VALUES (?,?,?,?)",
                (sheet_no, shipment_id or "", generated_at, _dumps(payload)),
            )
            db.commit()

    def get_sheet(self, sheet_no: str) -> dict[str, Any] | None:
        with closing(self.connect()) as db:
            row = db.execute("SELECT * FROM mv_sheets WHERE sheet_no=?", (sheet_no,)).fetchone()
        if not row:
            return None
        data = dict(row)
        data["payload"] = _loads(data.pop("payload_json", "{}"), {})
        return data

    def list_sheets(self, shipment_id: str | None = None) -> list[dict[str, Any]]:
        sql = "SELECT sheet_no, shipment_id, generated_at FROM mv_sheets"
        params: list[Any] = []
        if shipment_id is not None:
            sql += " WHERE shipment_id=?"
            params.append(shipment_id)
        sql += " ORDER BY generated_at DESC"
        with closing(self.connect()) as db:
            rows = db.execute(sql, params).fetchall()
        return [dict(r) for r in rows]


migration_store = MigrationStore()
