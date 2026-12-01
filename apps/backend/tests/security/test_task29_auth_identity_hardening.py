from datetime import datetime, timedelta, timezone
import jwt
from bson import ObjectId

from auth.security import generate_jwt_token, hash_password
from config import TestConfig
from database.connection import DatabaseManager
from permissions.rbac import Role


def _sign_custom_token(payload_overrides: dict) -> str:
    now = datetime.now(timezone.utc)
    payload = {
        "user_id": "",
        "role": Role.EMPLOYEE,
        "iat": now,
        "exp": now + timedelta(minutes=30),
    }
    payload.update(payload_overrides)
    return jwt.encode(payload, TestConfig.JWT_SECRET_KEY, algorithm="HS256")


def test_missing_db_user_returns_401(app, db):
    """Unauthenticated requests and tokens/sessions for nonexistent DB users must return 401."""
    assert DatabaseManager.is_mock() is True

    with app.test_client() as c:
        assert c.get("/api/auth/me").status_code == 401

        bad_oid = str(ObjectId())
        missing_jwt = _sign_custom_token({"user_id": bad_oid, "role": Role.HR})
        res_jwt = c.get("/api/auth/me", headers={"Authorization": f"Bearer {missing_jwt}"})
        assert res_jwt.status_code == 401


def test_no_synthetic_user_created_from_session_data(app, db):
    """Session cookie with role/user_id/name must never synthesize a user or grant access."""
    with app.test_client() as c:
        with c.session_transaction() as sess:
            sess["user_id"] = "GHOST-EMP-999"
            sess["emp_id"] = "GHOST-EMP-999"
            sess["role"] = Role.HR
            sess["name"] = "Phantom Admin"

        res_me = c.get("/api/auth/me")
        assert res_me.status_code == 401

        res_hr = c.get("/api/attendance/hr-monitor")
        assert res_hr.status_code == 401

        # Stale forged session should be cleared after failed lookup
        with c.session_transaction() as sess:
            assert sess.get("user_id") is None
            assert sess.get("role") is None


def test_deleted_user_cannot_authenticate_via_old_session(app, db):
    """After deleting a user from DB, an active login session cookie must fail with 401."""
    inserted = db.users.insert_one({
        "employee_id": "EMP-T29-DEL-SESS",
        "full_name": "Deleted Session User",
        "email": "del.sess@gmail.com",
        "personal_email": "del.sess@gmail.com",
        "role": Role.EMPLOYEE,
        "is_active": True,
        "is_email_verified": True,
        "account_status": "active",
        "password_hash": hash_password("DeleteSess@123"),
    })

    with app.test_client() as c:
        login_res = c.post("/api/auth/login", json={
            "email": "del.sess@gmail.com",
            "password": "DeleteSess@123",
        })
        assert login_res.status_code == 200
        assert c.get("/api/auth/me").status_code == 200

        # Remove user directly from DB
        db.users.delete_one({"_id": inserted.inserted_id})

        # Remove JWT cookie to isolate session cookie fallback path specifically
        c.delete_cookie(TestConfig.JWT_COOKIE_NAME)
        res_after = c.get("/api/auth/me")
        assert res_after.status_code == 401


def test_deleted_user_cannot_authenticate_via_old_jwt(app, db):
    """After deleting a user from DB, prior Bearer and cookie JWTs must return 401 (no ambient session fallback)."""
    victim = {
        "employee_id": "EMP-T29-DEL-JWT",
        "full_name": "Deleted JWT User",
        "email": "del.jwt@gmail.com",
        "role": Role.HR,
        "is_active": True,
        "is_email_verified": True,
        "account_status": "active",
        "password_hash": hash_password("DeleteJwt@123"),
    }
    res_ins = db.users.insert_one(victim)
    victim["_id"] = res_ins.inserted_id
    victim_token = generate_jwt_token(victim)

    other = {
        "employee_id": "EMP-T29-AMBIENT",
        "full_name": "Ambient Session User",
        "email": "ambient@gmail.com",
        "role": Role.EMPLOYEE,
        "is_active": True,
        "is_email_verified": True,
        "account_status": "active",
    }
    db.users.insert_one(other)

    with app.test_client() as c:
        assert c.get("/api/auth/me", headers={"Authorization": f"Bearer {victim_token}"}).status_code == 200

        # Also place a valid session for another user in the cookie jar; explicit Bearer must not fall back to it
        with c.session_transaction() as sess:
            sess["user_id"] = "EMP-T29-AMBIENT"
            sess["role"] = Role.EMPLOYEE

        db.users.delete_one({"_id": res_ins.inserted_id})

        res_bearer = c.get("/api/auth/me", headers={"Authorization": f"Bearer {victim_token}"})
        assert res_bearer.status_code == 401

        # Cookie-carried deleted JWT (without session) must also return 401
        with c.session_transaction() as sess:
            sess.clear()
        c.set_cookie(TestConfig.JWT_COOKIE_NAME, victim_token)
        assert c.get("/api/auth/me").status_code == 401


def test_invalid_objectid_strings_do_not_crash_application(app, db):
    """Malformed ObjectId strings in JWT user_id or session user_id must safely return 401 (no InvalidId exception)."""
    with app.test_client() as c:
        for bad_id in ["not-an-objectid", "6af2zzzz", "{invalid}", "   ", "0" * 23]:
            bad_jwt = _sign_custom_token({"user_id": bad_id, "role": Role.HR})
            res_me = c.get("/api/auth/me", headers={"Authorization": f"Bearer {bad_jwt}"})
            assert res_me.status_code == 401

            # Logout endpoints must also handle malformed JWT user_id safely without crashing
            assert c.post("/api/auth/logout", headers={"Authorization": f"Bearer {bad_jwt}"}).status_code == 200
            assert c.post("/logout", headers={"Authorization": f"Bearer {bad_jwt}"}).status_code == 302

            with c.session_transaction() as sess:
                sess["user_id"] = bad_id
                sess["role"] = Role.HR
            assert c.get("/api/auth/me").status_code == 401


def test_valid_objectid_and_employee_id_lookups_work(app, db):
    """Valid ObjectId tokens, legacy emp_id tokens, and session employee_id lookups must all resolve cleanly."""
    doc = {
        "employee_id": "EMP-T29-LOOKUP",
        "emp_id": "EMP-T29-LOOKUP",
        "full_name": "Lookup Verification User",
        "email": "lookup.t29@gmail.com",
        "role": Role.EMPLOYEE,
        "is_active": True,
        "is_email_verified": True,
        "account_status": "active",
    }
    ins = db.users.insert_one(doc)
    oid_user = {**doc, "_id": ins.inserted_id}
    emp_only_user = {k: v for k, v in doc.items()}  # No _id -> JWT user_id becomes employee_id

    token_oid = generate_jwt_token(oid_user)
    token_emp = generate_jwt_token(emp_only_user)

    with app.test_client() as c:
        r_oid = c.get("/api/auth/me", headers={"Authorization": f"Bearer {token_oid}"})
        assert r_oid.status_code == 200
        assert r_oid.get_json()["user"]["employee_id"] == "EMP-T29-LOOKUP"

        r_emp = c.get("/api/auth/me", headers={"Authorization": f"Bearer {token_emp}"})
        assert r_emp.status_code == 200
        assert r_emp.get_json()["user"]["employee_id"] == "EMP-T29-LOOKUP"

        # Session lookup via employee_id
        with c.session_transaction() as sess:
            sess["user_id"] = "EMP-T29-LOOKUP"
            sess["role"] = Role.EMPLOYEE
        r_sess_emp = c.get("/api/auth/me")
        assert r_sess_emp.status_code == 200

        # Session lookup via emp_id only
        with c.session_transaction() as sess:
            sess.clear()
            sess["emp_id"] = "EMP-T29-LOOKUP"
            sess["role"] = Role.EMPLOYEE
        assert c.get("/api/auth/me").status_code == 200

        # Session lookup via ObjectId
        with c.session_transaction() as sess:
            sess.clear()
            sess["user_id"] = str(ins.inserted_id)
            sess["role"] = Role.EMPLOYEE
        assert c.get("/api/auth/me").status_code == 200

        # Logout with employee_id-based JWT also resolves cleanly without InvalidId warning
        assert c.post("/api/auth/logout", headers={"Authorization": f"Bearer {token_emp}"}).status_code == 200


def test_inactive_deactivated_suspended_and_offboarded_users_rejected(app, db):
    """All inactive/deactivated/suspended/offboarded states must be rejected across JWT, session, and login."""
    pw = "StatusCheck@123"
    inactive_variants = [
        ("EMP-T29-S1", "s1@gmail.com", {"is_active": False, "status": "active", "account_status": "active"}),
        ("EMP-T29-S2", "s2@gmail.com", {"is_active": True, "status": "inactive", "account_status": "inactive"}),
        ("EMP-T29-S3", "s3@gmail.com", {"is_active": True, "status": "deactivated", "account_status": "active"}),
        ("EMP-T29-S4", "s4@gmail.com", {"is_active": True, "status": "suspended", "account_status": "active"}),
        ("EMP-T29-S5", "s5@gmail.com", {"is_active": True, "status": "offboarded", "account_status": "active"}),
        ("EMP-T29-S6", "s6@gmail.com", {"is_active": True, "status": "active", "account_status": "suspended"}),
    ]

    for emp_id, email, flags in inactive_variants:
        doc = {
            "employee_id": emp_id,
            "full_name": f"Blocked {emp_id}",
            "email": email,
            "personal_email": email,
            "role": Role.EMPLOYEE,
            "is_email_verified": True,
            "password_hash": hash_password(pw),
            **flags,
        }
        ins = db.users.insert_one(doc)
        token = generate_jwt_token({**doc, "_id": ins.inserted_id})

        with app.test_client() as c:
            assert c.post("/api/auth/login", json={"email": email, "password": pw}).status_code == 403
            assert c.get("/api/auth/me", headers={"Authorization": f"Bearer {token}"}).status_code == 403
            with c.session_transaction() as sess:
                sess["user_id"] = str(ins.inserted_id)
                sess["role"] = Role.EMPLOYEE
            assert c.get("/api/auth/me").status_code == 403


def test_valid_active_users_still_authenticate_and_preserve_rbac(app, db):
    """Active users authenticate normally; session role tampering cannot bypass DB RBAC or intern restrictions."""
    emp_pw = "ActiveEmp@123"
    hr_pw = "ActiveHr@123"

    db.users.insert_one({
        "employee_id": "EMP-T29-ACTIVE",
        "full_name": "Active Employee",
        "email": "active.emp.t29@gmail.com",
        "role": Role.EMPLOYEE,
        "designation": "Software Engineer",
        "is_active": True,
        "is_email_verified": True,
        "account_status": "active",
        "status": "active",
        "password_hash": hash_password(emp_pw),
    })
    db.users.insert_one({
        "employee_id": "INT-T29-ACTIVE",
        "full_name": "Active Intern",
        "email": "active.intern.t29@gmail.com",
        "role": Role.TEAM_LEAD,
        "designation": "AI Intern",
        "employment_type": "Intern",
        "is_active": True,
        "is_email_verified": True,
        "account_status": "active",
        "status": "active",
        "password_hash": hash_password(emp_pw),
    })
    db.users.insert_one({
        "employee_id": "HR-T29-ACTIVE",
        "full_name": "Active HR",
        "email": "active.hr.t29@gmail.com",
        "role": Role.HR,
        "designation": "HR Officer",
        "is_active": True,
        "is_email_verified": True,
        "account_status": "active",
        "status": "active",
        "password_hash": hash_password(hr_pw),
    })

    with app.test_client() as c_emp:
        login_emp = c_emp.post("/api/auth/login", json={"email": "active.emp.t29@gmail.com", "password": emp_pw})
        assert login_emp.status_code == 200
        assert c_emp.get("/api/auth/me").status_code == 200

        # Even if session role were tampered to HR, DB record overrides and RBAC denies HR endpoint
        with c_emp.session_transaction() as sess:
            sess["role"] = Role.HR
        assert c_emp.get("/api/attendance/hr-monitor").status_code == 403
        with c_emp.session_transaction() as sess:
            assert sess["role"] == Role.EMPLOYEE

    with app.test_client() as c_intern:
        assert c_intern.post("/api/auth/login", json={"email": "active.intern.t29@gmail.com", "password": emp_pw}).status_code == 200
        # Intern isolation must deny TL/HR-only endpoints
        assert c_intern.get("/api/attendance/hr-monitor").status_code == 403

    with app.test_client() as c_hr:
        assert c_hr.post("/api/auth/login", json={"email": "active.hr.t29@gmail.com", "password": hr_pw}).status_code == 200
        assert c_hr.get("/api/attendance/hr-monitor").status_code == 200

