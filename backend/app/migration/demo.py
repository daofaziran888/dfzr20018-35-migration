"""开箱即用的迁移核验示例场景（与任务叙述一致）。

范围发运单：``SHIP-MIG-20261205``（2026-12-05 新格式切换与旧单提交相遇）。

故事线：

1. 库管陈大伟先把出库发运切换到新格式版次 ``NEW-V2``（转换单 CV-DEMO-01，
   状态「已启用」，可随时撤回且不影响已办签领）；
2. 陇西药运车队马建国持旧格式清单 ``MF-DEMO-OLD-01``（版本字段「清单版本」=V1，
   全部使用旧列名）准备签领，其中：
   - ``OLD-CODE-DS-01`` / ``OLD-CODE-DS-05`` 等首批发运货已签领，原列内容与
     签领时间原样保留；
   - 旧码文本 ``OLD-CODE-DUP-77`` 被 WARE-001（党参片）与 WARE-002（黄芪段）
     两个不同批次复用；第一条（WARE-001，BOX-DS-02）已由库管确认为党参片
     特定货物（确认登记），第二条（WARE-002，BOX-HQ-02）无法绑定 → 进补核；
   - 第二条复用旧码文本 ``OLD-CODE-DUP-88`` 同时出现在 WARE-002（BOX-HQ-03）
     与 WARE-003（BOX-DG-03），两条出现均无确认 → 整码需要补核、两箱留待核对；
   - ``OLD-CODE-MISS-04`` 一行缺少来源批次字段 → 标待核，不猜仓储批次；
3. 库管按新格式提交 ``MF-DEMO-NEW-02``（「文件版次」=V2.0，新列名），
   码/箱/报告三方核对：两行一致可继续；``BOX-HQ-12`` 码箱不符、
   ``BOX-DG-21`` 码报告/批次链不符，两箱留待核对；
4. 同一签领（BOX-DS-01 + OLD-CODE-DS-01 + 马建国 + 09:12:00）又以新格式文件
   ``MF-DEMO-RESUB-03`` 重提 → 发运端台账去重，只认一次，重提记录挂在原签领上；
5. 生成 ``TVV-DEMO`` 溯源版本核验单，汇总实际签领与仍待核的货。
"""
from __future__ import annotations

from typing import Any

from app.migration.service import MigrationService

SHIP = "SHIP-MIG-20261205"
CONV = "CV-DEMO-20261205-01"
SHEET = "TVV-DEMO-20261205-01"

OLD_MANIFEST_ID = "MF-DEMO-OLD-20261205-01"
NEW_MANIFEST_ID = "MF-DEMO-NEW-20261205-02"
RESUB_MANIFEST_ID = "MF-DEMO-RESUB-20261205-03"

OLD_PAYLOAD: dict[str, Any] = {
    "清单编号": OLD_MANIFEST_ID,
    "清单版本": "V1",
    "格式说明": "溯源码旧清单交换格式（原列名）",
    "filename": "发运迁移旧清单_陇西药运车队_20261205.csv",
    "submitted_by": "陇西药运车队-马建国",
    "shipment_id": SHIP,
    "confirmations": [
        {
            "code_text": "OLD-CODE-DS-01",
            "goods_name": "党参片",
            "batch_ref": "WARE-001",
            "trace_code": "TRACE-DS-2026-001",
            "report_ref": "QUAL-001",
            "confirmed_by": "库管-陈大伟",
            "confirmed_at": "2026-12-04 15:10:00",
            "note": "首批旧码与 WARE-001 党参片签领记录一致，确认特定货物",
        },
        {
            "code_text": "OLD-CODE-DUP-77",
            "goods_name": "党参片",
            "batch_ref": "WARE-001",
            "trace_code": "TRACE-DS-2026-001",
            "report_ref": "QUAL-001",
            "confirmed_by": "库管-陈大伟",
            "confirmed_at": "2026-12-04 16:20:00",
            "note": "两条旧码文本被不同批次复用；第一条（WARE-001/BOX-DS-02）已确认为党参片特定货物",
        },
        {
            "code_text": "OLD-CODE-DS-05",
            "goods_name": "党参片",
            "batch_ref": "WARE-001",
            "trace_code": "TRACE-DS-2026-001",
            "report_ref": "QUAL-001",
            "confirmed_by": "库管-陈大伟",
            "confirmed_at": "2026-12-04 17:05:00",
            "note": "旧码对应 WARE-001 党参片",
        },
    ],
    "actual_boxes": [
        {"box_no": "BOX-DS-01", "code_text": "OLD-CODE-DS-01", "report_ref": "QUAL-001", "batch_ref": "WARE-001", "source": "实际发运箱单"},
        {"box_no": "BOX-DS-02", "code_text": "OLD-CODE-DUP-77", "report_ref": "QUAL-001", "batch_ref": "WARE-001", "source": "实际发运箱单"},
        {"box_no": "BOX-HQ-02", "code_text": "OLD-CODE-DUP-77", "report_ref": "QUAL-002", "batch_ref": "WARE-002", "source": "实际发运箱单"},
        {"box_no": "BOX-DS-05", "code_text": "OLD-CODE-DS-05", "report_ref": "QUAL-001", "batch_ref": "WARE-001", "source": "实际发运箱单"},
        {"box_no": "BOX-HQ-03", "code_text": "OLD-CODE-DUP-88", "report_ref": "QUAL-002", "batch_ref": "WARE-002", "source": "实际发运箱单"},
        {"box_no": "BOX-DG-03", "code_text": "OLD-CODE-DUP-88", "report_ref": "QUAL-003", "batch_ref": "WARE-003", "source": "实际发运箱单"},
    ],
    "rows": [
        {
            "序号": "1", "旧溯源码": "OLD-CODE-DS-01", "箱号": "BOX-DS-01",
            "药材名称": "党参片", "批次号": "WARE-001", "承运车辆": "甘E·D1205",
            "签领人": "马建国", "签领时间": "2026-12-05 09:12:00", "数量": "40",
            "签领凭据号": "SIGN-OLD-0001",
        },
        {
            "序号": "2", "旧溯源码": "OLD-CODE-DUP-77", "箱号": "BOX-DS-02",
            "药材名称": "党参片", "批次号": "WARE-001", "承运车辆": "甘E·D1205",
            "签领人": "马建国", "签领时间": "2026-12-05 09:15:00", "数量": "30",
            "签领凭据号": "SIGN-OLD-0002",
        },
        {
            "序号": "3", "旧溯源码": "OLD-CODE-DUP-77", "箱号": "BOX-HQ-02",
            "药材名称": "黄芪段", "批次号": "WARE-002", "承运车辆": "甘E·D1205",
            "签领人": "", "签领时间": "", "数量": "25",
            "备注": "同一旧码文本在黄芪批次再次出现，待库管补核",
        },
        {
            "序号": "4", "旧溯源码": "OLD-CODE-MISS-04", "箱号": "BOX-UNK-04",
            "药材名称": "", "批次号": "", "承运车辆": "甘E·D1205",
            "签领人": "", "签领时间": "", "数量": "10",
            "备注": "旧清单该行列来源批次空缺",
        },
        {
            "序号": "5", "旧溯源码": "OLD-CODE-DS-05", "箱号": "BOX-DS-05",
            "药材名称": "党参片", "批次号": "WARE-001", "承运车辆": "甘E·D1205",
            "签领人": "马建国", "签领时间": "2026-12-05 09:30:00", "数量": "30",
            "签领凭据号": "SIGN-OLD-0005",
        },
        {
            "序号": "6", "旧溯源码": "OLD-CODE-DUP-88", "箱号": "BOX-HQ-03",
            "药材名称": "黄芪段", "批次号": "WARE-002", "承运车辆": "甘E·D1205",
            "签领人": "", "签领时间": "", "数量": "18",
            "备注": "第二条旧码文本在黄芪批次出现，尚未确认",
        },
        {
            "序号": "7", "旧溯源码": "OLD-CODE-DUP-88", "箱号": "BOX-DG-03",
            "药材名称": "当归全归", "批次号": "WARE-003", "承运车辆": "甘E·D1205",
            "签领人": "", "签领时间": "", "数量": "12",
            "备注": "同一旧码文本被当归批次复用；两条复用旧码中的第二条，需要补核",
        },
    ],
}

NEW_PAYLOAD: dict[str, Any] = {
    "清单编号": NEW_MANIFEST_ID,
    "文件版次": "V2.0",
    "schema_version": "2.0",
    "filename": "新格式溯源迁移清单_库管_20261205.json",
    "submitted_by": "库管-陈大伟",
    "shipment_id": SHIP,
    "actual_boxes": [
        {"box_no": "BOX-DS-10", "code_text": "TRACE-DS-2026-001", "report_ref": "QUAL-001", "batch_ref": "WARE-001"},
        {"box_no": "BOX-HQ-11", "code_text": "TRACE-HQ-2026-002", "report_ref": "QUAL-002", "batch_ref": "WARE-002"},
        {"box_no": "BOX-HQ-12", "code_text": "TRACE-HQ-2026-002", "report_ref": "QUAL-002", "batch_ref": "WARE-002",
                 "source": "实际发运箱单（黄芪装箱）"},
        {"box_no": "BOX-DG-21", "code_text": "TRACE-DG-2026-003", "report_ref": "QUAL-003", "batch_ref": "WARE-003"},
    ],
    "rows": [
        {
            "溯源码": "TRACE-DS-2026-001", "实际发运箱": "BOX-DS-10",
            "关联检测报告": "QUAL-001", "关联仓储批次": "WARE-001",
            "药材品种": "党参片", "数量": "20",
        },
        {
            "溯源码": "TRACE-HQ-2026-002", "实际发运箱": "BOX-HQ-11",
            "关联检测报告": "QUAL-002", "关联仓储批次": "WARE-002",
            "药材品种": "黄芪段", "数量": "40",
        },
        {
            "溯源码": "TRACE-DS-2026-001", "实际发运箱": "BOX-HQ-12",
            "关联检测报告": "QUAL-001", "关联仓储批次": "WARE-001",
            "药材品种": "党参片", "数量": "20",
            "备注": "箱单显示 BOX-HQ-12 实装黄芪码，码箱不符",
        },
        {
            "溯源码": "TRACE-DG-2026-003", "实际发运箱": "BOX-DG-21",
            "关联检测报告": "QUAL-001", "关联仓储批次": "WARE-003",
            "药材品种": "当归全归", "数量": "15",
            "备注": "当归链检测报告为 QUAL-003 且尚未确认，清单误挂 QUAL-001",
        },
    ],
}

RESUB_PAYLOAD: dict[str, Any] = {
    "清单编号": RESUB_MANIFEST_ID,
    "文件版次": "V2.0",
    "filename": "新格式重提_同一签领_BOX-DS-01.json",
    "submitted_by": "库管-陈大伟",
    "shipment_id": SHIP,
    "rows": [
        {
            "溯源码": "OLD-CODE-DS-01", "实际发运箱": "BOX-DS-01",
            "关联检测报告": "QUAL-001", "关联仓储批次": "WARE-001",
            "药材品种": "党参片", "签领人": "马建国",
            "签领时间": "2026-12-05 09:12:00", "数量": "40",
            "签领凭据号": "SIGN-OLD-0001",
        },
    ],
}


def seed_demo(service: MigrationService) -> None:
    """写入示例场景（幂等：已有清单则跳过）。"""
    if service.db.count("mv_manifests") > 0:
        return
    service.create_conversion({
        "conversion_id": CONV,
        "shipment_id": SHIP,
        "from_edition": "OLD-V1",
        "to_edition": "V2",
        "switched_by": "库管-陈大伟",
        "note": "新部署切换到溯源清单新格式；旧版清单仍按原列名读取",
    })
    service.ingest_manifest(
        OLD_PAYLOAD, shipment_id=SHIP, manifest_id=OLD_MANIFEST_ID,
        submitted_by="陇西药运车队-马建国",
    )
    service.ingest_manifest(
        NEW_PAYLOAD, shipment_id=SHIP, manifest_id=NEW_MANIFEST_ID,
        submitted_by="库管-陈大伟",
    )
    service.ingest_manifest(
        RESUB_PAYLOAD, shipment_id=SHIP, manifest_id=RESUB_MANIFEST_ID,
        submitted_by="库管-陈大伟",
    )
    # 生成核验单（不自动落随机单号），改用固定演示单号落库，便于前端/验收引用。
    sheet = service.generate_sheet(SHIP, persist=False)
    sheet["sheet_no"] = SHEET
    service.db.insert_sheet(SHEET, SHIP, sheet["generated_at"], sheet)
