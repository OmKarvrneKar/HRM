import tempfile
from datetime import datetime, timezone
from pathlib import Path

from app import create_app
from auth.security import generate_jwt_token, hash_password
from config import Config, TestConfig
from database.connection import DatabaseManager
from permissions.rbac import Role
from services.enterprise_hr_service import (
    EngagementSupportService,
    EnterpriseMailboxService,
    PerformanceLearningService,
    RecruitmentTalentService,
    SecureDocumentViewerService,
    SeparationService,
)
from services.overtime_service import OvertimeService
from services.user_service import UserService


FRONTEND_FEATURES_DIR = Path(__file__).resolve().parents[3] / "frontend" / "src" / "features"


def _auth(user: dict) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {generate_jwt_token(user)}",
        "Content-Type": "application/json",
    }


def test_create_app_does_not_auto_seed_users_or_projects_in_normal_startup(monkeypatch):
    """Normal startup initializes indexes only and never auto-inserts dummy/baseline records."""
    orig_db = DatabaseManager._db
    orig_client = DatabaseManager._client
    orig_data_dir = DatabaseManager._data_dir
    orig_is_mock = DatabaseManager._is_mock

    with tempfile.TemporaryDirectory() as tmp:
        tmp_base = Path(tmp)

        class EmptyStartupConfig(Config):
            TESTING = False
            DATABASE_NAME = "office_hrm_t26_empty"
            USE_MOCK_DB = True
            USE_FILE_PERSISTENCE = True
            DATA_DIR = tmp_base
            PERSISTENT_DATA_DIR = tmp_base
            ENABLE_DEV_TEST_ACCOUNT = False
            SECRET_KEY = "task26-isolated-startup-secret-key-32chars"
            JWT_SECRET_KEY = "task26-isolated-jwt-secret-key-32-chars"

        monkeypatch.delenv("ENABLE_STARTUP_SEEDING", raising=False)
        monkeypatch.setattr(Config, "FLASK_ENV", "development", raising=False)
        monkeypatch.setattr(Config, "DATA_DIR", tmp_base, raising=False)
        monkeypatch.setattr(Config, "PERSISTENT_DATA_DIR", tmp_base, raising=False)
        monkeypatch.setattr(Config, "USE_MOCK_DB", True, raising=False)
        monkeypatch.setattr(Config, "USE_FILE_PERSISTENCE", True, raising=False)

        try:
            DatabaseManager.close()
            create_app(config_class=EmptyStartupConfig, start_scheduler=False)
            active_db = DatabaseManager.get_db(db_name=EmptyStartupConfig.DATABASE_NAME)
            assert active_db.users.count_documents({}) == 0
            assert active_db.teams.count_documents({}) == 0
            assert active_db.projects.count_documents({}) == 0
            assert active_db.leave_requests.count_documents({}) == 0
            assert "email_1" in active_db.users.index_information()
        finally:
            DatabaseManager._db = orig_db
            DatabaseManager._client = orig_client
            DatabaseManager._data_dir = orig_data_dir
            DatabaseManager._is_mock = orig_is_mock


def test_enterprise_read_endpoints_never_insert_fake_records(db):
    """Read methods must return empty collections instead of inserting sample records on read."""
    assert db.name == TestConfig.DATABASE_NAME
    cols = (
        "kpi_goals",
        "employee_tasks",
        "community_posts",
        "support_tickets",
        "company_policies",
        "interview_scorecards",
        "ats_candidates",
        "mrf_requisitions",
        "official_mailbox",
    )
    for col in cols:
        db[col].delete_many({})

    actor = {"employee_id": "T26-EMP-READ", "full_name": "Read Audit", "role": Role.EMPLOYEE}

    hub = PerformanceLearningService.get_employee_performance_hub("T26-EMP-READ")
    assert hub["goals"] == []
    assert hub["tasks"] == []

    assert EngagementSupportService.get_community_feed() == []
    assert EngagementSupportService.get_support_tickets("T26-EMP-READ") == []
    assert EngagementSupportService.get_company_policy_vault() == []
    assert RecruitmentTalentService.get_candidate_scorecards() == []

    pipeline = RecruitmentTalentService.get_ats_pipeline()
    assert pipeline["candidates"] == []
    assert pipeline["mrf_requisitions"] == []
    assert pipeline["total_open_requisitions"] == 0

    mailbox = EnterpriseMailboxService.get_user_mailbox(actor, folder="all")
    assert mailbox["items"] == []

    for col in cols:
        assert db[col].count_documents({}) == 0, f"Unexpected read-time insert in {col}"


def test_no_fabricated_pii_in_docket_profile_or_salary(client, db):
    """Unconfigured PII, bank details, skills, DOJ, and payslips must never be fabricated."""
    now = datetime.now(timezone.utc)
    minimal_emp = {
        "employee_id": "T26-EMP-MIN",
        "emp_id": "T26-EMP-MIN",
        "full_name": "Minimal Real Employee",
        "email": "t26.min@test.local",
        "password_hash": hash_password("TestPass@123"),
        "role": Role.EMPLOYEE,
        "department": "Engineering",
        "is_active": True,
        "status": "active",
        "created_at": now,
    }
    hr_user = {
        "employee_id": "T26-HR-MIN",
        "emp_id": "T26-HR-MIN",
        "full_name": "Minimal HR",
        "email": "t26.hr@test.local",
        "password_hash": hash_password("TestPass@123"),
        "role": Role.HR,
        "department": "Human Resources",
        "is_active": True,
        "status": "active",
        "created_at": now,
    }
    db.users.insert_many([minimal_emp, hr_user])

    # 1. Secure document docket & preview
    docket = SecureDocumentViewerService.get_employee_secure_docket("T26-EMP-MIN", actor=hr_user)
    assert "error" not in docket
    for rec in docket["docket_records"]:
        assert rec["doc_number"] == "Not Configured"
        assert rec["verification_status"] == "Not Configured"
        assert rec["verified_date"] is None
        assert rec["file_name"] is None
    preview = SecureDocumentViewerService.get_secure_document_preview("T26-EMP-MIN", "PAN", actor=hr_user)
    assert preview["success"] is True

    # 2. Enriched profile must not substitute fake demographics, US addresses, phone, or skills
    enriched = UserService.enrich_user_profile(minimal_emp)
    assert enriched["phone_number"] == ""
    assert enriched["residential_address"] == ""
    assert enriched["citizen_id_address"] == ""
    assert enriched["birthdate"] == ""
    assert enriched["gender"] == ""
    assert enriched["blood_type"] == ""
    assert enriched["age"] is None
    assert enriched["skills"] == []
    assert enriched["last_clocked_in"] is None
    assert enriched["last_messaged"] is None
    assert enriched["salary_info"]["configured"] is False

    # 3. Configured CTC without bank info must not invent SBI/HDFC/ICICI/IFSC/UAN/PF
    updated_sal, err = UserService.update_user_salary(hr_user, "T26-EMP-MIN", {"ctc_annual": 600000})
    assert err is None
    assert updated_sal["ifsc_code"] == ""
    assert updated_sal["bank_name"] == ""
    assert updated_sal["pan_number"] == ""
    assert updated_sal["uan_number"] == ""

    db_emp_after = db.users.find_one({"employee_id": "T26-EMP-MIN"})
    sal_info = UserService.get_salary_info(db_emp_after)
    assert sal_info.get("ifsc_code", "") == ""
    assert sal_info.get("bank_name", "") == ""

    # 4. Generate slip must refuse when salary is not configured (no fake 80000 gross slip)
    db.users.update_one({"employee_id": "T26-EMP-MIN"}, {"$unset": {"salary_info": ""}})
    res_slip = client.post("/api/users/T26-EMP-MIN/salary/generate-slip", headers=_auth(minimal_emp), json={})
    assert res_slip.status_code == 400

    # 5. Separation tenure must not invent 2024-06-01 DOJ
    tenure = SeparationService.get_tenure_and_status("T26-EMP-MIN")
    assert tenure["date_of_joining"] is None
    assert tenure["tenure_display"] == "Not Configured"
    assert tenure["total_days_served"] == 0


def test_overtime_seed_blocked_on_real_db_and_frontend_clean(monkeypatch):
    """Verify legacy sample overtime seed blocks live DB and React UI drops fake fallback metrics."""
    monkeypatch.setattr(DatabaseManager, "is_mock", classmethod(lambda cls: False))
    try:
        OvertimeService.seed_default_overtime_data()
        assert False, "Expected RuntimeError outside isolated mock mode"
    except RuntimeError:
        pass

    forbidden_snippets = {
        "dashboard/HRDashboard.jsx": ["users.length || 38"],
        "dashboard/ManagerDashboard.jsx": ["useState(38)", "list.length || 38"],
        "dashboard/TeamLeadDashboard.jsx": ["teamMembers.length || 12", 'value="96%"'],
        "dashboard/AdminDashboard.jsx": ["users.length || 38", '"0 (Purged)"'],
        "dashboard/EmployeeDashboard.jsx": ["remaining ?? 6", "progress_percentage || 50"],
        "admin/AdminControlCenter.jsx": ["users.length || 50", "Exactly 38 authentic accounts"],
        "admin/TeamDirectoryView.jsx": ["users.length || 50", "34 Interns + 4 Leadership"],
        "projects/ProjectListView.jsx": ['value="61%"', 'value="38 Engineers"', "progress_percentage || 50", "members?.length || 4"],
        "attendance/AttendancePortal.jsx": ['value="22 Days"', 'value="100%"'],
        "leaves/LeavePortal.jsx": ["casual_leave?.remaining ?? 6", "sick_leave?.remaining ?? 8", "earned_leave?.remaining ?? 15"],
        "helpdesk/ComplaintListView.jsx": ['value="98%"'],
        "skills/SkillMatrixView.jsx": ["'AS-1001'", "proficiency_level || s.rating || 3"],
        "payroll/PayrollCenter.jsx": ["'AS-1001'"],
    }
    for rel_path, snippets in forbidden_snippets.items():
        text = (FRONTEND_FEATURES_DIR / rel_path).read_text(encoding="utf-8")
        for s in snippets:
            assert s not in text, f"Forbidden hardcoded fallback '{s}' still present in {rel_path}"

