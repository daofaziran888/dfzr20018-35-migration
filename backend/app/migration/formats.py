"""溯源码清单：旧交换格式与新格式的识别、列名映射和忠实解析。

迁移背景：旧客户端依赖旧版版本字段（``清单版本`` 等）与原列名
（``旧溯源码`` / ``批次号`` / ``签领时间`` …）；新客户端依赖新版版本字段
（``文件版次`` / ``schema_version``）与新列名（``溯源码`` / ``实际发运箱`` /
``关联检测报告`` …）。

本模块只做两件事：

1. 依据版本字段取值 + 表头特征识别文件版次；
2. 把任意一种列名映射成统一的规范化行，同时**完整保留原始列名与取值**
   （``raw_row``），保证已送达货物的原清单内容不被改写。

解析层不做任何业务猜测：旧清单缺失来源字段时由领域层标 ``待核``，
这里绝不根据码文本或其他行反推仓储批次。
"""
from __future__ import annotations

import csv
import io
import json
import re
from dataclasses import dataclass, field
from typing import Any

FORMAT_OLD = "old"
FORMAT_NEW = "new"

# 归一化后的文件版次标识（回执里使用的稳定值）。
EDITION_OLD = "OLD-V1"
EDITION_NEW = "NEW-V2"

OLD_EDITION_LABEL = "旧清单交换格式 V1"
NEW_EDITION_LABEL = "新溯源清单格式 V2"

# 版本字段的各种叫法（新旧客户端依赖的不同版本字段都能识别）。
VERSION_FIELD_ALIASES = [
    "清单版本", "文件版次", "格式版本", "清单版次", "版本号", "版本字段", "版次",
    "schema_version", "manifest_version", "format_version", "exchange_version",
    "version_field", "version", "edition", "ver",
]

# 统一字段 -> 可能出现的列名（按优先级排列，先匹配到的为准）。
COLUMN_ALIASES: dict[str, list[str]] = {
    "code": [
        "旧溯源码", "旧码文本", "旧码", "溯源码文本", "溯源码号", "追溯码",
        "溯源码", "码号", "trace_code", "tracecode", "code_text", "code",
    ],
    "box": [
        "实际发运箱", "发运箱号", "实际箱号", "实际发运箱号", "包装箱号",
        "箱编号", "箱码", "箱号", "box_no", "box_number", "carton_no",
        "box", "carton", "case_no",
    ],
    "batch": [
        "来源仓储批次", "关联仓储批次", "来源批次", "仓储批次编号", "仓储批次",
        "批次编号", "批次号", "批次", "warehouse_batch", "batch_no",
        "batch_id", "batch", "lot_no", "lot",
    ],
    "report": [
        "关联检测报告", "检测报告编号", "检测报告号", "检测报告", "报告编号",
        "report_no", "report_id", "inspection_report", "report",
    ],
    "goods": [
        "药材名称", "货物名称", "药材品种", "品种名称", "品名", "品种",
        "goods_name", "product_name", "product", "goods", "variety",
    ],
    "signer": [
        "签领人", "签收人", "领用人", "收货人", "签收人员", "司机姓名",
        "承运司机", "signer", "receiver", "signed_by", "recipient",
    ],
    "sign_time": [
        "签领时间", "签收时间", "领取时间", "签领日期", "签收日期",
        "sign_time", "signed_at", "sign_date", "received_at",
    ],
    "qty": ["数量", "件数", "箱数", "重量", "qty", "quantity", "count", "num"],
    "vehicle": [
        "承运车辆", "车牌号", "车辆号牌", "承运车牌", "车队", "承运单位",
        "vehicle_no", "vehicle", "carrier",
    ],
    "sign_key": [
        "签领凭据号", "签收编号", "签领单号", "签领凭证号", "签领凭证",
        "签收凭据", "回执编号", "sign_key", "sign_receipt_no",
        "delivery_receipt_no", "receipt_no",
    ],
    "shipment": [
        "发运批次", "发运单号", "发运编号", "出库单号", "shipment_id",
        "shipment_no", "shipping_no",
    ],
    "signed_flag": [
        "签领状态", "签收状态", "是否签领", "领取状态", "sign_status",
        "signed", "is_signed",
    ],
}

# 仅出现在旧格式表头中的强信号列。
OLD_HEADER_SIGNALS = {"旧溯源码", "旧码文本", "旧码", "批次号", "签领时间", "签收时间"}
# 仅出现在新格式表头中的强信号列。
NEW_HEADER_SIGNALS = {"实际发运箱", "关联检测报告", "文件版次", "schema_version"}

_DATETIME_PATTERNS = [
    "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y/%m/%d %H:%M:%S",
    "%Y/%m/%d %H:%M", "%Y.%m.%d %H:%M:%S", "%Y.%m.%d %H:%M",
    "%Y-%m-%d", "%Y/%m/%d", "%Y%m%d",
]


def normalize_header(name: Any) -> str:
    """表头归一：去空白、下划线、大小写差异，便于别名匹配。"""
    text = str(name if name is not None else "")
    text = text.strip().lower()
    return re.sub(r"[\s_\-：:（）()\[\]【】]", "", text)


def code_key(code: Any) -> str:
    """溯源码文本的比较键：去全部空白并大写；保留原始文本用于展示。"""
    return re.sub(r"\s+", "", str(code or "")).upper()


def normalize_datetime(value: Any) -> str:
    """把常见时间写法归一为 ``YYYY-MM-DD HH:MM:SS``；无法解析时返回去空格原值。"""
    text = str(value or "").strip()
    if not text:
        return ""
    if re.fullmatch(r"\d{14}", text):
        return f"{text[0:4]}-{text[4:6]}-{text[6:8]} {text[8:10]}:{text[10:12]}:{text[12:14]}"
    for fmt in _DATETIME_PATTERNS:
        try:
            from datetime import datetime

            return datetime.strptime(text, fmt).strftime("%Y-%m-%d %H:%M:%S")
        except ValueError:
            continue
    return text


def _version_class(value: str) -> str | None:
    """把版本字段取值分类为 old / new；无法判断返回 None。"""
    v = value.strip().lower()
    if not v:
        return None
    if any(token in v for token in ("旧", "legacy", "old")):
        return FORMAT_OLD
    if any(token in v for token in ("新", "new")):
        return FORMAT_NEW
    # 纯版本号：1.x 为旧交换格式，2.x 为新格式。
    m = re.fullmatch(r"v?(\d+)(?:\.(\d+))?", v)
    if m:
        major = int(m.group(1))
        if major <= 1:
            return FORMAT_OLD
        if major >= 2:
            return FORMAT_NEW
    if v in ("v1", "1", "1.0", "v1.0", "v1.1"):
        return FORMAT_OLD
    if v in ("v2", "2", "2.0", "v2.0"):
        return FORMAT_NEW
    return None


@dataclass
class ParsedManifest:
    """解析后的清单。"""

    rows: list[dict[str, Any]] = field(default_factory=list)
    format: str = FORMAT_OLD
    edition: str = EDITION_OLD
    edition_raw: str = ""
    version_field: str = ""
    filename: str = ""
    top_level: dict[str, Any] = field(default_factory=dict)
    raw_text: str = ""
    parse_warnings: list[str] = field(default_factory=list)

    @property
    def is_new(self) -> bool:
        return self.format == FORMAT_NEW


def _build_header_index(headers: list[str]) -> dict[str, str]:
    """建立 归一化表头 -> 原始表头 的索引。"""
    index: dict[str, str] = {}
    for header in headers:
        key = normalize_header(header)
        if key and key not in index:
            index[key] = str(header)
    return index


def map_row(raw_row: dict[str, Any], header_index: dict[str, str]) -> dict[str, Any]:
    """把一行原始列名映射为统一字段；未命中的原始列保留在 ``extra``。"""
    mapped: dict[str, Any] = {field_name: "" for field_name in COLUMN_ALIASES}
    extra: dict[str, Any] = {}
    used_original: set[str] = set()
    for field_name, aliases in COLUMN_ALIASES.items():
        for alias in aliases:
            original = header_index.get(normalize_header(alias))
            if original is not None:
                value = raw_row.get(original, "")
                if value is None:
                    value = ""
                mapped[field_name] = str(value).strip()
                used_original.add(original)
                break
    for key, value in raw_row.items():
        if key not in used_original:
            extra[str(key)] = value
    # 完整保留原始列名->取值（含已映射列），供「原清单内容不改写」与回执展示。
    mapped["raw"] = {str(k): ("" if v is None else v) for k, v in raw_row.items() if k is not None}
    mapped["extra"] = extra
    return mapped


def _rows_from_csv(text: str) -> list[dict[str, Any]]:
    if text.startswith("﻿"):
        text = text[1:]
    reader = csv.DictReader(io.StringIO(text))
    rows: list[dict[str, Any]] = []
    for raw in reader:
        # DictReader 对多余列会放进 None 键，去掉。
        rows.append({k: (v if v is not None else "") for k, v in raw.items() if k is not None})
    return rows


def _extract_rows_and_meta(payload: Any) -> tuple[list[dict[str, Any]], dict[str, Any], str]:
    """从 JSON 载荷中取出行列表、顶层元数据和可选 CSV 文本。"""
    raw_text = ""
    if isinstance(payload, (bytes, bytearray)):
        payload = payload.decode("utf-8-sig", errors="replace")
    if isinstance(payload, str):
        stripped = payload.strip()
        if stripped[:1] in ("{", "["):
            payload = json.loads(stripped)
        else:
            raw_text = payload
            return _rows_from_csv(payload), {}, raw_text

    meta: dict[str, Any] = {}
    if isinstance(payload, list):
        return [r for r in payload if isinstance(r, dict)], meta, raw_text
    if not isinstance(payload, dict):
        raise ValueError("清单载荷必须是对象、数组或 CSV 文本")

    meta = dict(payload)
    for key in ("content", "csv", "text", "raw", "data_text"):
        candidate = payload.get(key)
        if isinstance(candidate, str) and candidate.strip():
            raw_text = candidate
            stripped = candidate.strip()
            if stripped[:1] in ("{", "["):
                return _extract_rows_and_meta(json.loads(stripped))
            return _rows_from_csv(candidate), meta, raw_text
    for key in ("rows", "items", "lines", "records", "entries", "data", "list"):
        candidate = payload.get(key)
        if isinstance(candidate, list):
            return [r for r in candidate if isinstance(r, dict)], meta, raw_text
    # 单个清单行对象（含业务列）也允许。
    if any(normalize_header(k) in {normalize_header(a) for a in aliases}
           for k in payload for aliases in COLUMN_ALIASES.values()):
        return [payload], meta, raw_text
    raise ValueError("未在载荷中找到清单行（rows/items/lines 或 CSV 文本）")


def parse_manifest(
    payload: Any,
    *,
    explicit_format: str | None = None,
    explicit_edition: str | None = None,
    filename: str = "",
) -> ParsedManifest:
    """解析清单载荷并识别版次。

    ``explicit_format`` 可为 ``old`` / ``new``（来自请求参数或顶层 ``format``），
    优先级高于版本字段与表头启发式判断。
    """
    rows, meta, raw_text = _extract_rows_and_meta(payload)
    if not rows and not raw_text:
        raise ValueError("清单没有任何数据行")

    # CSV 文本解析后重新取表头。
    if raw_text and not rows:
        rows = _rows_from_csv(raw_text)

    headers: list[str] = []
    for row in rows:
        for key in row:
            if key and key not in headers:
                headers.append(str(key))
    header_index = _build_header_index(headers)

    # 版本字段：显式参数 > 顶层/首行中的版本字段。
    version_field = ""
    version_value = ""
    for alias in VERSION_FIELD_ALIASES:
        norm_alias = normalize_header(alias)
        for header, original in header_index.items():
            if header == norm_alias or normalize_header(original) == norm_alias:
                # 版本字段可能在顶层 meta，也可能是每行的列（取第一行非空值）。
                version_field = original
                version_value = str(
                    meta.get(original) or rows[0].get(original, "") or ""
                ).strip()
                if version_value:
                    break
        if version_value:
            break
    if not version_value:
        for key, value in meta.items():
            if normalize_header(key) in {normalize_header(a) for a in VERSION_FIELD_ALIASES}:
                version_field = str(key)
                version_value = str(value or "").strip()
                break

    fmt: str | None = None
    edition_raw = explicit_edition or version_value
    if explicit_format in (FORMAT_OLD, FORMAT_NEW):
        fmt = explicit_format
    elif explicit_edition:
        fmt = _version_class(explicit_edition)
    elif version_value:
        fmt = _version_class(version_value)

    if fmt is None:
        # 表头信号打分。
        joined_headers = {normalize_header(h) for h in headers}
        old_score = sum(1 for signal in OLD_HEADER_SIGNALS if normalize_header(signal) in joined_headers)
        new_score = sum(1 for signal in NEW_HEADER_SIGNALS if normalize_header(signal) in joined_headers)
        # 新格式至少要有「实际发运箱」或「关联检测报告」这类新列；
        # 旧格式常见「批次号」「旧溯源码」原列名。
        if new_score > old_score:
            fmt = FORMAT_NEW
        elif old_score > new_score:
            fmt = FORMAT_OLD
        else:
            fmt = FORMAT_OLD  # 迁移期默认按旧格式宽容读取，再由领域校验标待核

    edition = EDITION_NEW if fmt == FORMAT_NEW else EDITION_OLD
    result = ParsedManifest(
        rows=[map_row(row, header_index) for row in rows],
        format=fmt,
        edition=edition,
        edition_raw=edition_raw,
        version_field=version_field,
        filename=filename or str(meta.get("filename") or meta.get("文件名") or ""),
        top_level=meta,
        raw_text=raw_text,
    )
    if not version_value and not explicit_format:
        result.parse_warnings.append("未识别到版本字段，已按表头特征判定版次")
    return result


def edition_label(edition: str) -> str:
    return NEW_EDITION_LABEL if edition == EDITION_NEW else OLD_EDITION_LABEL
