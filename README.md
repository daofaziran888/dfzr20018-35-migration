# 中药材种植溯源管理平台

种植户、质检员和采购商协作管理中药材从种源选育、田间管理、采收加工到流通溯源的全链条数据，确保每批药材可追溯至具体地块与农事操作。

界面使用 Vue 3 + Vite + TypeScript，服务使用 FastAPI（Python）。
两边各自独立启动，前端 dev server 已关掉自动打开页面，启动后按终端打印的地址手工打开。

## 目录结构

```text
.
├── frontend/                 Vue 3 + Vite + TypeScript 前端
│   ├── src/views/WorkbenchView.vue|tsx  全部模块共享工作台
│   ├── src/data/modules.ts              18个业务模块配置
│   ├── src/api/              统一请求封装
│   └── vite.config.ts        dev server 配置（open: false）
├── backend/                  FastAPI（Python） 后端
│   ├── app/routers/resource.py  通用查询/导出/登记/动作接口
│   ├── app/services/<key>.py    每个模块独立领域逻辑
│   ├── app/services/base.py     共享服务骨架
│   ├── app/migration/           溯源版本核验单与旧清单迁移子系统
│   │   ├── formats.py          旧/新清单版次识别与原列名映射（保留原始行）
│   │   ├── storage.py          mv_* 表持久化（清单/行/签领台账/转换/回执/核验单）
│   │   ├── service.py          三方核对、复用冲突裁决、幂等签领、回执与核验单
│   │   ├── demo.py             与迁移叙述同构的开箱演示场景
│   │   └── router.py           /api/migration/** 等接口（含多组路径别名）
│   ├── tests/                  迁移核验验收测试（pytest）
│   └── app/store.py            内存数据仓库与示例数据
├── .gitignore
└── docker-compose.yml
```

## 启动

### 后端

```bash
cd backend
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
./run.sh
```

健康检查：`curl http://127.0.0.1:8000/api/health`

### 前端

```bash
cd frontend
npm ci
npm run dev
```

前端默认监听 `http://127.0.0.1:5173/`，dev server 不会自动打开浏览器，
需要自己访问。`/api` 由 vite 代理到后端 `http://127.0.0.1:8000`。

## 业务模块

| 模块 | 目录 | 业务对象 | 主要字段 |
| --- | --- | --- | --- |
| 种源管理 | `seed_source` | 种源档案 | 品种名称、种源产地、供应单位 |
| 地块台账 | `plot` | 种植地块 | 地块编号、面积亩数、土壤类型 |
| 农事记录 | `cultivation` | 农事台账 | 操作类型、操作日期、使用农资 |
| 农药施用 | `pesticide` | 施药记录 | 农药名称、稀释倍数、施用面积 |
| 施肥管理 | `fertilizer` | 施肥记录 | 肥料名称、施用量、施用方式 |
| 灌溉排涝 | `irrigation` | 灌溉记录 | 灌溉方式、用水量、灌溉时段 |
| 生长观测 | `growth` | 观测记录 | 观测日期、株高厘米、叶片数 |
| 采收记录 | `harvest` | 采收批次 | 采收日期、采收部位、鲜重公斤 |
| 产地加工 | `processing` | 加工记录 | 加工方法、加工日期、成品名称 |
| 质量检测 | `quality_test` | 检测报告 | 检测项目、检测标准、检测结果 |
| 仓储管理 | `warehouse` | 入库记录 | 批次编号、入库数量、仓储条件 |
| 溯源码 | `trace_code` | 溯源码 | 溯源码号、关联批次、生成日期 |
| 认证管理 | `certification` | 认证档案 | 认证类型、认证机构、发证日期 |
| 采购订单 | `purchase` | 订单 | 采购商、药材品种、订购数量 |
| 出库发运 | `shipment` | 发运单 | 发运批次、承运单位、发运日期 |
| 退货处理 | `return_order` | 退货单 | 退货原因、退货数量、申请日期 |
| 行情监测 | `price_trend` | 行情数据 | 药材品种、市场报价、报价日期 |
| 产量年报 | `annual_output` | 年报统计 | 统计年度、总产量公斤、平均亩产 |

## 溯源版本核验与旧清单迁移

迁移期旧客户端依赖旧版版本字段（`清单版本=V1`）与原列名（`旧溯源码`、`箱号`、`批次号`、`签领时间`…），
新客户端依赖 `文件版次/schema_version=V2` 与新列名（`溯源码`、`实际发运箱`、`关联检测报告`…）。
后端在 18 个业务模块之外新增 `app/migration/` 子系统（独立 `mv_*` 表，复用同一个 SQLite 库），
前端新增「版本核验迁移」工作台（路由 `/migration`）。

业务规则：

- 旧清单始终按原列名读取，原始行与原文快照永久保留；缺少来源仓储批次的行标 `待核`
  （原因 `MISSING_SOURCE_BATCH`），**绝不根据码文本或其他行猜测批次**。
- 同一旧码文本被不同批次复用时按组裁决：已有库管确认绑定且批次一致的第一条认作
  「已确认特定货物」（`CODE_CONFIRMED_BINDING`），其余出现行追加
  `CODE_REUSED_CROSS_BATCH`，码进入 `codes_to_recheck`、箱留待核对。
- 新格式逐行核对 **码（trace_code 档案）× 实际发运箱（mv_shipment_boxes 箱单）×
  关联检测报告（quality_test）**；任一不一致即阻断，箱状态为 `held`（留箱核对）。
- 签领台账以 `(发运范围, 箱, 码)` 与显式签领凭据做幂等去重：同一签领经旧、新两种文件
  重提只在发运端认一次，重提挂到原签领的 `resubmissions`，原清单内容与签领时间不改写。
- 新格式切换生成转换单（`CV-*`，状态 `已启用`）与版次回执；撤回转换只把转换单置为
  `已撤回`，清单、核验行、签领记录全部保留（回执带 `preserved_records`）。
- `GET /api/migration/verification-sheet?shipment_id=...` 生成**溯源版本核验单**
  （`TVV-*`），汇总 `signed`（实际签领，含原始列与签领时间）、`continuable_boxes`
  （能继续的箱）、`pending/held`（仍待核）、`codes_to_recheck`（需要补核的码）与回执清单。
- 每次提交/切换/撤回都出具 `RC-*` 回执，回执内分 `version_receipt`（采用的文件版次）、
  `box_receipts`（逐箱决定）、`code_receipts`（逐码补核原因）、`sign_receipts`（签领去重）。

主要接口（均兼容多组别名，如 `/api/trace-verification/sheet`、`/api/manifests/ingest`）：

| 方法与路径 | 说明 |
| --- | --- |
| `POST /api/migration/manifests` | 提交清单（JSON 对象/数组、`text/csv` 原文或 `multipart` 文件；可带 `shipment_id`、`format`、`edition`、`confirmations`、`actual_boxes`） |
| `GET /api/migration/manifests` / `GET /api/migration/manifests/{id}` | 清单列表 / 详情（含行与回执） |
| `POST /api/migration/sign` | 车队签领认录（幂等，重复返回 `duplicate:true`） |
| `GET /api/migration/verification-sheet` / `POST /api/migration/verification-sheet` | 生成/刷新溯源版本核验单 |
| `GET /api/migration/sheets` / `GET /api/migration/sheets/{no}` | 核验单列表 / 详情 |
| `POST /api/migration/conversions` / `POST /api/migration/switch` | 新格式切换（出具三段回执） |
| `POST /api/migration/conversions/{id}/rollback` | 撤回转换（不删已办记录，幂等） |
| `POST /api/migration/code-confirmations` | 登记旧码文本→特定货物/批次的确认 |
| `POST /api/migration/shipments/{shipment_id}/boxes` | 登记实际发运箱单（码/报告对照） |
| `GET /api/migration/receipts[/{no}]` | 回执列表 / 详情 |
| `GET /api/migration/state` | 子系统状态快照（前端工作台使用） |

开箱演示场景范围号 `SHIP-MIG-20261205`：含两条被不同批次复用的旧码文本（`OLD-CODE-DUP-77`
第一条已确认党参片 WARE-001、第二条 WARE-002 待补核；`OLD-CODE-DUP-88` 跨 WARE-002/WARE-003
均待补核）、缺来源行 `OLD-CODE-MISS-04`、新格式
`BOX-HQ-12` 码箱不符与 `BOX-DG-21` 报告链不符，以及 `BOX-DS-01` 旧新重提去重；
预置核验单号 `TVV-DEMO-20261205-01`。

测试：

```bash
cd backend
.venv/bin/pip install -r requirements.txt pytest httpx   # 验收测试依赖
.venv/bin/python -m pytest tests/ -v
```

## 约定

- 全部模块共享`frontend/src/views/WorkbenchView.vue|tsx`和一套资源路由。
- 各模块的校验和状态流转位于对应的服务文件中。
- 列表接口统一返回 `{ items, total, page, size }`，动作接口统一返回 `{ ok, message }`。
- 状态流转只允许在 `app/services` 里改，路由层不做业务判断。
