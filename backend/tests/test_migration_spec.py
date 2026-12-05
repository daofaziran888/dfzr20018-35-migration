"""溯源版本核验单 / 旧清单迁移格式交换的验收测试。

逐条对应需求叙述：

1. 旧清单按原列名读取，缺来源字段标待核，不猜仓储批次；
2. 两条旧码文本被不同批次复用，第一条已确认特定货物，其余补核；
3. 新格式同时核对码 / 实际发运箱 / 检测报告，对不上留箱核对；
4. 已送到的货保有原清单内容和签领时间；
5. 同一签领据旧、新两种文件重提，发运端只认一次；
6. 撤回转换不抹掉已办记录；
7. 切换与旧单相遇时，采用版次、能继续的箱、待补核的码各有回执；
8. 现有 18 模块接口与路由顺序修复不被破坏。
"""
from __future__ import annotations

import json

import pytest

OLD_CSV_HEADER = "序号,旧溯源码,箱号,药材名称,批次号,承运车辆,签领人,签领时间,数量"


def old_csv(rows: list[list[str]]) -> str:
    lines = [OLD_CSV_HEADER]
    for row in rows:
        lines.append(",".join(row))
    return "\n".join(lines) + "\n"


def post_json(client, path, payload):
    return client.post(path, json=payload)


def ingest_csv(client, csv_text, *, path="/api/migration/manifests", params=None):
    return client.post(
        path, content=csv_text.encode("utf-8"),
        headers={"Content-Type": "text/csv; charset=utf-8"}, params=params or {},
    )


# ---------------------------------------------------------------------------
# 1. 旧清单原列名读取 + 缺来源字段待核 + 不猜批次
# ---------------------------------------------------------------------------
def test_old_csv_read_by_original_columns_missing_source_pending(client):
    csv_text = old_csv([
        ["1", "OLD-A-1", "BOX-A1", "党参片", "WARE-001", "甘E·D1", "马建国", "2026-12-05 09:00:00", "10"],
        ["2", "OLD-A-2", "BOX-A2", "", "", "甘E·D1", "", "", "5"],
    ])
    resp = ingest_csv(client, csv_text, params={"shipment_id": "S-OLD-1"})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["ok"] is True
    assert body["format"] == "old"
    assert body["edition"] == "OLD-V1"
    assert body["adopted_edition"] == "OLD-V1"
    assert body["adoption"] == "legacy_columns_readable"

    by_box = {line["box_no"]: line for line in body["lines"]}
    good = by_box["BOX-A1"]
    assert good["resolved_batch"] == "WARE-001"
    assert good["sign_time"] == "2026-12-05 09:00:00"
    assert good["signed"] is True

    missing = by_box["BOX-A2"]
    reason_codes = [r["code"] for r in missing["reasons"]]
    assert "MISSING_SOURCE_BATCH" in reason_codes
    assert missing["state"] == "pending"
    # 关键红线：缺来源字段时绝不回填/猜测仓储批次。
    assert missing["resolved_batch"] == ""
    assert missing["source_batch"] == ""
    # 原始列内容保留。
    assert missing["raw_row"]["旧溯源码"] == "OLD-A-2"
    assert missing["raw_row"]["批次号"] == ""

    receipt = body["receipt"]
    assert receipt["version_receipt"]["adopted_edition"] == "OLD-V1"
    assert "原列名" in receipt["version_receipt"]["adoption_detail"]
    # 回执三段齐全。
    assert "box_receipts" in receipt and "code_receipts" in receipt
    assert receipt["receipt_no"] and client.get(f"/api/migration/receipts/{receipt['receipt_no']}").status_code == 200


def test_old_json_with_version_field_v1_and_alias_path(client):
    payload = {
        "清单版本": "V1",
        "shipment_id": "S-OLD-2",
        "rows": [
            {"旧溯源码": "OLD-B-1", "箱号": "BOX-B1", "药材名称": "黄芪段",
             "批次号": "WARE-002", "签领人": "李队", "签领时间": "2026-12-05 10:00", "数量": "8"},
        ],
    }
    resp = post_json(client, "/api/manifests/ingest", payload)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["format"] == "old"
    assert body["edition_raw"] == "V1"
    assert body["version_field"] == "清单版本"
    assert body["lines"][0]["resolved_batch"] == "WARE-002"
    # 时间格式归一但不丢原始文本。
    assert body["lines"][0]["sign_time"] == "2026-12-05 10:00:00"
    assert body["lines"][0]["raw_row"]["签领时间"] == "2026-12-05 10:00"


# ---------------------------------------------------------------------------
# 2. 旧码文本跨批次复用：第一条已确认特定货物，其余补核
# ---------------------------------------------------------------------------
def test_reused_old_code_first_confirmed_others_recheck(client):
    payload = {
        "清单版本": "V1",
        "shipment_id": "S-DUP-1",
        "confirmations": [
            {"code_text": "DUP-CODE-77", "goods_name": "党参片", "batch_ref": "WARE-001",
             "trace_code": "TRACE-DS-2026-001", "report_ref": "QUAL-001",
             "confirmed_by": "库管-陈大伟", "confirmed_at": "2026-12-04 16:20:00",
             "note": "复用码第一条已确认为党参片特定货物"},
        ],
        "rows": [
            {"旧溯源码": "DUP-CODE-77", "箱号": "BOX-DUP-1", "药材名称": "党参片",
             "批次号": "WARE-001", "签领人": "马建国", "签领时间": "2026-12-05 09:15:00"},
            {"旧溯源码": "DUP-CODE-77", "箱号": "BOX-DUP-2", "药材名称": "黄芪段",
             "批次号": "WARE-002"},
        ],
    }
    resp = post_json(client, "/api/migration/manifests", payload)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    by_box = {line["box_no"]: line for line in body["lines"]}

    first = by_box["BOX-DUP-1"]
    first_codes = [r["code"] for r in first["reasons"]]
    assert "CODE_CONFIRMED_BINDING" in first_codes
    assert "CODE_REUSED_CROSS_BATCH" not in first_codes
    assert first["resolution"] == "confirmation"
    assert first["state"] == "signed"
    assert first["resolved_batch"] == "WARE-001"

    second = by_box["BOX-DUP-2"]
    second_codes = [r["code"] for r in second["reasons"]]
    assert "CODE_REUSED_CROSS_BATCH" in second_codes
    assert second["state"] == "held"
    assert second["box_held"] is True

    assert "DUP-CODE-77" in body["codes_to_recheck"]
    assert "BOX-DUP-2" in body["receipt"]["held_boxes"]
    code_receipt = next(c for c in body["receipt"]["code_receipts"] if c["code_text"] == "DUP-CODE-77")
    assert code_receipt["decision"] == "recheck"
    assert len(code_receipt["occurrences"]) == 2

    sheet = client.get("/api/migration/verification-sheet", params={"shipment_id": "S-DUP-1"}).json()
    assert sheet["summary"]["recheck_code_count"] >= 1
    recheck = next(c for c in sheet["code_items"] if c["code_text"] == "DUP-CODE-77")
    batches = {o["batch"] for o in recheck["occurrences"]}
    assert batches == {"WARE-001", "WARE-002"}


def test_confirmation_endpoint_then_ingest_separately(client):
    resp = post_json(client, "/api/migration/code-confirmations", {
        "code_text": "STANDALONE-DUP", "goods_name": "黄芪段", "batch_ref": "WARE-002",
        "confirmed_by": "库管-陈大伟",
    })
    assert resp.status_code == 200 and resp.json()["ok"]
    assert client.get("/api/migration/code-confirmations").json()["total"] == 1

    payload = {"shipment_id": "S-DUP-2", "rows": [
        {"旧溯源码": "STANDALONE-DUP", "箱号": "BX-1", "批次号": "WARE-002"},
        {"旧溯源码": "STANDALONE-DUP", "箱号": "BX-2", "批次号": "WARE-001"},
    ]}
    body = post_json(client, "/api/migration/manifests", payload).json()
    by_box = {l["box_no"]: l for l in body["lines"]}
    assert "CODE_CONFIRMED_BINDING" in [r["code"] for r in by_box["BX-1"]["reasons"]]
    assert "CODE_REUSED_CROSS_BATCH" in [r["code"] for r in by_box["BX-2"]["reasons"]]


# ---------------------------------------------------------------------------
# 3. 新格式三方核对：码 / 实际发运箱 / 检测报告
# ---------------------------------------------------------------------------
def test_new_format_triple_check_mismatches_hold_boxes(client):
    # 独立的实际发运箱单：BOX-M1 实装黄芪码/报告。
    reg = post_json(client, "/api/migration/shipments/S-TRIPLE/boxes", {"boxes": [
        {"box_no": "BOX-M1", "code_text": "TRACE-HQ-2026-002", "report_ref": "QUAL-002", "batch_ref": "WARE-002"},
    ]})
    assert reg.status_code == 200, reg.text

    payload = {
        "文件版次": "V2.0",
        "shipment_id": "S-TRIPLE",
        "rows": [
            {"溯源码": "TRACE-DS-2026-001", "实际发运箱": "BOX-OK", "关联检测报告": "QUAL-001", "关联仓储批次": "WARE-001"},
            {"溯源码": "TRACE-DS-2026-001", "实际发运箱": "BOX-M1", "关联检测报告": "QUAL-001", "关联仓储批次": "WARE-001"},
            {"溯源码": "TRACE-HQ-2026-002", "实际发运箱": "BOX-R1", "关联检测报告": "QUAL-001", "关联仓储批次": "WARE-002"},
        ],
    }
    resp = post_json(client, "/api/migration/trace-version/manifests", payload)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["format"] == "new"
    assert body["edition"] == "NEW-V2"

    by_box = {l["box_no"]: l for l in body["lines"]}
    ok = by_box["BOX-OK"]
    assert ok["state"] == "continuable"
    assert ok["checks"]["code"] == "ok"
    assert ok["checks"]["report"] == "ok"

    box_mismatch = by_box["BOX-M1"]
    codes = [r["code"] for r in box_mismatch["reasons"]]
    assert "BOX_CODE_MISMATCH" in codes
    assert box_mismatch["state"] == "held"

    report_mismatch = by_box["BOX-R1"]
    codes = [r["code"] for r in report_mismatch["reasons"]]
    assert "CODE_REPORT_MISMATCH" in codes
    assert report_mismatch["state"] == "held"

    assert body["continuable_boxes"] == ["BOX-OK"]
    assert set(body["receipt"]["held_boxes"]) == {"BOX-M1", "BOX-R1"}
    assert "TRACE-HQ-2026-002" in body["codes_to_recheck"]


def test_new_format_pending_chain_code_and_report(client):
    payload = {"schema_version": "2.0", "shipment_id": "S-TRIPLE2", "rows": [
        {"溯源码": "TRACE-DG-2026-003", "实际发运箱": "BOX-DG",
         "关联检测报告": "QUAL-001", "关联仓储批次": "WARE-003"},
    ]}
    body = post_json(client, "/api/migration/manifests", payload).json()
    line = body["lines"][0]
    codes = [r["code"] for r in line["reasons"]]
    assert "CODE_NOT_ACTIVE" in codes
    assert "CODE_REPORT_MISMATCH" in codes
    assert "BATCH_NOT_CONFIRMED" in codes
    assert line["state"] == "held"


# ---------------------------------------------------------------------------
# 4 + 5. 原内容/签领时间保留；旧新重提只认一次
# ---------------------------------------------------------------------------
def test_signed_goods_preserve_original_content_and_time(client):
    csv_text = old_csv([
        ["1", "KEEP-CODE-1", "BOX-KEEP-1", "党参片", "WARE-001", "甘E·D9", "王师傅", "2026/12/05 08:45", "12"],
    ])
    resp = ingest_csv(client, csv_text, params={"shipment_id": "S-KEEP"})
    assert resp.status_code == 200
    line = resp.json()["lines"][0]
    assert line["raw_row"]["签领时间"] == "2026/12/05 08:45"
    assert line["sign_time"] == "2026-12-05 08:45:00"

    sheet = client.get("/api/trace-verification/sheet", params={"shipment_id": "S-KEEP"}).json()
    assert sheet["summary"]["signed_count"] == 1
    signed = sheet["signed"][0]
    assert signed["signer"] == "王师傅"
    assert signed["sign_time"] == "2026-12-05 08:45:00"
    assert signed["original_row"]["旧溯源码"] == "KEEP-CODE-1"
    assert signed["preserved_original"] is True
    assert signed["origin_manifest_id"] == resp.json()["manifest_id"]


def test_same_signoff_resubmitted_old_and_new_counted_once(client):
    old_payload = {
        "清单版本": "V1", "shipment_id": "S-DEDUP",
        "confirmations": [{"code_text": "SAME-CODE", "goods_name": "党参片", "batch_ref": "WARE-001"}],
        "rows": [
            {"旧溯源码": "SAME-CODE", "箱号": "BOX-SAME", "批次号": "WARE-001",
             "签领人": "马建国", "签领时间": "2026-12-05 09:12:00", "签领凭据号": "SIGN-SAME-1"},
        ],
    }
    first = post_json(client, "/api/migration/manifests", old_payload).json()
    assert first["counts"]["signed"] == 1
    mid_old = first["manifest_id"]

    new_payload = {
        "文件版次": "V2.0", "shipment_id": "S-DEDUP",
        "rows": [
            {"溯源码": "SAME-CODE", "实际发运箱": "BOX-SAME", "关联仓储批次": "WARE-001",
             "签领人": "马建国", "签领时间": "2026-12-05 09:12:00", "签领凭据号": "SIGN-SAME-1"},
        ],
    }
    second = post_json(client, "/api/migration/manifests", new_payload).json()
    assert second["ok"] is True
    assert second["duplicate_signoffs"] == 1
    dup_sign = second["receipt"]["sign_receipts"][0]
    assert dup_sign["duplicate"] is True
    assert dup_sign["origin_manifest_id"] == mid_old

    signoffs = client.get("/api/migration/state").json()["signoffs"]
    scope = [s for s in signoffs if s["shipment_id"] == "S-DEDUP"]
    assert len(scope) == 1
    assert scope[0]["resubmit_count"] == 1
    assert scope[0]["origin_manifest_id"] == mid_old
    assert len(scope[0]["resubmissions"]) == 1

    sheet = client.get("/api/migration/verification-sheet", params={"shipment_id": "S-DEDUP"}).json()
    assert sheet["summary"]["signed_count"] == 1
    assert sheet["summary"]["duplicate_signoff_count"] == 1
    assert sheet["summary"]["manifest_count"] == 2


def test_sign_endpoint_idempotent_across_calls(client):
    body = {"shipment_id": "S-SIGN", "box_no": "BOX-S", "code_text": "C-S",
            "signer": "赵队", "sign_time": "2026-12-05 11:00:00"}
    r1 = post_json(client, "/api/migration/sign", body)
    assert r1.status_code == 200 and r1.json()["duplicate"] is False
    r2 = post_json(client, "/api/migration/signoffs", body)
    assert r2.status_code == 200 and r2.json()["duplicate"] is True
    assert r2.json()["signoff"]["sign_time"] == "2026-12-05 11:00:00"
    state = client.get("/api/migration/state").json()
    assert len([s for s in state["signoffs"] if s["shipment_id"] == "S-SIGN"]) == 1

    bad = post_json(client, "/api/migration/sign", {"shipment_id": "S-SIGN"})
    assert bad.status_code == 400


# ---------------------------------------------------------------------------
# 6 + 7. 切换回执三段；撤回转换不抹记录；切换与旧单相遇
# ---------------------------------------------------------------------------
def test_conversion_receipt_sections_and_rollback_preserves_records(client):
    conv = post_json(client, "/api/migration/conversions", {
        "shipment_id": "S-ROLL", "to_edition": "V2", "switched_by": "库管-陈大伟",
    })
    assert conv.status_code == 200, conv.text
    conv_body = conv.json()
    cid = conv_body["conversion"]["conversion_id"]
    assert conv_body["conversion"]["status"] == "已启用"
    vr = conv_body["receipt"]["version_receipt"]
    assert vr["adopted_edition"] == "NEW-V2"
    assert vr["conversion_id"] == cid
    assert {"continuable_boxes", "codes_to_recheck", "box_receipts", "code_receipts"} <= set(conv_body["receipt"])

    # 切换后旧单到达：回执必须确认采用的旧版次并挂上当前切换单。
    old = post_json(client, "/api/migration/manifests", {
        "清单版本": "V1", "shipment_id": "S-ROLL",
        "confirmations": [{"code_text": "ROLL-OK", "goods_name": "党参片", "batch_ref": "WARE-001"}],
        "rows": [
            {"旧溯源码": "ROLL-OK", "箱号": "BOX-ROLL-1", "批次号": "WARE-001",
             "签领人": "马建国", "签领时间": "2026-12-05 09:00:00"},
            {"旧溯源码": "ROLL-MISS", "箱号": "BOX-ROLL-2"},
        ],
    }).json()
    assert old["conversion_id"] == cid
    assert old["current_edition"] == "NEW-V2"
    assert old["receipt"]["version_receipt"]["adopted_edition"] == "OLD-V1"
    assert "BOX-ROLL-1" in old["continuable_boxes"] or any(
        b["box_no"] == "BOX-ROLL-1" and b["decision"] == "signed" for b in old["receipt"]["box_receipts"])
    assert "ROLL-MISS" in old["codes_to_recheck"]

    # 撤回转换。
    rb = client.post(f"/api/migration/conversions/{cid}/rollback", json={"rolled_back_by": "库管-陈大伟", "reason": "回退演练"})
    assert rb.status_code == 200, rb.text
    rb_body = rb.json()
    assert rb_body["conversion"]["status"] == "已撤回"
    assert rb_body["preserved"]["manifests"] >= 1
    assert rb_body["preserved"]["signoffs"] >= 1
    assert rb_body["receipt"]["preserved_records"]["signoffs"] >= 1

    # 已办记录与清单仍然可读、核验单仍认实际签领。
    assert client.get(f"/api/migration/manifests/{old['manifest_id']}").status_code == 200
    sheet = client.get("/api/migration/verification-sheet", params={"shipment_id": "S-ROLL"}).json()
    assert sheet["summary"]["signed_count"] == 1
    assert sheet["conversion"]["status"] == "已撤回"

    # 重复撤回幂等。
    rb2 = client.post(f"/api/migration/rollback/{cid}", json={})
    assert rb2.status_code == 200 and rb2.json()["already_rolled_back"] is True

    # 撤回后新到旧单不再挂生效切换单，平台版次回到旧基线。
    after = post_json(client, "/api/migration/manifests", {
        "清单版本": "V1", "shipment_id": "S-ROLL",
        "rows": [{"旧溯源码": "ROLL-LATE", "箱号": "BOX-LATE", "批次号": "WARE-001"}],
    }).json()
    assert after["conversion_id"] is None
    assert after["current_edition"] == "OLD-V1"

    missing = client.post("/api/migration/conversions/NO-SUCH-CV/rollback", json={})
    assert missing.status_code == 404


# ---------------------------------------------------------------------------
# 8. 核验单持久化与回执查询
# ---------------------------------------------------------------------------
def test_sheet_persistence_and_receipt_query(client):
    body = post_json(client, "/api/migration/verification-sheet", {"shipment_id": "S-SHEET"}).json()
    assert body["sheet_no"].startswith("TVV-")
    assert body["title"] == "溯源版本核验单"
    assert "summary" in body and "signed" in body and "pending" in body

    listed = client.get("/api/migration/sheets", params={"shipment_id": "S-SHEET"}).json()
    assert any(s["sheet_no"] == body["sheet_no"] for s in listed["items"])
    got = client.get(f"/api/migration/sheets/{body['sheet_no']}")
    assert got.status_code == 200 and got.json()["sheet_no"] == body["sheet_no"]
    assert client.get("/api/migration/sheets/NOPE").status_code == 404


def test_multipart_file_upload(client):
    csv_text = old_csv([["1", "UP-CODE", "BOX-UP", "党参片", "WARE-001", "车", "马", "2026-12-05 09:00:00", "1"]])
    resp = client.post(
        "/api/migration/manifests",
        files={"file": ("old.csv", csv_text.encode("utf-8"), "text/csv")},
        data={"shipment_id": "S-UP"},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["shipment_id"] == "S-UP"
    assert body["lines"][0]["box_no"] == "BOX-UP"


# ---------------------------------------------------------------------------
# 9. 演示场景端到端（与任务叙述同构）
# ---------------------------------------------------------------------------
def test_seeded_demo_scenario_matches_narrative(client):
    from app.migration.demo import seed_demo
    from app.migration.service import migration_service

    migration_service.db.reset()
    seed_demo(migration_service)

    sheet = migration_service.get_sheet("TVV-DEMO-20261205-01")
    assert sheet is not None
    summary = sheet["summary"]
    # 三条唯一签领（OLD-CODE-DS-01 的旧+新重提只认一次）。
    assert summary["signed_count"] == 3
    assert summary["duplicate_signoff_count"] == 1
    # 两条被不同批次复用的旧码文本都进入补核；缺来源行同样待核。
    assert "OLD-CODE-DUP-77" in sheet["codes_to_recheck"]
    assert "OLD-CODE-DUP-88" in sheet["codes_to_recheck"]
    assert "OLD-CODE-MISS-04" in sheet["codes_to_recheck"]
    dup88 = next(c for c in sheet["code_items"] if c["code_text"] == "OLD-CODE-DUP-88")
    assert {o["batch"] for o in dup88["occurrences"]} == {"WARE-002", "WARE-003"}
    assert "BOX-HQ-02" in sheet["held_boxes"]
    assert "BOX-HQ-03" in sheet["held_boxes"]
    assert "BOX-DG-03" in sheet["held_boxes"]
    assert "BOX-HQ-12" in sheet["held_boxes"]
    assert "BOX-DG-21" in sheet["held_boxes"]
    assert set(sheet["continuable_boxes"]) == {"BOX-DS-10", "BOX-HQ-11"}

    dup_sign = next(s for s in sheet["actual_signoffs"] if s["box_no"] == "BOX-DS-01")
    assert dup_sign["resubmit_count"] == 1
    assert dup_sign["sign_time"] == "2026-12-05 09:12:00"
    # 第一条复用码确认行仍绑定 WARE-001 党参片。
    lines = migration_service.db.list_lines(shipment_id="SHIP-MIG-20261205")
    box_ds02 = next(l for l in lines if l["box_no"] == "BOX-DS-02")
    assert "CODE_CONFIRMED_BINDING" in [r["code"] for r in box_ds02["reasons"]]
    assert box_ds02["resolved_batch"] == "WARE-001"

    # 撤回演示转换后签领不丢。
    rb = migration_service.rollback_conversion("CV-DEMO-20261205-01", {"rolled_back_by": "验收"})
    assert rb["preserved"]["signoffs"] == 3
    assert migration_service.db.get_signoff(dup_sign["signoff_id"]) is not None


# ---------------------------------------------------------------------------
# 10. 既有平台接口与路由顺序修复
# ---------------------------------------------------------------------------
def test_existing_platform_routes_still_work(client):
    health = client.get("/api/health")
    assert health.status_code == 200
    assert health.json()["modules"] == 18

    chains = client.get("/api/chains/check")
    assert chains.status_code == 200, chains.text
    assert chains.json()["_summary"]["all_valid"] is True

    refs = client.get("/api/refs/trace_code")
    assert refs.status_code == 200, refs.text
    assert refs.json()["module"] == "trace_code"

    listing = client.get("/api/trace_code", params={"size": 5})
    assert listing.status_code == 200
    assert listing.json()["total"] == 3

    one = client.get("/api/trace_code/1")
    assert one.status_code == 200 and one.json()["溯源码号"] == "TRACE-DS-2026-001"

    assert client.get("/api/unknown_module").status_code == 404
