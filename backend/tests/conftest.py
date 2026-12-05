"""pytest 公共夹具：

* 在导入 ``app`` 之前把 ``WORKBENCH_DB`` 指到会话级临时库，避免污染
  开发用的 runtime/workbench.sqlite3；
* 每个用例前后清空迁移核验子系统的 mv_* 表（18 个业务模块种子保留）。
"""
from __future__ import annotations

import os
import tempfile

import pytest

_TEST_DB = os.path.join(tempfile.gettempdir(), "migration-pytest-workbench.sqlite3")
os.environ.setdefault("WORKBENCH_DB", _TEST_DB)
# 测试默认不播种演示场景，每个用例自行构造/显式播种。
os.environ.setdefault("MIGRATION_SEED", "0")


@pytest.fixture
def client():
    from fastapi.testclient import TestClient

    from app.main import app

    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture(autouse=True)
def _clean_migration_tables():
    from app.migration.service import migration_service

    migration_service.db.reset()
    yield
    migration_service.db.reset()
