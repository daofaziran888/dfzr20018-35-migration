"""溯源版本核验 / 清单迁移 HTTP 接口。

主路径前缀为 ``/api/migration``，同时为常见调用约定提供别名
（``/api/trace-verification/*``、``/api/trace-manifest*``、
``/api/manifests/ingest`` 等），新旧客户端与验收脚本都能按各自习惯接入。

路由在 ``app.main`` 中先于通用资源路由注册，避免
``/api/{module}/{entry_id}`` 的整型路径参数吞掉多段静态路径。
"""
from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse

from app.migration.service import MigrationService, migration_service

router = APIRouter(tags=["溯源版本核验与清单迁移"])

_OPTION_KEYS = (
    "shipment_id", "format", "source_format", "edition", "version",
    "filename", "submitted_by", "manifest_id", "operator",
)


async def _json_dict(request: Request) -> dict[str, Any]:
    raw = await request.body()
    if not raw.strip():
        return {}
    try:
        data = json.loads(raw.decode("utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise HTTPException(status_code=400, detail=f"请求体不是合法 JSON：{exc}") from exc
    if not isinstance(data, dict):
        raise HTTPException(status_code=400, detail="请求体必须是 JSON 对象")
    return data


def _options_from(data: dict[str, Any], request: Request) -> dict[str, Any]:
    opts: dict[str, Any] = {}
    for key in _OPTION_KEYS:
        if key in data and data[key] is not None:
            opts[key] = data[key]
    # 查询参数优先（便于 curl / 脚本）。
    for key in ("shipment_id", "format", "edition", "filename", "submitted_by", "manifest_id"):
        value = request.query_params.get(key)
        if value:
            opts[key] = value
    # 别名归一。
    if "source_format" in opts and "format" not in opts:
        opts["format"] = opts["source_format"]
    if "version" in opts and "edition" not in opts:
        opts["edition"] = opts["version"]
    return opts


async def _ingest(request: Request, service: MigrationService = migration_service) -> dict[str, Any]:
    content_type = request.headers.get("content-type", "").lower()
    body = await request.body()
    payload: Any
    options: dict[str, Any] = {}

    if "multipart/form-data" in content_type:
        # 支持文件上传：file 字段为清单文件（CSV/JSON），其余表单字段为选项。
        try:
            form = await request.form()
        except Exception as exc:  # noqa: BLE001 - 缺少 python-multipart 时给出可读错误
            raise HTTPException(status_code=400, detail=f"multipart 表单解析失败：{exc}") from exc
        upload = form.get("file") or form.get("manifest") or form.get("upload")
        form_opts = {k: v for k, v in form.items() if isinstance(v, str) and k != "file"}
        options = _options_from(form_opts, request)
        if upload is not None and hasattr(upload, "read"):
            raw = await upload.read()
            filename = getattr(upload, "filename", "") or options.get("filename", "")
            upload_ct = getattr(upload, "content_type", "") or ""
            options.setdefault("filename", filename)
            if "json" in upload_ct or (filename or "").lower().endswith(".json"):
                payload = json.loads(raw.decode("utf-8-sig"))
                if isinstance(payload, dict):
                    options = {**_options_from(payload, request), **options}
            else:
                payload = raw.decode("utf-8-sig", errors="replace")
        else:
            # 表单里直接带了 content/rows 文本。
            payload = form_opts.get("content") or form_opts.get("rows") or ""
    elif "application/json" in content_type:
        try:
            data = json.loads(body.decode("utf-8") or "{}")
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise HTTPException(status_code=400, detail=f"清单 JSON 解析失败：{exc}") from exc
        if isinstance(data, dict):
            options = _options_from(data, request)
            for envelope_key in ("manifest", "payload", "manifest_payload", "file"):
                if envelope_key in data and isinstance(data[envelope_key], (dict, list, str)):
                    payload = data[envelope_key]
                    break
            else:
                payload = data
        elif isinstance(data, list):
            payload = data
            options = _options_from({}, request)
        else:
            payload = data
    elif "csv" in content_type or "text/" in content_type or content_type == "":
        payload = body.decode("utf-8-sig", errors="replace")
        options = _options_from({}, request)
    else:
        # 未知内容类型：先尝试 JSON，再按 CSV 文本处理。
        try:
            data = json.loads(body.decode("utf-8"))
            payload = data if not isinstance(data, dict) else data
            if isinstance(data, dict):
                options = _options_from(data, request)
        except (json.JSONDecodeError, UnicodeDecodeError):
            payload = body.decode("utf-8-sig", errors="replace")
            options = _options_from({}, request)

    def _opt(name: str, default: str | None = None) -> str | None:
        value = options.get(name)
        return str(value) if value is not None and str(value).strip() else default

    try:
        return service.ingest_manifest(
            payload,
            shipment_id=_opt("shipment_id"),
            explicit_format=_opt("format"),
            edition=_opt("edition"),
            filename=_opt("filename", "") or "",
            submitted_by=_opt("submitted_by", "") or "",
            manifest_id=_opt("manifest_id"),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


# ---------------------------------------------------------------------------
# 清单接收（多路径别名）
# ---------------------------------------------------------------------------
@router.post("/api/migration/manifests")
@router.post("/api/migration/ingest")
@router.post("/api/migration")
@router.post("/api/migration/trace-version/manifests")
@router.post("/api/migration/trace-verification/manifests")
@router.post("/api/manifests/ingest")
@router.post("/api/trace-manifest/ingest")
@router.post("/api/trace-version/manifests")
@router.post("/api/trace_manifest")
@router.post("/api/trace-manifest")
async def post_manifest(request: Request) -> dict[str, Any]:
    return await _ingest(request)


@router.get("/api/migration/manifests")
@router.get("/api/trace_manifest")
@router.get("/api/trace-manifest")
def list_manifests(shipment_id: str | None = None) -> dict[str, Any]:
    items = migration_service.db.list_manifests(shipment_id)
    return {"ok": True, "items": items, "total": len(items)}


@router.get("/api/migration/manifests/{manifest_id}")
def get_manifest(manifest_id: str) -> dict[str, Any]:
    manifest = migration_service.db.get_manifest(manifest_id)
    if manifest is None:
        raise HTTPException(status_code=404, detail=f"迁移清单 {manifest_id} 不存在")
    lines = migration_service.db.list_lines(manifest_id=manifest_id)
    receipts = migration_service.db.list_receipts(manifest_id=manifest_id)
    return {"ok": True, "manifest": manifest, "lines": lines, "receipts": receipts}


# ---------------------------------------------------------------------------
# 签领认录
# ---------------------------------------------------------------------------
@router.post("/api/migration/signoffs")
@router.post("/api/migration/sign")
@router.post("/api/trace-verification/sign")
async def post_signoff(request: Request) -> dict[str, Any]:
    data = await _json_dict(request)
    try:
        return migration_service.record_signoff(data)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/api/migration/manifests/{manifest_id}/sign")
async def sign_manifest(manifest_id: str, request: Request) -> dict[str, Any]:
    """对清单中携带签领信息的行做发运端认录（触发一次全量核验+台账同步）。"""
    manifest = migration_service.db.get_manifest(manifest_id)
    if manifest is None:
        raise HTTPException(status_code=404, detail=f"迁移清单 {manifest_id} 不存在")
    sheet = migration_service.generate_sheet(manifest.get("shipment_id") or None, persist=False)
    signed = [
        item for item in sheet["actual_signoffs"]
        if item.get("origin_manifest_id") == manifest_id or item.get("manifest_id") == manifest_id
    ]
    return {
        "ok": True,
        "manifest_id": manifest_id,
        "message": f"清单 {manifest_id} 的签领已在发运端核对认录",
        "signoffs": signed,
        "sheet_summary": sheet["summary"],
    }


# ---------------------------------------------------------------------------
# 溯源版本核验单
# ---------------------------------------------------------------------------
@router.get("/api/migration/verification-sheet")
@router.get("/api/migration/verification_sheet")
@router.get("/api/migration/verification")
@router.get("/api/migration/trace-verification/sheet")
@router.get("/api/migration/trace-version/sheet")
@router.get("/api/trace-verification/sheet")
@router.get("/api/trace-verification")
@router.get("/api/trace-version/sheet")
@router.get("/api/trace-version")
def get_verification_sheet(shipment_id: str | None = None, persist: bool = True) -> dict[str, Any]:
    return migration_service.generate_sheet(shipment_id or None, persist=persist)


@router.post("/api/migration/verification-sheet")
@router.post("/api/migration/verification")
@router.post("/api/trace-verification/generate")
@router.post("/api/trace-verification/sheet")
async def generate_verification_sheet(request: Request) -> dict[str, Any]:
    data = await _json_dict(request)
    shipment_id = str(data.get("shipment_id") or data.get("发运批次") or "").strip() or None
    persist = bool(data.get("persist", True))
    return migration_service.generate_sheet(shipment_id, persist=persist)


@router.get("/api/migration/sheets")
def list_sheets(shipment_id: str | None = None) -> dict[str, Any]:
    return {"ok": True, "items": migration_service.list_sheets(shipment_id or None),
            "total": len(migration_service.list_sheets(shipment_id or None))}


@router.get("/api/migration/sheets/{sheet_no}")
def get_sheet(sheet_no: str) -> dict[str, Any]:
    sheet = migration_service.get_sheet(sheet_no)
    if sheet is None:
        raise HTTPException(status_code=404, detail=f"核验单 {sheet_no} 不存在")
    return sheet


# ---------------------------------------------------------------------------
# 版次切换 / 撤回转换
# ---------------------------------------------------------------------------
@router.post("/api/migration/conversions")
@router.post("/api/migration/switch")
async def create_conversion(request: Request) -> dict[str, Any]:
    data = await _json_dict(request)
    return migration_service.create_conversion(data)


@router.get("/api/migration/conversions")
def list_conversions(shipment_id: str | None = None) -> dict[str, Any]:
    items = migration_service.db.list_conversions(shipment_id or None)
    return {"ok": True, "items": items, "total": len(items)}


@router.get("/api/migration/conversions/{conversion_id}")
def get_conversion(conversion_id: str) -> dict[str, Any]:
    conv = migration_service.db.get_conversion(conversion_id)
    if conv is None:
        raise HTTPException(status_code=404, detail=f"转换单 {conversion_id} 不存在")
    return {"ok": True, "conversion": conv}


@router.post("/api/migration/conversions/{conversion_id}/rollback")
@router.post("/api/migration/rollback/{conversion_id}")
async def rollback_conversion(conversion_id: str, request: Request) -> dict[str, Any]:
    data = await _json_dict(request)
    try:
        return migration_service.rollback_conversion(conversion_id, data)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc).strip("'")) from exc


# ---------------------------------------------------------------------------
# 回执
# ---------------------------------------------------------------------------
@router.get("/api/migration/receipts")
def list_receipts(manifest_id: str | None = None, shipment_id: str | None = None) -> dict[str, Any]:
    items = migration_service.db.list_receipts(manifest_id=manifest_id, shipment_id=shipment_id)
    return {"ok": True, "items": items, "total": len(items)}


@router.get("/api/migration/receipts/{receipt_no}")
def get_receipt(receipt_no: str) -> dict[str, Any]:
    receipt = migration_service.db.get_receipt(receipt_no)
    if receipt is None:
        raise HTTPException(status_code=404, detail=f"回执 {receipt_no} 不存在")
    return receipt["payload"]


# ---------------------------------------------------------------------------
# 旧码确认登记 / 实际发运箱台账
# ---------------------------------------------------------------------------
@router.post("/api/migration/code-confirmations")
async def create_confirmation(request: Request) -> dict[str, Any]:
    data = await _json_dict(request)
    try:
        return migration_service.add_confirmation(data)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/api/migration/code-confirmations")
def list_confirmations() -> dict[str, Any]:
    items = migration_service.db.list_confirmations()
    return {"ok": True, "items": items, "total": len(items)}


@router.post("/api/migration/shipments/{shipment_id}/boxes")
async def register_boxes(shipment_id: str, request: Request) -> dict[str, Any]:
    data = await _json_dict(request)
    boxes = data.get("boxes") or data.get("actual_boxes") or data.get("items")
    if not isinstance(boxes, list):
        raise HTTPException(status_code=400, detail="请求体需要 boxes 列表")
    return migration_service.register_boxes(shipment_id, boxes)


@router.get("/api/migration/shipments/{shipment_id}/boxes")
def list_boxes(shipment_id: str) -> dict[str, Any]:
    items = migration_service.db.list_boxes(shipment_id)
    return {"ok": True, "items": items, "total": len(items)}


# ---------------------------------------------------------------------------
# 状态与格式目录
# ---------------------------------------------------------------------------
@router.get("/api/migration/state")
@router.get("/api/migration")
def migration_state() -> dict[str, Any]:
    return migration_service.state_snapshot()


@router.get("/api/migration/formats")
def format_catalog() -> dict[str, Any]:
    return JSONResponse(migration_service.state_snapshot()["formats"])
