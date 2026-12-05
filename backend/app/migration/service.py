"""溯源版本核验与旧清单迁移领域服务。

把任务中的业务规则落实为可执行的核验流程：

* 旧清单按原列名读取，缺来源字段一律 ``待核``，不猜仓储批次；
* 同一旧码文本被不同批次复用时，只有已有明确确认绑定的第一条
  （或与确认批次一致的出现行）认作特定货物，其余码进入补核；
* 新格式同时核对 码 / 实际发运箱 / 关联检测报告，任一环节对不上，
  对应箱 ``留待核对``；
* 已签领货物永久保留原清单内容与签领时间；同一签领经旧、新两种文件
  重提时，发运端签领台账只认一次（幂等去重 + 重提记录）；
* 新格式切换生成版次回执；撤回转换只改转换单状态，不抹掉任何已办记录；
* 出库发运以 ``溯源版本核验单`` 汇总实际签领与仍待核的货，并为
  采用版次、能继续的箱、需要补核的码分别出具回执。
"""
from __future__ import annotations

import hashlib
import os
import uuid
from datetime import datetime
from typing import Any

from app.migration.formats import (
    EDITION_NEW,
    EDITION_OLD,
    FORMAT_NEW,
    FORMAT_OLD,
    ParsedManifest,
    code_key,
    edition_label,
    normalize_datetime,
    parse_manifest,
)
from app.migration.storage import MigrationStore, migration_store
from app.store import store

# ---------------------------------------------------------------------------
# 原因码字典：code -> (中文说明, 是否阻断放行)
# ---------------------------------------------------------------------------
REASON_CATALOG: dict[str, tuple[str, bool]] = {
    "OLD_FORMAT_READABLE": ("旧清单按原列名成功读取", False),
    "SIGNED_PRESERVED": ("已送达货物保留原清单内容与签领时间", False),
    "TRIPLE_OK": ("码、实际发运箱、关联检测报告三者核对一致", False),
    "CODE_CONFIRMED_BINDING": ("复用旧码的第一条已确认为特定货物", False),
    "RESOLVED_MASTER": ("码已匹配平台溯源档案", False),
    "RESOLVED_CONFIRMATION": ("旧码文本已有库管确认的特定货物绑定", False),
    "MISSING_SOURCE_BATCH": ("旧清单缺少来源仓储批次字段，标为待核，不猜测仓储批次", True),
    "BATCH_NOT_FOUND": ("清单填写的批次在仓储档案中不存在，来源待核", True),
    "BATCH_NOT_CONFIRMED": ("关联仓储批次尚未确认，来源待核", True),
    "CODE_UNRESOLVED": ("旧码文本无溯源档案或确认绑定，需要补核", True),
    "CODE_NOT_ACTIVE": ("溯源码对应档案尚未确认/激活，需要补核", True),
    "CODE_REUSED_CROSS_BATCH": ("同一旧码文本被不同批次复用，需补核后才能放行", True),
    "CODE_REPORT_MISMATCH": ("溯源码关联检测报告与清单声明的检测报告不一致", True),
    "REPORT_NOT_FOUND": ("关联检测报告在质量检测模块中不存在", True),
    "REPORT_NOT_CONFIRMED": ("关联检测报告尚未确认", True),
    "BOX_MISSING": ("缺少实际发运箱号，无法完成三方核对", True),
    "BOX_CODE_MISMATCH": ("实际发运箱单登记的码与清单码不一致，箱留待核对", True),
    "BOX_REPORT_MISMATCH": ("实际发运箱单登记的检测报告与清单报告不一致，箱留待核对", True),
    "BOX_UNREGISTERED": ("该箱暂无独立发运箱单，按清单声明箱号登记待复核", False),
    "SIGN_DUPLICATE": ("同一签领经旧/新文件重复提交，发运端只认一次", False),
}

STATE_LABELS = {
    "signed": "已签领",
    "continuable": "可继续",
    "pending": "待核",
    "held": "留箱核对",
}

BLOCKING_BOX_REASONS = {
    "BOX_CODE_MISMATCH", "BOX_REPORT_MISMATCH", "CODE_REPORT_MISMATCH",
    "REPORT_NOT_FOUND", "REPORT_NOT_CONFIRMED", "BOX_MISSING",
}
CODE_RECHECK_REASONS = {
    "CODE_UNRESOLVED", "CODE_NOT_ACTIVE", "CODE_REUSED_CROSS_BATCH",
    "CODE_REPORT_MISMATCH",
}


def now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def new_no(prefix: str) -> str:
    return f"{prefix}-{datetime.now().strftime('%Y%m%d')}-{uuid.uuid4().hex[:6].upper()}"


def _reason(code: str) -> dict[str, Any]:
    label, blocking = REASON_CATALOG.get(code, (code, True))
    return {"code": code, "label": label, "blocking": blocking}


def _is_signed_row(mapped: dict[str, Any]) -> bool:
    flag = str(mapped.get("signed_flag", "") or "").strip().lower()
    if flag in ("是", "已签领", "已签收", "已领取", "signed", "true", "1", "yes", "y"):
        return True
    return bool(mapped.get("signer") or mapped.get("sign_time"))


class MigrationService:
    """迁移核验领域服务（单例 ``migration_service``）。"""

    def __init__(self, db: MigrationStore | None = None):
        self.db = db or migration_store

    # ------------------------------------------------------------------
    # 主数据索引（读现有 18 模块数据，不做任何写入）
    # ------------------------------------------------------------------
    @staticmethod
    def _master_indexes() -> dict[str, dict[str, dict[str, Any]]]:
        trace_by_code: dict[str, dict[str, Any]] = {}
        for row in store.rows("trace_code"):
            for field in ("溯源码号", "登记编号"):
                value = str(row.get(field, "") or "").strip()
                if value:
                    trace_by_code[code_key(value)] = row
        warehouse_by_ref: dict[str, dict[str, Any]] = {}
        for row in store.rows("warehouse"):
            for field in ("登记编号", "批次编号"):
                value = str(row.get(field, "") or "").strip()
                if value:
                    warehouse_by_ref[code_key(value)] = row
        quality_by_ref: dict[str, dict[str, Any]] = {}
        for row in store.rows("quality_test"):
            value = str(row.get("登记编号", "") or "").strip()
            if value:
                quality_by_ref[code_key(value)] = row
        return {
            "trace": trace_by_code,
            "warehouse": warehouse_by_ref,
            "quality": quality_by_ref,
        }

    # ------------------------------------------------------------------
    # 清单接收 / 解析 / 核验
    # ------------------------------------------------------------------
    def ingest_manifest(
        self,
        payload: Any,
        *,
        shipment_id: str | None = None,
        explicit_format: str | None = None,
        edition: str | None = None,
        filename: str = "",
        submitted_by: str = "",
        manifest_id: str | None = None,
    ) -> dict[str, Any]:
        parsed: ParsedManifest = parse_manifest(
            payload, explicit_format=explicit_format, explicit_edition=edition,
            filename=filename,
        )
        meta = parsed.top_level if isinstance(parsed.top_level, dict) else {}

        scope = (
            shipment_id
            or meta.get("shipment_id")
            or meta.get("shipment_no")
            or meta.get("发运批次")
            or meta.get("发运单号")
            or ""
        )
        scope = str(scope or "").strip()
        submitter = submitted_by or str(meta.get("submitted_by") or meta.get("提交方") or meta.get("车队") or "")
        mid = manifest_id or meta.get("manifest_id") or meta.get("清单编号") or new_no("MF")
        received_at = now_str()

        snapshot = payload if _json_safe(payload) else {"raw_text": str(payload)}
        self.db.insert_manifest({
            "manifest_id": mid,
            "shipment_id": scope,
            "source_format": parsed.format,
            "edition": parsed.edition,
            "edition_raw": parsed.edition_raw,
            "version_field": parsed.version_field,
            "filename": parsed.filename or filename,
            "submitted_by": submitter,
            "submitted_at": received_at,
            "status": "已接收",
            "content_snapshot": snapshot,
            "note": "；".join(parsed.parse_warnings),
        })

        # 载荷内可携带实际发运箱单与旧码确认登记，先落库再核验。
        self._register_embedded_boxes(scope, meta)
        self._register_embedded_confirmations(meta, received_at)

        created_line_ids: list[int] = []
        for index, mapped in enumerate(parsed.rows, start=1):
            row_scope = scope or str(mapped.get("shipment") or "").strip()
            rec = {
                "manifest_id": mid,
                "shipment_id": row_scope,
                "line_no": index,
                "box_no": mapped.get("box", ""),
                "code_text": mapped.get("code", ""),
                "code_key": code_key(mapped.get("code", "")),
                "goods_name": mapped.get("goods", ""),
                "batch_raw": mapped.get("batch", ""),
                "report_ref": mapped.get("report", ""),
                "signer": mapped.get("signer", ""),
                "sign_time": normalize_datetime(mapped.get("sign_time", "")),
                "qty": mapped.get("qty", ""),
                "vehicle": mapped.get("vehicle", ""),
                "sign_key": mapped.get("sign_key", ""),
                "signed": _is_signed_row(mapped),
                "state": "pending",
                "state_label": STATE_LABELS["pending"],
                "raw_row": mapped.get("raw", {}) or {},
                "created_at": received_at,
            }
            created_line_ids.append(self.db.insert_line(rec))

        # 全量重算核验结果（跨清单复用冲突需要历史行参与；分组按发运范围隔离）。
        all_evaluations = self.reconcile_scope(None)
        eval_by_id = {e["line_id"]: e for e in all_evaluations}
        current = [eval_by_id[i] for i in created_line_ids if i in eval_by_id]

        # 已签领行进入发运端签领台账（幂等）。
        sign_receipts: list[dict[str, Any]] = []
        duplicates = 0
        for ev in current:
            if ev.get("signed"):
                signoff, duplicate = self._ensure_signoff_from_line(ev, mid)
                if signoff:
                    self.db.update_line_evaluation(ev["line_id"], {**ev, "signoff_id": signoff["signoff_id"]})
                    ev["signoff_id"] = signoff["signoff_id"]
                    sign_receipts.append(self._sign_receipt_view(signoff, duplicate))
                    if duplicate:
                        duplicates += 1

        active_conversion = self.db.active_conversion(scope)
        receipt = self._build_ingest_receipt(
            manifest_id=mid, scope=scope, parsed=parsed, lines=current,
            sign_receipts=sign_receipts, duplicates=duplicates,
            active_conversion=active_conversion,
        )
        self.db.insert_receipt({
            "receipt_no": receipt["receipt_no"], "kind": "manifest_ingest",
            "manifest_id": mid, "conversion_id": receipt["conversion_id"] or "",
            "shipment_id": scope, "created_at": receipt["created_at"], "payload": receipt,
        })
        self.db.update_manifest_receipt(mid, receipt["receipt_no"], "已核验")

        counts = self._counts(current)
        return {
            "ok": True,
            "message": f"清单 {mid} 已按{('新' if parsed.is_new else '旧')}格式接收并完成核验",
            "manifest_id": mid,
            "manifest_no": mid,
            "shipment_id": scope,
            "format": parsed.format,
            "source_format": parsed.format,
            "edition": parsed.edition,
            "edition_raw": parsed.edition_raw,
            "version_field": parsed.version_field,
            "adopted_edition": parsed.edition,
            "adoption": "new_native" if parsed.is_new else "legacy_columns_readable",
            "current_edition": EDITION_NEW if active_conversion else EDITION_OLD,
            "conversion_id": active_conversion["conversion_id"] if active_conversion else None,
            "filename": parsed.filename or filename,
            "submitted_by": submitter,
            "submitted_at": received_at,
            "total_rows": len(current),
            "total": len(current),
            "lines": [self._line_view(e) for e in current],
            "receipt": receipt,
            "receipt_no": receipt["receipt_no"],
            "counts": counts,
            "continuable_boxes": receipt["continuable_boxes"],
            "held_boxes": receipt["held_boxes"],
            "codes_to_recheck": receipt["codes_to_recheck"],
            "duplicate_signoffs": duplicates,
            "parse_warnings": parsed.parse_warnings,
        }

    # ------------------------------------------------------------------
    # 核验核心
    # ------------------------------------------------------------------
    def reconcile_scope(self, shipment_id: str | None) -> list[dict[str, Any]]:
        """对一个发运范围（或全部）的所有清单行重新执行三方核对与复用判定。"""
        lines = self.db.list_lines(shipment_id=shipment_id) if shipment_id is not None else self.db.list_lines()
        indexes = self._master_indexes()
        confirmations = {c["code_key"]: c for c in self.db.list_confirmations()}

        evaluations: list[dict[str, Any]] = []
        for line in lines:
            evaluations.append(self._evaluate_line(line, indexes, confirmations))

        self._apply_reuse_rules(evaluations)

        for ev in evaluations:
            self.db.update_line_evaluation(ev["line_id"], ev)
        return evaluations

    def _evaluate_line(
        self,
        line: dict[str, Any],
        indexes: dict[str, dict[str, dict[str, Any]]],
        confirmations: dict[str, dict[str, Any]],
    ) -> dict[str, Any]:
        ev = dict(line)
        reasons: list[dict[str, Any]] = []
        checks: dict[str, str] = {}
        code_text = line.get("code_text", "")
        ckey = line.get("code_key") or code_key(code_text)
        ev["code_key"] = ckey
        scope = line.get("shipment_id", "")
        box_no = line.get("box_no", "").strip()
        batch_raw = line.get("batch_raw", "").strip()
        report_ref = line.get("report_ref", "").strip()
        # mv_lines 不冗余存格式/版次，从所属清单读取（核验以清单文件版次为准）。
        manifest = self.db.get_manifest(line["manifest_id"]) if line.get("manifest_id") else None
        fmt = manifest["source_format"] if manifest else FORMAT_OLD
        edition = manifest["edition"] if manifest else EDITION_OLD
        ev["format"] = fmt
        ev["edition"] = edition
        if fmt == FORMAT_OLD:
            reasons.append(_reason("OLD_FORMAT_READABLE"))

        # ---- 码：平台溯源档案 -> 库管确认绑定 -> 未解析 ----------------
        trace = indexes["trace"].get(ckey)
        confirmation = confirmations.get(ckey)
        resolution = "none"
        confirmed_batch_key = ""
        expected_report = ""
        expected_batch = ""
        if trace is not None:
            resolution = "master"
            reasons.append(_reason("RESOLVED_MASTER"))
            if str(trace.get("status", "")) != "已确认":
                reasons.append(_reason("CODE_NOT_ACTIVE"))
            expected_report = str(trace.get("关联检测报告", "") or "").strip()
            expected_batch = str(trace.get("关联仓储批次", "") or trace.get("关联批次", "") or "").strip()
            checks["code"] = "ok" if trace.get("status") == "已确认" else "inactive"
        elif confirmation is not None:
            resolution = "confirmation"
            reasons.append(_reason("RESOLVED_CONFIRMATION"))
            confirmed_batch_key = code_key(confirmation.get("batch_ref", ""))
            expected_report = str(confirmation.get("report_ref", "") or "").strip()
            expected_batch = str(confirmation.get("batch_ref", "") or "").strip()
            checks["code"] = "confirmed"
        else:
            checks["code"] = "unresolved"
            reasons.append(_reason("CODE_UNRESOLVED"))

        # ---- 来源仓储批次：缺失绝不猜测（即使码能关联到主数据批次也不回填） ----
        resolved_batch = ""
        if not batch_raw:
            reasons.append(_reason("MISSING_SOURCE_BATCH"))
            checks["batch"] = "missing"
        else:
            wh = indexes["warehouse"].get(code_key(batch_raw))
            if wh is not None:
                resolved_batch = str(wh.get("登记编号") or wh.get("批次编号") or batch_raw)
                if str(wh.get("status", "")) != "已确认":
                    reasons.append(_reason("BATCH_NOT_CONFIRMED"))
                    checks["batch"] = "unconfirmed"
                else:
                    checks["batch"] = "ok"
            elif confirmation and confirmation.get("batch_ref") and code_key(confirmation["batch_ref"]) == code_key(batch_raw):
                resolved_batch = str(confirmation["batch_ref"])
                checks["batch"] = "confirmed"
            elif confirmation and not confirmation.get("batch_ref"):
                resolved_batch = batch_raw
                checks["batch"] = "declared"
            elif expected_batch and code_key(expected_batch) == code_key(batch_raw):
                # 批次原文与码主数据登记的批次写法一致（如 WARE-001），视为已解析。
                resolved_batch = expected_batch
                checks["batch"] = "ok"
            else:
                reasons.append(_reason("BATCH_NOT_FOUND"))
                checks["batch"] = "unknown"
        ev["source_batch"] = batch_raw
        ev["resolved_batch"] = resolved_batch

        # ---- 检测报告（新格式必须三方核对；旧格式带了报告也核对） ----
        if report_ref:
            qual = indexes["quality"].get(code_key(report_ref))
            if qual is None:
                reasons.append(_reason("REPORT_NOT_FOUND"))
                checks["report"] = "missing"
            elif str(qual.get("status", "")) != "已确认":
                reasons.append(_reason("REPORT_NOT_CONFIRMED"))
                checks["report"] = "unconfirmed"
            elif expected_report and code_key(expected_report) != code_key(report_ref):
                reasons.append(_reason("CODE_REPORT_MISMATCH"))
                checks["report"] = "mismatch"
            else:
                checks["report"] = "ok"
        else:
            checks["report"] = "skipped"

        # ---- 实际发运箱：与独立箱单核对 ------------------------------
        if not box_no:
            reasons.append(_reason("BOX_MISSING"))
            checks["box"] = "missing"
        else:
            box_rec = self.db.get_box(scope, code_key(box_no))
            if box_rec is None:
                # 也允许不带 scope 的全局箱单（历史数据/未指定发运范围）。
                box_rec = next((b for b in self.db.list_boxes()
                                if code_key(b.get("box_no", "")) == code_key(box_no) and
                                (not scope or not b.get("shipment_id"))), None)
            if box_rec is None:
                checks["box"] = "unregistered"
                reasons.append(_reason("BOX_UNREGISTERED"))
            else:
                box_code_key = code_key(box_rec.get("code_text", ""))
                box_report = str(box_rec.get("report_ref", "") or "").strip()
                if box_code_key and ckey and box_code_key != ckey:
                    reasons.append(_reason("BOX_CODE_MISMATCH"))
                    checks["box"] = "code_mismatch"
                elif box_report and report_ref and code_key(box_report) != code_key(report_ref):
                    reasons.append(_reason("BOX_REPORT_MISMATCH"))
                    checks["box"] = "report_mismatch"
                else:
                    checks["box"] = "ok"

        ev["checks"] = checks
        ev["reasons"] = reasons
        ev["resolution"] = resolution

        # ---- 状态裁决 -------------------------------------------------
        blocking = [r for r in reasons if r["blocking"]]
        box_blocked = any(r["code"] in BLOCKING_BOX_REASONS for r in reasons)
        signed = bool(line.get("signed")) or bool(line.get("signer") or line.get("sign_time"))
        ev["signed"] = signed
        if blocking:
            ev["state"] = "held" if box_blocked else "pending"
            ev["state_label"] = STATE_LABELS["held"] if box_blocked else STATE_LABELS["pending"]
            ev["box_held"] = bool(box_no and box_blocked)
        elif signed:
            ev["state"] = "signed"
            ev["state_label"] = STATE_LABELS["signed"]
            ev["box_held"] = False
            reasons.append(_reason("SIGNED_PRESERVED"))
        else:
            ev["state"] = "continuable"
            ev["state_label"] = STATE_LABELS["continuable"]
            ev["box_held"] = False
        if not blocking and checks.get("code") == "ok" and checks.get("report") in ("ok", "skipped") and checks.get("box") in ("ok", "unregistered", "skipped"):
            if not any(r["code"] == "TRIPLE_OK" for r in reasons) and (fmt == FORMAT_NEW or report_ref or checks.get("box") == "ok"):
                reasons.append(_reason("TRIPLE_OK"))
        ev["reasons"] = reasons
        return ev

    def _apply_reuse_rules(self, evaluations: list[dict[str, Any]]) -> None:
        """同一码文本对应多个不同批次时的复用冲突裁决。

        规则：按 (发运范围, 码比较键) 分组；组内出现 ≥2 个不同批次键即复用。
        已有确认绑定且批次匹配（或确认未指定批次时的最早出现行）认作
        「第一条已确认特定货物」；其余出现行追加 CODE_REUSED_CROSS_BATCH，
        阻断并把箱留待补核。
        """
        groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
        for ev in evaluations:
            groups.setdefault((ev.get("shipment_id", ""), ev.get("code_key", "")), []).append(ev)

        confirmations = {c["code_key"]: c for c in self.db.list_confirmations()}
        for (scope, ckey), group in groups.items():
            batch_keys = {self._line_batch_key(ev) for ev in group if self._line_batch_key(ev)}
            if len(batch_keys) < 2:
                continue
            confirmation = confirmations.get(ckey)
            # 按清单顺序确定“第一条”。
            ordered = sorted(group, key=lambda e: (e.get("manifest_id", ""), e.get("line_no", 0), e.get("line_id", 0)))
            confirmed_line_ids: set[int] = set()
            if confirmation is not None:
                conf_batch = code_key(confirmation.get("batch_ref", ""))
                if conf_batch:
                    for ev in ordered:
                        if self._line_batch_key(ev) == conf_batch:
                            confirmed_line_ids.add(ev["line_id"])
                else:
                    confirmed_line_ids.add(ordered[0]["line_id"])

            for ev in ordered:
                codes = {r["code"] for r in ev["reasons"]}
                if ev["line_id"] in confirmed_line_ids:
                    if "CODE_CONFIRMED_BINDING" not in codes:
                        ev["reasons"].append(_reason("CODE_CONFIRMED_BINDING"))
                    # 确认行不因复用冲突被阻断（它就是已确认的特定货物）。
                    ev["reasons"] = [r for r in ev["reasons"]
                                     if r["code"] != "CODE_REUSED_CROSS_BATCH"]
                else:
                    if "CODE_REUSED_CROSS_BATCH" not in codes:
                        ev["reasons"].append(_reason("CODE_REUSED_CROSS_BATCH"))
                    # 复用冲突使该箱/码进入待核。
                    blocking = [r for r in ev["reasons"] if r["blocking"]]
                    ev["state"] = "held" if ev.get("box_no") else "pending"
                    ev["state_label"] = STATE_LABELS["held"] if ev.get("box_no") else STATE_LABELS["pending"]
                    ev["box_held"] = bool(ev.get("box_no"))

    @staticmethod
    def _line_batch_key(ev: dict[str, Any]) -> str:
        return code_key(ev.get("resolved_batch") or ev.get("source_batch") or ev.get("batch_raw") or "")

    # ------------------------------------------------------------------
    # 签领台账（幂等）
    # ------------------------------------------------------------------
    def _dedup_key(self, *, sign_key: str, shipment_id: str, box_no: str,
                   code_text: str, signer: str, sign_time: str) -> str:
        if sign_key:
            return "SIGNKEY:" + str(sign_key).strip()
        fp = "|".join([
            str(shipment_id or "").strip(),
            str(box_no or "").strip(),
            code_key(code_text),
            str(signer or "").strip(),
            normalize_datetime(sign_time),
        ])
        return "FP:" + hashlib.sha1(fp.encode("utf-8")).hexdigest()[:16]

    @staticmethod
    def _event_key(shipment_id: str, box_no: str, code_text: str) -> str:
        return f"EVT:{shipment_id or ''}|{str(box_no or '').strip()}|{code_key(code_text)}"

    def _ensure_signoff_from_line(self, ev: dict[str, Any], manifest_id: str) -> tuple[dict[str, Any] | None, bool]:
        dedup_key = self._dedup_key(
            sign_key=ev.get("sign_key", ""), shipment_id=ev.get("shipment_id", ""),
            box_no=ev.get("box_no", ""), code_text=ev.get("code_text", ""),
            signer=ev.get("signer", ""), sign_time=ev.get("sign_time", ""),
        )
        event_key = self._event_key(ev.get("shipment_id", ""), ev.get("box_no", ""), ev.get("code_text", ""))
        existing = self.db.get_signoff_by_key(dedup_key)
        duplicate = False
        if existing is None and ev.get("box_no"):
            existing = self.db.find_signoff_event(ev.get("shipment_id", ""), ev["box_no"], ev.get("code_key", ""))
            if existing is not None:
                dedup_key = existing["dedup_key"]
        if existing is not None:
            duplicate = True
            sub = {
                "at": now_str(), "manifest_id": manifest_id,
                "format": ev.get("format", ""), "edition": ev.get("edition", ""),
                "line_no": ev.get("line_no"), "source": "manifest_resubmission",
            }
            self.db.add_resubmission(existing["signoff_id"], sub)
            return self.db.get_signoff(existing["signoff_id"]), True

        signoff_id = self.db.insert_signoff({
            "dedup_key": dedup_key,
            "event_key": event_key,
            "shipment_id": ev.get("shipment_id", ""),
            "manifest_id": manifest_id,
            "line_id": ev.get("line_id"),
            "box_no": ev.get("box_no", ""),
            "code_text": ev.get("code_text", ""),
            "code_key": ev.get("code_key", ""),
            "goods_name": ev.get("goods_name", ""),
            "signer": ev.get("signer", ""),
            "sign_time": normalize_datetime(ev.get("sign_time", "")) or now_str(),
            "received_at": now_str(),
            "source_format": ev.get("format", ""),
            "edition": ev.get("edition", ""),
            "origin_manifest_id": manifest_id,
            "origin_line_id": ev.get("line_id"),
            "raw_row": ev.get("raw_row", {}),
        })
        return self.db.get_signoff(signoff_id), False

    def record_signoff(self, data: dict[str, Any]) -> dict[str, Any]:
        """车队签领 / 发运端登记实际签领；同一签领重复提交只认一次。"""
        shipment_id = str(data.get("shipment_id") or data.get("发运批次") or data.get("shipment_no") or "").strip()
        box_no = str(data.get("box_no") or data.get("箱号") or data.get("实际发运箱") or "").strip()
        code_text = str(data.get("code_text") or data.get("code") or data.get("溯源码") or data.get("旧溯源码") or "").strip()
        signer = str(data.get("signer") or data.get("签领人") or data.get("签收人") or "").strip()
        sign_time = normalize_datetime(data.get("sign_time") or data.get("签领时间") or "")
        sign_key = str(data.get("sign_key") or data.get("签领凭据号") or "").strip()
        manifest_id = str(data.get("manifest_id") or "").strip()
        if not box_no or not code_text:
            raise ValueError("签领必须提供箱号（box_no）和溯源码（code_text）")

        dedup_key = self._dedup_key(
            sign_key=sign_key, shipment_id=shipment_id, box_no=box_no,
            code_text=code_text, signer=signer, sign_time=sign_time,
        )
        event_key = self._event_key(shipment_id, box_no, code_text)
        existing = self.db.get_signoff_by_key(dedup_key)
        if existing is None:
            existing = self.db.find_signoff_event(shipment_id, box_no, code_key(code_text))
        duplicate = False
        if existing is not None:
            duplicate = True
            self.db.add_resubmission(existing["signoff_id"], {
                "at": now_str(), "manifest_id": manifest_id,
                "format": data.get("format", ""), "edition": data.get("edition", ""),
                "source": data.get("source") or "sign_endpoint_resubmission",
                "payload": {k: v for k, v in data.items() if k not in ("raw",)},
            })
            signoff = self.db.get_signoff(existing["signoff_id"])
        else:
            sid = self.db.insert_signoff({
                "dedup_key": dedup_key, "event_key": event_key,
                "shipment_id": shipment_id, "manifest_id": manifest_id,
                "box_no": box_no, "code_text": code_text, "code_key": code_key(code_text),
                "goods_name": str(data.get("goods_name") or data.get("药材名称") or ""),
                "signer": signer, "sign_time": sign_time or now_str(),
                "received_at": now_str(),
                "source_format": str(data.get("format") or data.get("source_format") or ""),
                "edition": str(data.get("edition") or ""),
                "origin_manifest_id": manifest_id,
                "raw_row": data.get("raw_row") if isinstance(data.get("raw_row"), dict) else data,
            })
            signoff = self.db.get_signoff(sid)

        receipt = self._build_sign_receipt(signoff, duplicate)
        self.db.insert_receipt({
            "receipt_no": receipt["receipt_no"], "kind": "sign",
            "manifest_id": manifest_id, "shipment_id": shipment_id,
            "created_at": receipt["created_at"], "payload": receipt,
        })
        return {
            "ok": True,
            "duplicate": duplicate,
            "message": ("同一签领已在发运端认录，本次为重提，不重复计签领"
                        if duplicate else "签领已在发运端认录"),
            "signoff": self._signoff_view(signoff),
            "receipt": receipt,
            "receipt_no": receipt["receipt_no"],
            "signoff_count": len(self.db.list_signoffs(shipment_id or None)),
        }

    # ------------------------------------------------------------------
    # 版次切换与撤回
    # ------------------------------------------------------------------
    def create_conversion(self, data: dict[str, Any]) -> dict[str, Any]:
        shipment_id = str(data.get("shipment_id") or data.get("发运批次") or "").strip()
        cid = str(data.get("conversion_id") or data.get("id") or new_no("CV")).strip()
        existing = self.db.get_conversion(cid)
        if existing is not None:
            return {"ok": True, "duplicate": True, "conversion": existing,
                    "message": f"转换单 {cid} 已存在"}
        to_edition = str(data.get("to_edition") or data.get("target_edition") or EDITION_NEW).strip()
        if to_edition in ("V2", "v2", "2.0", "2"):
            to_edition = EDITION_NEW
        from_edition = str(data.get("from_edition") or EDITION_OLD).strip() or EDITION_OLD
        switched_by = str(data.get("switched_by") or data.get("operator") or data.get("库管") or "库管").strip()
        switched_at = now_str()

        # 切换时先把当前范围核验一遍，回执里带上能继续的箱和待补核的码。
        evaluations = self.reconcile_scope(shipment_id or None)
        scope_lines = [e for e in evaluations if (e.get("shipment_id") or "") == shipment_id] if shipment_id else evaluations

        self.db.insert_conversion({
            "conversion_id": cid, "shipment_id": shipment_id,
            "from_edition": from_edition, "to_edition": to_edition,
            "switched_by": switched_by, "switched_at": switched_at,
            "status": "已启用", "note": str(data.get("note") or ""),
        })
        receipt = self._build_conversion_receipt(
            cid, shipment_id, from_edition, to_edition, switched_by, switched_at, scope_lines,
        )
        self.db.insert_receipt({
            "receipt_no": receipt["receipt_no"], "kind": "conversion",
            "conversion_id": cid, "shipment_id": shipment_id,
            "created_at": switched_at, "payload": receipt,
        })
        self.db.set_conversion_receipt(cid, receipt["receipt_no"])
        conv = self.db.get_conversion(cid)
        return {
            "ok": True,
            "message": f"已切换到新格式版次 {to_edition}，切换回执已出具",
            "conversion": conv,
            "receipt": receipt,
            "receipt_no": receipt["receipt_no"],
            "adopted_edition": to_edition,
            "continuable_boxes": receipt["continuable_boxes"],
            "codes_to_recheck": receipt["codes_to_recheck"],
        }

    def rollback_conversion(self, conversion_id: str, data: dict[str, Any] | None = None) -> dict[str, Any]:
        data = data or {}
        conv = self.db.get_conversion(conversion_id)
        if conv is None:
            raise KeyError(f"转换单 {conversion_id} 不存在")
        shipment_id = conv.get("shipment_id", "")
        preserved_signoffs = self.db.list_signoffs(shipment_id or None)
        if shipment_id:
            preserved_signoffs = [s for s in preserved_signoffs if s.get("shipment_id") == shipment_id]
        preserved_manifests = self.db.list_manifests(shipment_id or None)
        if shipment_id:
            preserved_manifests = [m for m in preserved_manifests if m.get("shipment_id") == shipment_id]
        preserved_lines = self.db.list_lines(shipment_id=shipment_id) if shipment_id else self.db.list_lines()

        already = conv.get("status") == "已撤回"
        rollback_at = now_str()
        rollback_by = str(data.get("rolled_back_by") or data.get("operator") or "库管").strip()
        reason = str(data.get("reason") or data.get("rollback_reason") or "").strip()

        receipt = self._build_rollback_receipt(
            conv, rollback_at, rollback_by, reason,
            manifest_count=len(preserved_manifests), line_count=len(preserved_lines),
            signoff_count=len(preserved_signoffs),
            signoffs=[self._signoff_view(s) for s in preserved_signoffs],
        )
        if not already:
            self.db.update_conversion_rollback(conversion_id, {
                "rollback_at": rollback_at, "rollback_by": rollback_by,
                "rollback_reason": reason, "receipt_no": receipt["receipt_no"],
            })
        self.db.insert_receipt({
            "receipt_no": receipt["receipt_no"], "kind": "rollback",
            "conversion_id": conversion_id, "shipment_id": shipment_id,
            "created_at": rollback_at, "payload": receipt,
        })
        return {
            "ok": True,
            "already_rolled_back": already,
            "message": ("转换已撤回；清单原文、核验行与签领记录全部保留，未抹掉任何已办记录"
                        if not already else "转换单此前已撤回，已办记录仍完整保留"),
            "conversion": self.db.get_conversion(conversion_id),
            "receipt": receipt,
            "receipt_no": receipt["receipt_no"],
            "preserved": {
                "manifests": len(preserved_manifests),
                "lines": len(preserved_lines),
                "signoffs": len(preserved_signoffs),
            },
        }

    # ------------------------------------------------------------------
    # 溯源版本核验单
    # ------------------------------------------------------------------
    def generate_sheet(self, shipment_id: str | None = None, *, persist: bool = True) -> dict[str, Any]:
        evaluations = self.reconcile_scope(shipment_id) if shipment_id is not None else self.reconcile_scope(None)
        if shipment_id:
            evaluations = [e for e in evaluations if e.get("shipment_id") == shipment_id]
        manifests = self.db.list_manifests(shipment_id) if shipment_id else self.db.list_manifests()
        signoffs = self.db.list_signoffs(shipment_id) if shipment_id else self.db.list_signoffs()
        if shipment_id:
            signoffs = [s for s in signoffs if s.get("shipment_id") == shipment_id]
        # 转换单按时间排序；范围内核验包含本范围单与全局切换单（shipment_id 为空）。
        conversions = self.db.list_conversions()
        if shipment_id:
            conversions = [c for c in conversions if c.get("shipment_id") == shipment_id or not c.get("shipment_id")]
        receipts = self.db.list_receipts(shipment_id=shipment_id) if shipment_id else self.db.list_receipts()
        if shipment_id:
            receipts = [r for r in receipts if r.get("shipment_id") == shipment_id]

        active = next((c for c in conversions if c.get("status") == "已启用"), None)
        latest_conversion = conversions[-1] if conversions else None
        signed_evals = [e for e in evaluations if e.get("state") == "signed"]
        continuable = [e for e in evaluations if e.get("state") == "continuable"]
        pending = [e for e in evaluations if e.get("state") in ("pending", "held")]
        held = [e for e in evaluations if e.get("box_held") or e.get("state") == "held"]

        recheck_keys: set[str] = set()
        for ev in evaluations:
            if {r["code"] for r in ev.get("reasons", [])} & CODE_RECHECK_REASONS:
                recheck_keys.add(ev.get("code_text") or ev.get("code_key"))
        recheck_map: dict[str, dict[str, Any]] = {}
        for ev in evaluations:
            key = ev.get("code_text") or ev.get("code_key")
            if key not in recheck_keys:
                continue
            entry = recheck_map.setdefault(key, {
                "code_text": ev.get("code_text", ""), "code_key": ev.get("code_key", ""),
                "reasons": [], "occurrences": [],
            })
            for r in ev["reasons"]:
                if r["code"] in CODE_RECHECK_REASONS and r not in entry["reasons"]:
                    entry["reasons"].append(r)
            entry["occurrences"].append({
                "manifest_id": ev.get("manifest_id"), "line_no": ev.get("line_no"),
                "box_no": ev.get("box_no"), "batch": ev.get("resolved_batch") or ev.get("source_batch") or ev.get("batch_raw"),
                "state": ev.get("state"),
            })
        codes_to_recheck = sorted(recheck_map.keys())

        # 实际签领以发运端台账为准（去重后的唯一事件），并保留首次来源的原内容/时间。
        signed_items = []
        for s in signoffs:
            signed_items.append({
                "signoff_id": s["signoff_id"],
                "box_no": s.get("box_no", ""),
                "code_text": s.get("code_text", ""),
                "goods_name": s.get("goods_name", ""),
                "signer": s.get("signer", ""),
                "sign_time": s.get("sign_time", ""),
                "received_at": s.get("received_at", ""),
                "source_format": s.get("source_format", ""),
                "edition": s.get("edition", ""),
                "origin_manifest_id": s.get("origin_manifest_id", ""),
                "origin_line_id": s.get("origin_line_id"),
                "resubmit_count": s.get("resubmit_count", 0),
                "duplicate_submissions": s.get("resubmissions", []),
                "original_row": s.get("raw_row", {}),
                "preserved_original": True,
            })

        latest_ingest_receipt = next(
            (r["payload"] for r in reversed(receipts) if r.get("kind") == "manifest_ingest"), None
        )
        sheet_no = new_no("TVV")
        generated_at = now_str()
        sheet = {
            "ok": True,
            "sheet_no": sheet_no,
            "sheet_type": "trace_version_verification",
            "title": "溯源版本核验单",
            "document_name": "溯源版本核验单",
            "shipment_id": shipment_id or "__ALL__",
            "scope": shipment_id or "全部迁移清单",
            "generated_at": generated_at,
            "adopted_edition": latest_ingest_receipt.get("adopted_edition") if latest_ingest_receipt else (active["to_edition"] if active else EDITION_OLD),
            "current_edition": active["to_edition"] if active else EDITION_OLD,
            "version_receipt": latest_ingest_receipt.get("version_receipt") if latest_ingest_receipt else (
                self._version_receipt(active, None) if active else None
            ),
            "conversion": dict(latest_conversion) if latest_conversion else None,
            "active_conversion": dict(active) if active else None,
            "conversions": [dict(c) for c in conversions],
            "summary": {
                "manifest_count": len(manifests),
                "line_count": len(evaluations),
                "box_count": len({e.get("box_no") for e in evaluations if e.get("box_no")}),
                "signed_count": len(signoffs),
                "signed_line_count": len(signed_evals),
                "continuable_box_count": len({e["box_no"] for e in continuable if e.get("box_no")}),
                "pending_count": len(pending),
                "held_box_count": len({e["box_no"] for e in held if e.get("box_no")}),
                "recheck_code_count": len(codes_to_recheck),
                "duplicate_signoff_count": sum(s.get("resubmit_count", 0) for s in signoffs),
            },
            "signed": signed_items,
            "actual_signoffs": [self._signoff_view(s) for s in signoffs],
            "continuable_boxes": sorted({e["box_no"] for e in continuable if e.get("box_no")}),
            "continuable_items": [self._line_view(e) for e in continuable],
            "pending": [self._line_view(e) for e in pending],
            "pending_items": [self._line_view(e) for e in pending],
            "held_boxes": sorted({e["box_no"] for e in held if e.get("box_no")}),
            "codes_to_recheck": codes_to_recheck,
            "code_items": list(recheck_map.values()),
            "box_receipts": self._box_receipts(evaluations),
            "code_receipts": list(recheck_map.values()),
            "receipts": [
                {k: r.get(k) for k in ("receipt_no", "kind", "manifest_id", "conversion_id", "shipment_id", "created_at")}
                | {"summary": r["payload"].get("summary", {})}
                for r in receipts
            ],
            "message": "核验单已按实际签领台账核对：已签领货物保留原清单内容与签领时间，对不上的箱与码已列入待核/补核",
        }
        if persist:
            self.db.insert_sheet(sheet_no, shipment_id or "", generated_at, sheet)
        return sheet

    def get_sheet(self, sheet_no: str) -> dict[str, Any] | None:
        row = self.db.get_sheet(sheet_no)
        return row["payload"] if row else None

    def list_sheets(self, shipment_id: str | None = None) -> list[dict[str, Any]]:
        return self.db.list_sheets(shipment_id)

    # ------------------------------------------------------------------
    # 回执组装
    # ------------------------------------------------------------------
    def _version_receipt(self, active_conversion: dict[str, Any] | None,
                         parsed: ParsedManifest | None) -> dict[str, Any]:
        if parsed is not None:
            return {
                "receipt_section": "version",
                "title": "文件版次回执",
                "adopted_edition": parsed.edition,
                "edition_label": edition_label(parsed.edition),
                "edition_raw": parsed.edition_raw,
                "version_field": parsed.version_field or "（未提供版本字段，按表头判定）",
                "source_format": parsed.format,
                "adoption": "new_native" if parsed.is_new else "legacy_columns_readable",
                "adoption_detail": (
                    "新格式清单按新版字段直接读取并执行码/箱/报告三方核对"
                    if parsed.is_new else
                    "旧版清单仍按原列名读取；缺来源字段标待核，不猜仓储批次；"
                    "原清单内容完整留存"
                ),
                "platform_current_edition": (active_conversion or {}).get("to_edition", EDITION_NEW) if active_conversion else EDITION_OLD,
                "conversion_id": (active_conversion or {}).get("conversion_id"),
                "conversion_status": (active_conversion or {}).get("status"),
            }
        return {
            "receipt_section": "version",
            "title": "文件版次回执",
            "adopted_edition": (active_conversion or {}).get("to_edition", EDITION_NEW),
            "edition_label": edition_label((active_conversion or {}).get("to_edition", EDITION_NEW)),
            "platform_current_edition": (active_conversion or {}).get("to_edition", EDITION_NEW),
            "conversion_id": (active_conversion or {}).get("conversion_id"),
            "conversion_status": (active_conversion or {}).get("status", "无切换单"),
            "adoption_detail": "新格式切换已生效" if active_conversion else "当前为旧格式交换基线",
        }

    def _box_receipts(self, lines: list[dict[str, Any]]) -> list[dict[str, Any]]:
        result = []
        for ev in sorted(lines, key=lambda e: (e.get("line_no", 0), e.get("line_id", 0))):
            blocking = [r["code"] for r in ev.get("reasons", []) if r.get("blocking")]
            if ev.get("state") == "signed":
                decision = "signed"
            elif ev.get("state") == "continuable":
                decision = "continuable"
            elif ev.get("state") == "held":
                decision = "held"
            else:
                decision = "pending"
            result.append({
                "receipt_section": "box",
                "box_no": ev.get("box_no", ""),
                "line_no": ev.get("line_no"),
                "manifest_id": ev.get("manifest_id"),
                "code_text": ev.get("code_text", ""),
                "decision": decision,
                "decision_label": STATE_LABELS.get(ev.get("state"), ev.get("state_label", "")),
                "blocking_reasons": blocking,
                "reasons": ev.get("reasons", []),
                "box_held": bool(ev.get("box_held")),
            })
        return result

    def _code_receipts(self, lines: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[str]]:
        grouped: dict[str, dict[str, Any]] = {}
        for ev in lines:
            key = ev.get("code_text") or ev.get("code_key")
            entry = grouped.setdefault(key, {
                "receipt_section": "code",
                "code_text": ev.get("code_text", ""),
                "code_key": ev.get("code_key", ""),
                "decision": "ok",
                "reasons": [],
                "occurrences": [],
            })
            entry["occurrences"].append({
                "box_no": ev.get("box_no", ""), "manifest_id": ev.get("manifest_id"),
                "line_no": ev.get("line_no"),
                "batch": ev.get("resolved_batch") or ev.get("source_batch") or ev.get("batch_raw", ""),
                "state": ev.get("state"),
            })
            codes = {r["code"] for r in ev.get("reasons", [])}
            for r in ev.get("reasons", []):
                if r["code"] in CODE_RECHECK_REASONS and r not in entry["reasons"]:
                    entry["reasons"].append(r)
            if codes & CODE_RECHECK_REASONS:
                entry["decision"] = "recheck"
            elif any(r["code"] == "CODE_CONFIRMED_BINDING" for r in ev.get("reasons", [])):
                entry["decision"] = "confirmed"
        receipts = list(grouped.values())
        recheck = [e["code_text"] for e in receipts if e["decision"] == "recheck"]
        return receipts, sorted(set(recheck))

    def _build_ingest_receipt(
        self, *, manifest_id: str, scope: str, parsed: ParsedManifest,
        lines: list[dict[str, Any]], sign_receipts: list[dict[str, Any]],
        duplicates: int, active_conversion: dict[str, Any] | None,
    ) -> dict[str, Any]:
        receipt_no = new_no("RC")
        box_receipts = self._box_receipts(lines)
        code_receipts, codes_to_recheck = self._code_receipts(lines)
        continuable_boxes = sorted({
            b["box_no"] for b in box_receipts if b["decision"] == "continuable" and b["box_no"]
        })
        held_boxes = sorted({b["box_no"] for b in box_receipts if b["decision"] in ("held", "pending") and b["box_no"]})
        counts = self._counts(lines)
        return {
            "receipt_no": receipt_no,
            "回执编号": receipt_no,
            "kind": "manifest_ingest",
            "title": "清单迁移核验回执",
            "created_at": now_str(),
            "manifest_id": manifest_id,
            "shipment_id": scope,
            "conversion_id": (active_conversion or {}).get("conversion_id", ""),
            "adopted_edition": parsed.edition,
            "version_receipt": self._version_receipt(active_conversion, parsed),
            "box_receipts": box_receipts,
            "continuable_boxes": continuable_boxes,
            "continuable_box_receipts": [b for b in box_receipts if b["decision"] == "continuable"],
            "held_boxes": held_boxes,
            "code_receipts": code_receipts,
            "codes_to_recheck": codes_to_recheck,
            "code_recheck_receipts": [c for c in code_receipts if c["decision"] == "recheck"],
            "sign_receipts": sign_receipts,
            "summary": {**counts, "duplicate_signoffs": duplicates},
            "message": (
                f"采用文件版次 {parsed.edition}；可继续箱 {len(continuable_boxes)} 个；"
                f"需补核码 {len(codes_to_recheck)} 个；签领认录 {len(sign_receipts)} 条"
                + (f"，其中重提去重 {duplicates} 条" if duplicates else "")
            ),
        }

    def _build_sign_receipt(self, signoff: dict[str, Any], duplicate: bool) -> dict[str, Any]:
        receipt_no = new_no("RC")
        return {
            "receipt_no": receipt_no,
            "回执编号": receipt_no,
            "kind": "sign",
            "title": "签领认录回执",
            "created_at": now_str(),
            "shipment_id": signoff.get("shipment_id", ""),
            "manifest_id": signoff.get("origin_manifest_id", ""),
            "duplicate": duplicate,
            "version_receipt": {
                "receipt_section": "version",
                "title": "采用文件版次",
                "adopted_edition": signoff.get("edition", ""),
                "source_format": signoff.get("source_format", ""),
            },
            "sign_receipt": self._signoff_view(signoff),
            "box_receipts": [{
                "receipt_section": "box", "box_no": signoff.get("box_no", ""),
                "code_text": signoff.get("code_text", ""),
                "decision": "signed", "decision_label": "已签领",
                "duplicate": duplicate,
            }],
            "continuable_boxes": [],
            "held_boxes": [],
            "codes_to_recheck": [],
            "summary": {"signed": 1, "duplicate": 1 if duplicate else 0},
            "message": "同一签领只在发运端认一次" if duplicate else "签领已认录，签领时间按原清单保留",
        }

    def _build_conversion_receipt(self, cid: str, scope: str, from_edition: str,
                                  to_edition: str, switched_by: str, switched_at: str,
                                  lines: list[dict[str, Any]]) -> dict[str, Any]:
        receipt_no = new_no("RC")
        box_receipts = self._box_receipts(lines)
        code_receipts, codes_to_recheck = self._code_receipts(lines)
        continuable = sorted({b["box_no"] for b in box_receipts if b["decision"] == "continuable" and b["box_no"]})
        return {
            "receipt_no": receipt_no,
            "回执编号": receipt_no,
            "kind": "conversion",
            "title": "新格式切换版次回执",
            "created_at": switched_at,
            "conversion_id": cid,
            "shipment_id": scope,
            "adopted_edition": to_edition,
            "version_receipt": {
                "receipt_section": "version",
                "title": "采用的文件版次回执",
                "conversion_id": cid,
                "from_edition": from_edition,
                "adopted_edition": to_edition,
                "edition_label": edition_label(to_edition),
                "status": "已启用",
                "switched_by": switched_by,
                "switched_at": switched_at,
                "detail": "新格式切换完成；旧版清单仍可按原列名提交读取，核验规则并存",
            },
            "box_receipts": box_receipts,
            "continuable_boxes": continuable,
            "continuable_box_receipts": [b for b in box_receipts if b["decision"] == "continuable"],
            "held_boxes": sorted({b["box_no"] for b in box_receipts if b["decision"] in ("held", "pending") and b["box_no"]}),
            "code_receipts": code_receipts,
            "codes_to_recheck": codes_to_recheck,
            "code_recheck_receipts": [c for c in code_receipts if c["decision"] == "recheck"],
            "sign_receipts": [],
            "summary": self._counts(lines),
            "message": f"版次切换至 {to_edition}；能继续的箱 {len(continuable)} 个；需要补核的码 {len(codes_to_recheck)} 个",
        }

    def _build_rollback_receipt(self, conv: dict[str, Any], rollback_at: str,
                                rollback_by: str, reason: str, *, manifest_count: int,
                                line_count: int, signoff_count: int,
                                signoffs: list[dict[str, Any]]) -> dict[str, Any]:
        receipt_no = new_no("RC")
        return {
            "receipt_no": receipt_no,
            "回执编号": receipt_no,
            "kind": "rollback",
            "title": "转换撤回回执",
            "created_at": rollback_at,
            "conversion_id": conv["conversion_id"],
            "shipment_id": conv.get("shipment_id", ""),
            "version_receipt": {
                "receipt_section": "version",
                "title": "文件版次撤回回执",
                "conversion_id": conv["conversion_id"],
                "from_edition": conv.get("to_edition", EDITION_NEW),
                "adopted_edition": conv.get("from_edition", EDITION_OLD),
                "status": "已撤回",
                "rollback_by": rollback_by,
                "rollback_at": rollback_at,
                "reason": reason,
                "detail": "撤回转换不删除清单、核验行与签领台账；已办签领记录继续有效",
            },
            "preserved_records": {
                "manifests": manifest_count, "lines": line_count, "signoffs": signoff_count,
            },
            "sign_receipts": [
                {"signoff_id": s["signoff_id"], "box_no": s["box_no"], "code_text": s["code_text"],
                 "signer": s["signer"], "sign_time": s["sign_time"], "still_valid": True}
                for s in signoffs
            ],
            "box_receipts": [], "continuable_boxes": [], "held_boxes": [],
            "code_receipts": [], "codes_to_recheck": [],
            "summary": {"preserved_manifests": manifest_count, "preserved_lines": line_count,
                        "preserved_signoffs": signoff_count},
            "message": f"转换已撤回，保留 {signoff_count} 条已办签领、{manifest_count} 份清单、{line_count} 行核验记录",
        }

    # ------------------------------------------------------------------
    # 辅助视图
    # ------------------------------------------------------------------
    @staticmethod
    def _counts(lines: list[dict[str, Any]]) -> dict[str, int]:
        return {
            "total": len(lines),
            "signed": sum(1 for e in lines if e.get("state") == "signed"),
            "continuable": sum(1 for e in lines if e.get("state") == "continuable"),
            "pending": sum(1 for e in lines if e.get("state") == "pending"),
            "held": sum(1 for e in lines if e.get("state") == "held"),
            "boxes": len({e.get("box_no") for e in lines if e.get("box_no")}),
            "recheck_codes": len({e.get("code_text") for e in lines
                                  if {r["code"] for r in e.get("reasons", [])} & CODE_RECHECK_REASONS}),
        }

    @staticmethod
    def _line_view(ev: dict[str, Any]) -> dict[str, Any]:
        return {
            "line_id": ev.get("line_id"),
            "line_no": ev.get("line_no"),
            "manifest_id": ev.get("manifest_id"),
            "shipment_id": ev.get("shipment_id", ""),
            "box_no": ev.get("box_no", ""),
            "code_text": ev.get("code_text", ""),
            "code_key": ev.get("code_key", ""),
            "code": ev.get("code_text", ""),
            "goods_name": ev.get("goods_name", ""),
            "batch_raw": ev.get("batch_raw", ""),
            "source_batch": ev.get("source_batch", ""),
            "resolved_batch": ev.get("resolved_batch", ""),
            "report_ref": ev.get("report_ref", ""),
            "signer": ev.get("signer", ""),
            "sign_time": ev.get("sign_time", ""),
            "qty": ev.get("qty", ""),
            "vehicle": ev.get("vehicle", ""),
            "signed": bool(ev.get("signed")),
            "signoff_id": ev.get("signoff_id"),
            "format": ev.get("format", ""),
            "edition": ev.get("edition", ""),
            "state": ev.get("state", "pending"),
            "state_label": ev.get("state_label", STATE_LABELS["pending"]),
            "box_held": bool(ev.get("box_held")),
            "resolution": ev.get("resolution", "none"),
            "checks": ev.get("checks", {}),
            "reasons": ev.get("reasons", []),
            "hold_reasons": [r["code"] for r in ev.get("reasons", []) if r.get("blocking")],
            "raw_row": ev.get("raw_row", {}),
        }

    @staticmethod
    def _signoff_view(s: dict[str, Any]) -> dict[str, Any]:
        return {
            "signoff_id": s["signoff_id"],
            "dedup_key": s.get("dedup_key", ""),
            "shipment_id": s.get("shipment_id", ""),
            "manifest_id": s.get("manifest_id", ""),
            "origin_manifest_id": s.get("origin_manifest_id", s.get("manifest_id", "")),
            "line_id": s.get("line_id"),
            "box_no": s.get("box_no", ""),
            "code_text": s.get("code_text", ""),
            "goods_name": s.get("goods_name", ""),
            "signer": s.get("signer", ""),
            "sign_time": s.get("sign_time", ""),
            "received_at": s.get("received_at", ""),
            "source_format": s.get("source_format", ""),
            "edition": s.get("edition", ""),
            "resubmit_count": s.get("resubmit_count", 0),
            "resubmissions": s.get("resubmissions", []),
            "status": s.get("status", "已认领"),
        }

    def _sign_receipt_view(self, signoff: dict[str, Any], duplicate: bool) -> dict[str, Any]:
        return {
            "signoff_id": signoff["signoff_id"],
            "dedup_key": signoff.get("dedup_key", ""),
            "box_no": signoff.get("box_no", ""),
            "code_text": signoff.get("code_text", ""),
            "signer": signoff.get("signer", ""),
            "sign_time": signoff.get("sign_time", ""),
            "origin_manifest_id": signoff.get("origin_manifest_id", ""),
            "format": signoff.get("source_format", ""),
            "edition": signoff.get("edition", ""),
            "duplicate": duplicate,
            "resubmit_count": signoff.get("resubmit_count", 0),
        }

    # ------------------------------------------------------------------
    # 载荷内联登记
    # ------------------------------------------------------------------
    def _register_embedded_boxes(self, scope: str, meta: dict[str, Any]) -> None:
        boxes = meta.get("actual_boxes") or meta.get("boxes") or meta.get("box_list") or []
        if isinstance(boxes, dict):
            boxes = list(boxes.values())
        for raw in boxes:
            if not isinstance(raw, dict):
                continue
            shipment_id = str(raw.get("shipment_id") or raw.get("发运批次") or scope or "").strip()
            box_no = str(raw.get("box_no") or raw.get("实际发运箱") or raw.get("箱号") or "").strip()
            if not box_no:
                continue
            self.db.upsert_box({
                "shipment_id": shipment_id,
                "box_key": code_key(box_no),
                "box_no": box_no,
                "code_text": str(raw.get("code_text") or raw.get("code") or raw.get("溯源码") or ""),
                "code_key": code_key(raw.get("code_text") or raw.get("code") or raw.get("溯源码") or ""),
                "report_ref": str(raw.get("report_ref") or raw.get("关联检测报告") or raw.get("检测报告") or ""),
                "batch_ref": str(raw.get("batch_ref") or raw.get("关联仓储批次") or raw.get("批次") or ""),
                "source": str(raw.get("source") or "实际发运箱单"),
                "updated_at": now_str(),
            })

    def _register_embedded_confirmations(self, meta: dict[str, Any], at: str) -> None:
        confs = meta.get("confirmations") or meta.get("code_confirmations") or meta.get("旧码确认") or []
        if isinstance(confs, dict):
            confs = list(confs.values())
        for raw in confs:
            if not isinstance(raw, dict):
                continue
            code_text = str(raw.get("code_text") or raw.get("code") or raw.get("旧码") or raw.get("溯源码") or "").strip()
            if not code_text:
                continue
            self.add_confirmation({
                "code_text": code_text,
                "goods_name": str(raw.get("goods_name") or raw.get("货物名称") or raw.get("药材名称") or "特定货物"),
                "batch_ref": str(raw.get("batch_ref") or raw.get("batch") or raw.get("仓储批次") or raw.get("批次") or ""),
                "trace_code": str(raw.get("trace_code") or raw.get("trace_code_id") or ""),
                "report_ref": str(raw.get("report_ref") or raw.get("report") or ""),
                "confirmed_by": str(raw.get("confirmed_by") or raw.get("确认人") or "库管-陈大伟"),
                "confirmed_at": str(raw.get("confirmed_at") or at),
                "note": str(raw.get("note") or "提交清单时附带的旧码确认"),
            })

    def add_confirmation(self, data: dict[str, Any]) -> dict[str, Any]:
        code_text = str(data.get("code_text") or data.get("code") or data.get("旧码文本") or "").strip()
        if not code_text:
            raise ValueError("确认旧码必须提供 code_text")
        rec = {
            "code_key": code_key(code_text),
            "code_text": code_text,
            "goods_name": str(data.get("goods_name") or data.get("货物名称") or data.get("药材名称") or "特定货物"),
            "batch_ref": str(data.get("batch_ref") or data.get("batch") or data.get("仓储批次") or ""),
            "trace_code": str(data.get("trace_code") or data.get("trace_code_id") or ""),
            "report_ref": str(data.get("report_ref") or data.get("report") or ""),
            "confirmed_by": str(data.get("confirmed_by") or data.get("确认人") or "库管-陈大伟"),
            "confirmed_at": normalize_datetime(data.get("confirmed_at") or "") or now_str(),
            "note": str(data.get("note") or ""),
            "created_at": now_str(),
        }
        self.db.upsert_confirmation(rec)
        return {"ok": True, "confirmation": rec, "message": f"旧码 {code_text} 已确认对应 {rec['goods_name']}"}

    def register_boxes(self, shipment_id: str, boxes: list[dict[str, Any]]) -> dict[str, Any]:
        count = 0
        for raw in boxes:
            if not isinstance(raw, dict):
                continue
            box_no = str(raw.get("box_no") or raw.get("实际发运箱") or raw.get("箱号") or "").strip()
            if not box_no:
                continue
            self.db.upsert_box({
                "shipment_id": shipment_id or "",
                "box_key": code_key(box_no),
                "box_no": box_no,
                "code_text": str(raw.get("code_text") or raw.get("code") or raw.get("溯源码") or ""),
                "code_key": code_key(raw.get("code_text") or raw.get("code") or raw.get("溯源码") or ""),
                "report_ref": str(raw.get("report_ref") or raw.get("关联检测报告") or raw.get("检测报告") or ""),
                "batch_ref": str(raw.get("batch_ref") or raw.get("关联仓储批次") or raw.get("批次") or ""),
                "source": str(raw.get("source") or "实际发运箱单"),
                "updated_at": now_str(),
            })
            count += 1
        return {"ok": True, "shipment_id": shipment_id, "registered": count,
                "boxes": self.db.list_boxes(shipment_id or None)}

    # ------------------------------------------------------------------
    # 状态快照（前端/排查用）
    # ------------------------------------------------------------------
    def state_snapshot(self) -> dict[str, Any]:
        manifests = self.db.list_manifests()
        conversions = self.db.list_conversions()
        sheets = self.db.list_sheets()
        signoffs = self.db.list_signoffs()
        return {
            "ok": True,
            "formats": {
                "old": {"edition": EDITION_OLD, "label": edition_label(EDITION_OLD),
                        "version_fields": ["清单版本", "格式版本", "version"],
                        "columns": ["旧溯源码", "箱号", "批次号", "签领人", "签领时间"]},
                "new": {"edition": EDITION_NEW, "label": edition_label(EDITION_NEW),
                        "version_fields": ["文件版次", "schema_version", "version"],
                        "columns": ["溯源码", "实际发运箱", "关联检测报告", "关联仓储批次"]},
            },
            "counts": {
                "manifests": len(manifests),
                "lines": self.db.count("mv_lines"),
                "signoffs": len(signoffs),
                "conversions": len(conversions),
                "receipts": self.db.count("mv_receipts"),
                "sheets": len(sheets),
                "confirmations": self.db.count("mv_code_confirmations"),
                "boxes": self.db.count("mv_shipment_boxes"),
            },
            "manifests": [
                {"manifest_id": m["manifest_id"], "shipment_id": m["shipment_id"],
                 "format": m["source_format"], "edition": m["edition"],
                 "submitted_by": m["submitted_by"], "submitted_at": m["submitted_at"],
                 "status": m["status"], "receipt_no": m["receipt_no"]}
                for m in manifests
            ],
            "conversions": conversions,
            "sheets": sheets,
            "signoffs": [self._signoff_view(s) for s in signoffs],
        }


def _json_safe(payload: Any) -> bool:
    try:
        import json

        json.dumps(payload, ensure_ascii=False, default=str)
        return True
    except (TypeError, ValueError):
        return False


migration_service = MigrationService()

# 首次导入时播种与任务叙述一致的示例场景；测试隔离库或 MIGRATION_SEED=0 可关闭。
if os.environ.get("MIGRATION_SEED", "1") != "0":
    try:
        from app.migration.demo import seed_demo

        seed_demo(migration_service)
    except Exception:  # noqa: BLE001 - 示例播种失败不应阻止应用启动与接口使用
        import logging

        logging.getLogger("app.migration").exception("迁移示例场景播种失败")
