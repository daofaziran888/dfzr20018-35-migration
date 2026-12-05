"""溯源版本核验与旧清单迁移子系统。

公开入口：

* ``migration_router``：挂载到 FastAPI 的路由（在通用资源路由之前注册）；
* ``migration_service``：领域服务单例，也可在测试中直接调用；
* ``MigrationStore``：mv_* 表仓储。
"""
from __future__ import annotations

from app.migration.router import router as migration_router
from app.migration.service import MigrationService, migration_service
from app.migration.storage import MigrationStore, migration_store

__all__ = [
    "migration_router",
    "migration_service",
    "MigrationService",
    "MigrationStore",
    "migration_store",
]
