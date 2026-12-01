from datetime import datetime, timedelta, timezone
import logging
import secrets
from werkzeug.security import generate_password_hash

from auth.security import generate_jwt_token, hash_password, verify_password
from config import Config
from database.connection import DatabaseManager
from permissions.rbac import Role
from services.external_notification_service import ExternalNotificationService
from services.otp_service import OtpPurpose, OtpService


def _mock_email_success(monkeypatch):
    """Simulates successful SMTP dispatch in network-isolated tests while recording logs in mongomock."""
    def _fake_send_email(recipient_email, subject, body, recipient_id=None, category="GENERAL", idempotency_key=None, cc_email=None):
        return ExternalNotificationService.log_dispatch(
            "EMAIL",
            recipient_email,
            recipient_id,
            category,
            subject,
            body,
            "DELIVERED",
            provider_message_id="test_mock_smtp",
            idempotency_key=idempotency_key,
        )

    monkeypatch.setattr(ExternalNotificationService, "send_email", classmethod(lambda cls, *args, **kwargs: _fake_send_email(*args, **kwargs)))


def test_generate_otp_endpoint_removed_or_disabled(client, db):
    """Req 1: /generate-otp must be unavailable and must never set activation_otp or return OTPs."""
    assert DatabaseManager.is_mock() is True
    db.users.insert_one({
        "employee_id": "EMP-T28-01",
        "emp_id": "EMP-T28-01",
        "full_name": "Target Employee",
        "email": "target.t28@gmail.com",
        "personal_email": "target.t28@gmail.com",
        "role": Role.EMPLOYEE,
        "is_active": True,
        "is_email_verified": False,
        "account_status": "pending_activation",
        "password_hash": hash_password("InitialSecret@123"),
    })

    res_get = client.get("/generate-otp?emp_id=EMP-T28-01")
    res_post = client.post("/generate-otp", json={"emp_id": "EMP-T28-01"})

    assert res_get.status_code in (403, 404, 405, 410)
    assert res_post.status_code in (403, 404, 405, 410)
    for res in (res_get, res_post):
        body = res.get_json(silent=True) or {}
        assert "generated_otp" not in body

    user = db.users.find_one({"employee_id": "EMP-T28-01"})
    assert user.get("activation_otp") is None


def test_activation_otp_field_cannot_bypass_activation_or_password_reset(client, db):
    """Req 2: Legacy user.activation_otp field must never bypass OtpService in activation or password reset."""
    static_code = "654321"
    orig_pending_hash = hash_password("PendingPass@123")
    orig_active_hash = hash_password("ActivePass@123")

    db.users.insert_one({
        "employee_id": "EMP-T28-ACT",
        "full_name": "Pending User",
        "email": "pending.t28@gmail.com",
        "personal_email": "pending.t28@gmail.com",
        "role": Role.EMPLOYEE,
        "is_active": True,
        "is_email_verified": False,
        "account_status": "pending_activation",
        "activation_otp": static_code,
        "password_hash": orig_pending_hash,
    })
    db.users.insert_one({
        "employee_id": "EMP-T28-RST",
        "full_name": "Active User",
        "email": "active.t28@gmail.com",
        "personal_email": "active.t28@gmail.com",
        "role": Role.EMPLOYEE,
        "is_active": True,
        "is_email_verified": True,
        "account_status": "active",
        "activation_otp": static_code,
        "password_hash": orig_active_hash,
    })

    act_res = client.post("/api/auth/activate/complete", json={
        "employee_id": "EMP-T28-ACT",
        "gmail": "pending.t28@gmail.com",
        "otp": static_code,
        "password": "AttackerPassword@123",
    })
    assert act_res.status_code == 400
    pending_after = db.users.find_one({"employee_id": "EMP-T28-ACT"})
    assert pending_after["is_email_verified"] is False
    assert pending_after["password_hash"] == orig_pending_hash

    rst_res = client.post("/api/auth/reset-password", json={
        "identifier": "EMP-T28-RST",
        "otp": static_code,
        "new_password": "AttackerPassword@123",
    })
    assert rst_res.status_code == 400
    active_after = db.users.find_one({"employee_id": "EMP-T28-RST"})
    assert active_after["password_hash"] == orig_active_hash


def test_activation_enforces_hr_registered_email_and_blocks_missing_or_cross_account(client, db, monkeypatch):
    """C-1 hardening: Activation must strictly match HR-registered email on both request and complete steps."""
    monkeypatch.setenv("FLASK_ENV", "development")
    monkeypatch.setenv("DEV_OTP_MODE", "false")
    _mock_email_success(monkeypatch)

    # User with no HR-registered email must fail activation
    db.users.insert_one({
        "employee_id": "EMP-T28-NOEMAIL",
        "full_name": "No Email User",
        "role": Role.EMPLOYEE,
        "is_active": True,
        "is_email_verified": False,
        "account_status": "pending_activation",
    })
    no_email_res = client.post("/api/auth/activate/request-otp", json={
        "employee_id": "EMP-T28-NOEMAIL",
        "gmail": "attacker.t28@gmail.com",
    })
    assert no_email_res.status_code == 400

    # Cross-account attempt: OTP issued for attacker email on EMP-T28-ATT cannot activate EMP-T28-VICTIM
    db.users.insert_one({
        "employee_id": "EMP-T28-ATT",
        "full_name": "Attacker Pending",
        "email": "attacker.t28@gmail.com",
        "personal_email": "attacker.t28@gmail.com",
        "role": Role.EMPLOYEE,
        "is_active": True,
        "is_email_verified": False,
        "account_status": "pending_activation",
    })
    db.users.insert_one({
        "employee_id": "EMP-T28-VICTIM",
        "full_name": "Victim Pending",
        "email": "victim.t28@gmail.com",
        "personal_email": "victim.t28@gmail.com",
        "role": Role.EMPLOYEE,
        "is_active": True,
        "is_email_verified": False,
        "account_status": "pending_activation",
    })

    req_att = client.post("/api/auth/activate/request-otp", json={
        "employee_id": "EMP-T28-ATT",
        "gmail": "attacker.t28@gmail.com",
    })
    assert req_att.status_code == 200
    att_otp = OtpService.get_latest_otp_for_test("attacker.t28@gmail.com", OtpPurpose.ACTIVATION)
    assert att_otp is not None

    cross_res = client.post("/api/auth/activate/complete", json={
        "employee_id": "EMP-T28-VICTIM",
        "gmail": "attacker.t28@gmail.com",
        "otp": att_otp,
        "password": "HijackPassword@123",
    })
    assert cross_res.status_code == 400
    assert db.users.find_one({"employee_id": "EMP-T28-VICTIM"})["is_email_verified"] is False


def test_expired_otps_cannot_be_accepted(client, db):
    """Req 3: Expired OTPs must be rejected by OtpService, /activate/complete, and /reset-password."""
    now = datetime.now(timezone.utc)
    expired_code = "314159"

    db.users.insert_one({
        "employee_id": "EMP-T28-EXP1",
        "full_name": "Expired Activation User",
        "email": "exp.act@gmail.com",
        "personal_email": "exp.act@gmail.com",
        "role": Role.EMPLOYEE,
        "is_active": True,
        "is_email_verified": False,
        "account_status": "pending_activation",
    })
    db.users.insert_one({
        "employee_id": "EMP-T28-EXP2",
        "full_name": "Expired Reset User",
        "email": "exp.rst@gmail.com",
        "personal_email": "exp.rst@gmail.com",
        "role": Role.EMPLOYEE,
        "is_active": True,
        "is_email_verified": True,
        "account_status": "active",
        "password_hash": hash_password("KeepCurrent@123"),
    })

    for email, purpose in [("exp.act@gmail.com", OtpPurpose.ACTIVATION), ("exp.rst@gmail.com", OtpPurpose.PASSWORD_RESET)]:
        db.otp_tokens.insert_one({
            "email": email,
            "otp_hash": OtpService._hash_otp(expired_code),
            "purpose": purpose,
            "attempts": 0,
            "is_used": False,
            "created_at": now - timedelta(minutes=10),
            "last_sent_at": now - timedelta(minutes=10),
            "expires_at": now - timedelta(minutes=5),
        })

    ok_svc, msg_svc, _ = OtpService.verify_otp("exp.act@gmail.com", expired_code, OtpPurpose.ACTIVATION)
    assert ok_svc is False
    assert "expired" in msg_svc.lower()

    res_act = client.post("/api/auth/activate/complete", json={
        "employee_id": "EMP-T28-EXP1",
        "gmail": "exp.act@gmail.com",
        "otp": expired_code,
        "password": "ValidPassword@123",
    })
    assert res_act.status_code == 400
    assert "expired" in res_act.get_json()["error"].lower()

    res_rst = client.post("/api/auth/reset-password", json={
        "identifier": "exp.rst@gmail.com",
        "otp": expired_code,
        "new_password": "ValidPassword@123",
    })
    assert res_rst.status_code == 400
    assert "expired" in res_rst.get_json()["error"].lower()


def test_plaintext_passwords_rejected_in_verify_and_login(client, db):
    """Req 4: verify_password() and login must reject plaintext/invalid stored values and hash-as-password attempts."""
    argon_digest = hash_password("RealSecret@123")
    werkzeug_digest = generate_password_hash("RealSecret@123")

    assert verify_password("PlainTextStored@123", "PlainTextStored@123") is False
    assert verify_password(argon_digest, argon_digest) is False
    assert verify_password(werkzeug_digest, werkzeug_digest) is False
    assert verify_password("not-a-hash", "not-a-hash") is False
    assert verify_password("pass", None) is False  # type: ignore[arg-type]
    assert verify_password(None, argon_digest) is False  # type: ignore[arg-type]

    db.users.insert_one({
        "employee_id": "EMP-T28-PLAIN",
        "full_name": "Plaintext Stored User",
        "email": "plain.t28@gmail.com",
        "role": Role.EMPLOYEE,
        "is_active": True,
        "is_email_verified": True,
        "account_status": "active",
        "password_hash": "PlainTextStored@123",
    })
    res = client.post("/api/auth/login", json={
        "email": "plain.t28@gmail.com",
        "password": "PlainTextStored@123",
    })
    assert res.status_code == 401


def test_supported_argon2_and_werkzeug_hashes_still_authenticate(client, db):
    """Req 5: Valid Argon2 and Werkzeug hashes must still authenticate cleanly."""
    argon_pw = "ArgonValid@2026!"
    werkzeug_pw = "WerkzeugValid@2026!"

    argon_hash = hash_password(argon_pw)
    werkzeug_hash = generate_password_hash(werkzeug_pw)

    assert verify_password(argon_pw, argon_hash) is True
    assert verify_password("WrongPass@2026!", argon_hash) is False
    assert verify_password(werkzeug_pw, werkzeug_hash) is True
    assert verify_password("WrongPass@2026!", werkzeug_hash) is False

    db.users.insert_one({
        "employee_id": "EMP-T28-ARGON",
        "full_name": "Argon User",
        "email": "argon.t28@gmail.com",
        "role": Role.EMPLOYEE,
        "is_active": True,
        "is_email_verified": True,
        "account_status": "active",
        "password_hash": argon_hash,
    })
    db.users.insert_one({
        "employee_id": "EMP-T28-WKZ",
        "full_name": "Werkzeug User",
        "email": "wkz.t28@gmail.com",
        "role": Role.EMPLOYEE,
        "is_active": True,
        "is_email_verified": True,
        "account_status": "active",
        "password_hash": werkzeug_hash,
    })

    assert client.post("/api/auth/login", json={"email": "argon.t28@gmail.com", "password": argon_pw}).status_code == 200
    assert client.post("/api/auth/login", json={"email": "wkz.t28@gmail.com", "password": werkzeug_pw}).status_code == 200


def test_otps_absent_from_http_responses_when_dev_otp_mode_false_and_in_production(client, db, monkeypatch):
    """Req 6: OTPs must never appear in JSON responses when DEV_OTP_MODE=false or in production mode."""
    _mock_email_success(monkeypatch)
    OtpService._dev_latest_otps.clear()

    pending_user = {
        "employee_id": "EMP-T28-NODBG1",
        "full_name": "Pending NoDebug",
        "email": "pending.nodbg@gmail.com",
        "personal_email": "pending.nodbg@gmail.com",
        "role": Role.EMPLOYEE,
        "is_active": True,
        "is_email_verified": False,
        "account_status": "pending_activation",
    }
    active_user = {
        "employee_id": "EMP-T28-NODBG2",
        "full_name": "Active NoDebug",
        "email": "active.nodbg@gmail.com",
        "personal_email": "active.nodbg@gmail.com",
        "role": Role.EMPLOYEE,
        "is_active": True,
        "is_email_verified": True,
        "account_status": "active",
        "password_hash": hash_password("StrongPass@123"),
    }
    db.users.insert_one(pending_user)
    db.users.insert_one(active_user)
    token = generate_jwt_token(active_user)
    headers = {"Authorization": f"Bearer {token}"}

    now = datetime.now(timezone.utc)
    conf_tok = secrets.token_urlsafe(16)
    db.change_email_confirmations.insert_one({
        "token": conf_tok,
        "employee_id": "EMP-T28-NODBG2",
        "current_email": "active.nodbg@gmail.com",
        "created_at": now,
        "expires_at": now + timedelta(minutes=15),
    })

    for flask_env, dev_otp_mode in [("development", "false"), ("production", "true")]:
        monkeypatch.setenv("FLASK_ENV", flask_env)
        monkeypatch.setenv("DEV_OTP_MODE", dev_otp_mode)
        monkeypatch.setenv("ENABLE_DEV_ENDPOINTS", "true")
        assert Config.is_dev_otp_mode() is False
        db.otp_tokens.delete_many({})

        r1 = client.post("/api/auth/activate/request-otp", json={
            "employee_id": "EMP-T28-NODBG1",
            "gmail": "pending.nodbg@gmail.com",
        })
        r2 = client.post("/api/auth/forgot-password", json={"email": "active.nodbg@gmail.com"})
        r3 = client.post("/api/auth/change-password/request-otp", headers=headers)
        r4 = client.post("/api/auth/change-email/request-current-otp", headers=headers)
        r5 = client.post("/api/auth/change-email/request-new-otp", headers=headers, json={
            "new_email": "new.nodbg@gmail.com",
            "confirmation_token": conf_tok,
        })

        checks = [
            (r1, "pending.nodbg@gmail.com", OtpPurpose.ACTIVATION),
            (r2, "active.nodbg@gmail.com", OtpPurpose.PASSWORD_RESET),
            (r3, "active.nodbg@gmail.com", OtpPurpose.PASSWORD_CHANGE),
            (r4, "active.nodbg@gmail.com", OtpPurpose.EMAIL_CHANGE_CURRENT),
            (r5, "new.nodbg@gmail.com", OtpPurpose.EMAIL_CHANGE_NEW),
        ]
        for res, target_email, purpose in checks:
            assert res.status_code == 200
            data = res.get_json()
            assert "debug_otp" not in data
            assert "dev_otp" not in data
            assert "otp" not in data
            generated = OtpService.get_latest_otp_for_test(target_email, purpose)
            assert generated is not None
            assert generated not in res.get_data(as_text=True)
            assert OtpService.get_debug_otp(target_email, purpose) is None


def test_otps_never_printed_to_stdout_or_logs(db, monkeypatch, capsys, caplog):
    """Req 7: Plaintext OTP values must never appear in stdout, stderr, or application logs."""
    _mock_email_success(monkeypatch)
    OtpService._dev_latest_otps.clear()
    caplog.set_level(logging.DEBUG)

    scenarios = [
        ("development", "false", "nolog.devoff@gmail.com", OtpPurpose.ACTIVATION),
        ("development", "true", "nolog.devon@gmail.com", OtpPurpose.PASSWORD_RESET),
        ("production", "true", "nolog.prod@gmail.com", OtpPurpose.PASSWORD_CHANGE),
    ]
    for env_name, dev_flag, email, purpose in scenarios:
        monkeypatch.setenv("FLASK_ENV", env_name)
        monkeypatch.setenv("DEV_OTP_MODE", dev_flag)
        caplog.clear()
        capsys.readouterr()

        ok, msg = OtpService.generate_otp(email=email, purpose=purpose, employee_id="EMP-LOG-CHK")
        assert ok is True

        captured = capsys.readouterr()
        plain_otp = OtpService.get_latest_otp_for_test(email, purpose)
        assert plain_otp is not None and len(plain_otp) == 6

        assert plain_otp not in msg
        assert plain_otp not in captured.out
        assert plain_otp not in captured.err
        assert plain_otp not in caplog.text
        assert "[DEV TESTING] OTP:" not in captured.out


def test_cannot_retrieve_another_users_otp_via_debug_endpoint_or_service(client, db, monkeypatch):
    """Req 8: One user's OTP must never be retrievable via missing/different email or global fallback."""
    monkeypatch.setenv("FLASK_ENV", "development")
    monkeypatch.setenv("DEV_OTP_MODE", "true")
    monkeypatch.setenv("ENABLE_DEV_ENDPOINTS", "true")
    OtpService._dev_latest_otps.clear()

    ok, _ = OtpService.generate_otp(
        email="user.a@gmail.com",
        purpose=OtpPurpose.PASSWORD_RESET,
        employee_id="EMP-A",
    )
    assert ok is True
    assert not hasattr(OtpService, "_last_generated_otp")

    # No email query param must be rejected (no cross-user enumeration of _dev_latest_otps)
    res_no_email = client.get("/api/auth/dev-current-otp")
    assert res_no_email.status_code == 400

    # Different user's email must never receive User A's OTP
    res_other = client.get("/api/auth/dev-current-otp?email=user.b@gmail.com&purpose=PASSWORD_RESET")
    assert res_other.status_code == 404
    assert OtpService.get_debug_otp() is None
    assert OtpService.get_debug_otp(email="user.b@gmail.com", purpose=OtpPurpose.PASSWORD_RESET) is None

    # Legitimate dev lookup for User A returns User A's OTP only in strict dev mode
    res_self = client.get("/api/auth/dev-current-otp?email=user.a@gmail.com&purpose=PASSWORD_RESET")
    assert res_self.status_code == 200
    assert res_self.get_json()["email"] == "user.a@gmail.com"


def test_inactive_deactivated_and_offboarded_accounts_cannot_reset_password(client, db, monkeypatch):
    """Req 9: Inactive, deactivated, offboarded, and unactivated accounts must be rejected on password reset."""
    _mock_email_success(monkeypatch)
    now = datetime.now(timezone.utc)
    valid_otp = "246810"

    cases = [
        ("EMP-T28-INACT1", "inact1@gmail.com", {"is_active": False, "is_email_verified": True, "account_status": "active"}),
        ("EMP-T28-INACT2", "inact2@gmail.com", {"is_active": True, "status": "deactivated", "is_email_verified": True, "account_status": "active"}),
        ("EMP-T28-INACT3", "inact3@gmail.com", {"is_active": True, "status": "offboarded", "is_email_verified": True, "account_status": "active"}),
        ("EMP-T28-INACT4", "inact4@gmail.com", {"is_active": True, "is_email_verified": False, "account_status": "pending_activation"}),
    ]

    for emp_id, email, flags in cases:
        orig_hash = hash_password("OriginalPass@123")
        doc = {
            "employee_id": emp_id,
            "full_name": f"Test {emp_id}",
            "email": email,
            "personal_email": email,
            "role": Role.EMPLOYEE,
            "password_hash": orig_hash,
            **flags,
        }
        db.users.insert_one(doc)
        db.otp_tokens.insert_one({
            "email": email,
            "otp_hash": OtpService._hash_otp(valid_otp),
            "purpose": OtpPurpose.PASSWORD_RESET,
            "attempts": 0,
            "is_used": False,
            "created_at": now,
            "last_sent_at": now,
            "expires_at": now + timedelta(minutes=5),
        })

        fp_res = client.post("/api/auth/forgot-password", json={"email": email})
        assert fp_res.status_code == 403

        rst_res = client.post("/api/auth/reset-password", json={
            "identifier": email,
            "otp": valid_otp,
            "new_password": "AttemptedReset@123",
        })
        assert rst_res.status_code == 403
        assert db.users.find_one({"employee_id": emp_id})["password_hash"] == orig_hash

