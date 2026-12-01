import hashlib
import os
from pathlib import Path

import mongomock

from config import Config, TestConfig
from database.connection import DatabaseManager, PersistentDatabaseProxy
from permissions.rbac import Role
from services.enterprise_hr_service import SeparationService


PROD_STORAGE_DIR = Path(__file__).resolve().parents[2] / "data" / "storage" / "office_hrm"


def test_pytest_isolated_from_live_atlas_and_prod_storage(app, db):
    """Verify tests run strictly against mock DB and never connect to Atlas or local prod JSON."""
    assert app.config.get("TESTING") is True
    assert app.config.get("DATABASE_NAME") == TestConfig.DATABASE_NAME == "office_hrm_test"
    assert DatabaseManager.is_mock() is True
    assert isinstance(DatabaseManager.get_client(), mongomock.MongoClient)
    assert db.name == "office_hrm_test"

    pre_hashes = {
        f.name: hashlib.sha256(f.read_bytes()).hexdigest()
        for f in sorted(PROD_STORAGE_DIR.glob("*.json"))
    }

    # Even if a test requests "office_hrm" directly, pytest stays isolated in-memory mock
    orig_db = DatabaseManager._db
    try:
        routed = DatabaseManager.get_db("office_hrm")
        assert DatabaseManager.is_mock() is True
        assert isinstance(DatabaseManager.get_client(), mongomock.MongoClient)
        assert not isinstance(routed, PersistentDatabaseProxy)
    finally:
        DatabaseManager._db = orig_db

    post_hashes = {
        f.name: hashlib.sha256(f.read_bytes()).hexdigest()
        for f in sorted(PROD_STORAGE_DIR.glob("*.json"))
    }
    assert post_hashes == pre_hashes


def test_production_config_targets_atlas_with_strict_fallback():
    """Verify normal production config targets MongoDB Atlas and preserves strict ALLOW_MOCK_FALLBACK=false."""
    assert Config.DATABASE_NAME == "office_hrm"
    assert Config.USE_MOCK_DB is False
    assert str(Config.MONGODB_URI).startswith("mongodb+srv://")
    assert "hrm.pch7nt5.mongodb.net" in str(Config.MONGODB_URI)
    assert os.getenv("ALLOW_MOCK_FALLBACK") == "false"


def test_get_all_resignations_does_not_delete_res_1001(db):
    """Regression test: reading resignations must never delete valid record RES-1001."""
    db.resignations.delete_many({})
    emp = {
        "employee_id": "SYN-RES-EMP-1",
        "full_name": "Synthetic Resignee",
        "department": "Engineering",
        "role": Role.EMPLOYEE,
        "reporting_manager_id": "SYN-RES-MGR-1",
    }
    hr_actor = {
        "employee_id": "SYN-RES-HR-1",
        "full_name": "Synthetic HR",
        "role": Role.HR,
    }

    created, err = SeparationService.initiate_resignation(
        emp,
        {"reason": "Career progression", "comments": "Handover ready"},
    )
    assert err is None
    assert created is not None
    assert created["resignation_id"] == "RES-1001"
    assert db.resignations.count_documents({"resignation_id": "RES-1001"}) == 1

    # Read operation must preserve RES-1001
    visible = SeparationService.get_all_resignations(hr_actor)
    assert any(item.get("resignation_id") == "RES-1001" for item in visible)
    assert db.resignations.count_documents({"resignation_id": "RES-1001"}) == 1

