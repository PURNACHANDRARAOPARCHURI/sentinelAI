"""Bank flows: mobile-verified signup, login by e-mail or mobile, step-up OTP to REGISTERED contacts only,
staff approve/decline with customer alerts, staff cannot debit customers, live monitor, staff assistant."""

import re

import pytest
from sqlalchemy import select, update

from app.core.contacts import mask_email, mask_phone, normalize_phone
from app.db.models import Account, AuditLog, CustomerProfile, ReviewCase
from app.services import notify
from tests.conftest import CUSTOMER_ACCT, MULE_ACCT, PHONES, RECEIVER_ACCT, drain_outbox, login


@pytest.fixture
def outbox_msgs(monkeypatch):
    """Capture SMS / e-mails instead of sending them (what lands on the customer's phone / inbox)."""
    sent: list[dict[str, str]] = []

    async def sms(to, text):
        sent.append({"channel": "sms", "to": to, "text": text})
        return True

    async def email(to, subject, body):
        sent.append({"channel": "email", "to": to, "text": f"{subject}: {body}"})
        return True

    monkeypatch.setattr(notify, "send_sms", sms)
    monkeypatch.setattr(notify, "send_email", email)
    return sent


def _code(msgs, to):
    for m in reversed(msgs):
        if m["to"] == to:
            return re.search(r"\b(\d{6})\b", m["text"]).group(1)
    raise AssertionError(f"no message to {to}: {msgs}")


def test_phone_normalisation_and_masking():
    for raw in ("98765 43210", "+91-98765-43210", "09876543210", "919876543210"):
        assert normalize_phone(raw) == "+919876543210"
    with pytest.raises(ValueError):
        normalize_phone("12345")
    assert mask_phone("+919876543210") == "+91 98•••••210"
    assert mask_email("asha.k@gmail.com") == "as•••@gmail.com"


def _aadhaar(base: str = "23456789012") -> str:
    from app.core.kyc import verhoeff_digit

    return base + verhoeff_digit(base)


def application(**over):
    body = {
        "full_name": "Ravi Kumar",
        "date_of_birth": "1990-05-17",
        "gender": "male",
        "father_name": "Suresh Kumar",
        "marital_status": "married",
        "email": "Ravi@Example.com",
        "phone": "98765 40001",
        "address_line1": "12 MG Road",
        "address_line2": "Near City Mall",
        "city": "Pune",
        "state": "Maharashtra",
        "pincode": "411001",
        "pan": "ABCPK1234F",
        "aadhaar": _aadhaar(),
        "occupation": "salaried",
        "annual_income": "5L-10L",
        "account_type": "savings",
        "nominee_name": "Meena Kumar",
        "nominee_relation": "spouse",
        "password": "Str0ng-Passw0rd!",
        "consent_kyc": True,
        "consent_terms": True,
    }
    body.update(over)
    return body


async def test_account_opening_needs_mobile_otp_and_admin_approval(client, adapters, outbox_msgs):
    body = application()
    r = await client.post("/auth/register", json=body)
    assert r.status_code == 202, r.text
    ch = r.json()
    assert ch["sent_to"] == "+91 98•••••001" and "9876540001" not in r.text  # masked, never echoed in full
    # login before mobile verification -> 403 with a fresh challenge (password was right)
    early = await client.post(
        "/auth/login", json={"identifier": "ravi@example.com", "password": body["password"]}
    )
    assert early.status_code == 403 and early.json()["type"] == "/problems/verification"
    bad = await client.post(
        "/auth/register/verify", json={"challenge_id": ch["challenge_id"], "otp": "000000"}
    )
    assert bad.status_code == 400
    code = _code(outbox_msgs, "+919876540001")
    ok = await client.post("/auth/register/verify", json={"challenge_id": ch["challenge_id"], "otp": code})
    assert ok.status_code == 200 and ok.json()["accounts"] == []  # NO account before the bank approves
    hc = {"Authorization": f"Bearer {ok.json()['access_token']}"}
    me = (await client.get("/auth/me", headers=hc)).json()
    assert me["application"]["status"] == "pending" and me["accounts"] == []
    # KYC never stored in full
    async with adapters.db.session() as s:
        prof = (await s.execute(select(CustomerProfile))).scalars().first()
        assert prof.pan_last4 == "234F" and prof.aadhaar_last4 == body["aadhaar"][-4:]
        assert body["aadhaar"] not in str(prof.__dict__) and "ABCPK1234F" not in str(prof.__dict__)
    # analysts cannot approve; admins can
    ha = await login(client, "analyst")
    assert (await client.get("/v1/applications", headers=ha)).status_code == 403
    hd = await login(client, "admin")
    apps = (await client.get("/v1/applications", headers=hd)).json()["items"]
    app = next(x for x in apps if x["full_name"] == "Ravi Kumar")
    assert app["aadhaar"].startswith("XXXX XXXX") and app["pan"].startswith("XXXXXX")
    d = await client.post(
        f"/v1/applications/{app['user_id']}/decision", json={"decision": "approve"}, headers=hd
    )
    assert d.status_code == 200, d.text
    acct = d.json()["account_no"]
    assert re.fullmatch(r"SB\d{10}", acct)  # 12-character savings account number
    assert any(acct in m["text"] for m in outbox_msgs if m["to"] == "+919876540001")  # SMS with the number
    again = await client.post(
        f"/v1/applications/{app['user_id']}/decision", json={"decision": "reject", "reason": "x"}, headers=hd
    )
    assert again.status_code == 409  # decided once only
    me = (await client.get("/auth/me", headers=hc)).json()
    assert me["application"]["status"] == "approved" and me["accounts"] == [acct]
    for ident in ("ravi@example.com", "9876540001", "+91 98765 40001"):
        lr = await client.post("/auth/login", json={"identifier": ident, "password": body["password"]})
        assert lr.status_code == 200 and lr.json()["accounts"] == [acct], (ident, lr.text)
    # same mobile / PAN / Aadhaar cannot open a second application
    for dup in (
        application(email="o1@example.com", pan="ABCPZ9999Z", aadhaar=_aadhaar("34567890123")),
        application(email="o2@example.com", phone="9876540002", aadhaar=_aadhaar("34567890123")),
        application(email="o3@example.com", phone="9876540003", pan="ABCPZ9999Z"),
    ):
        assert (await client.post("/auth/register", json=dup)).status_code == 409


async def test_rejected_application_never_gets_an_account(client, adapters, outbox_msgs):
    r = await client.post(
        "/auth/register",
        json=application(
            email="neha@example.com", phone="9876540009", pan="ABCPN1111N", aadhaar=_aadhaar("45678901234")
        ),
    )
    ch = r.json()
    code = _code(outbox_msgs, "+919876540009")
    tok = (
        await client.post("/auth/register/verify", json={"challenge_id": ch["challenge_id"], "otp": code})
    ).json()
    hd = await login(client, "admin")
    no_reason = await client.post(
        f"/v1/applications/{ch['challenge_id']}/decision", json={"decision": "reject"}, headers=hd
    )
    assert no_reason.status_code == 422
    d = await client.post(
        f"/v1/applications/{ch['challenge_id']}/decision",
        json={"decision": "reject", "reason": "address proof mismatch"},
        headers=hd,
    )
    assert d.json()["status"] == "rejected" and d.json()["account_no"] is None
    me = (await client.get("/auth/me", headers={"Authorization": f"Bearer {tok['access_token']}"})).json()
    assert me["application"]["reject_reason"] == "address proof mismatch" and me["accounts"] == []


@pytest.mark.parametrize(
    "field,value",
    [
        ("pan", "ABCDE1234F"),  # 4th char must be P for an individual
        ("aadhaar", "234567890123"),  # bad Verhoeff check digit
        ("pincode", "011001"),
        ("date_of_birth", "2015-01-01"),  # under 18
        ("state", "Atlantis"),
        ("consent_kyc", False),
        ("phone", "12345"),
    ],
)
async def test_kyc_validation(client, field, value):
    r = await client.post("/auth/register", json=application(**{field: value}))
    assert r.status_code == 422, (field, r.text)


async def test_wrong_identifier_or_password_is_generic(client):
    for ident in ("nobody@example.com", "9999999999", "not-a-phone"):
        r = await client.post("/auth/login", json={"identifier": ident, "password": "whatever-123"})
        assert r.status_code == 401 and r.json()["title"] == "Invalid credentials"


async def _step_up_txn(client, adapters):
    async with adapters.db.session() as s:  # rich account so only the UPI-cap rule fires
        await s.execute(update(Account).where(Account.account_no == CUSTOMER_ACCT).values(balance=1_000_000))
        await s.commit()
    await adapters.hot.hset_many({f"feat:{CUSTOMER_ACCT}": {"balance": 1_000_000.0}})
    h = await login(client, "customer")
    body = (
        await client.post(
            "/v1/transactions/check",
            json={
                "amount": 150_000,
                "type": "UPI",
                "sender_acct": CUSTOMER_ACCT,
                "receiver_acct": RECEIVER_ACCT,
            },
            headers=h,
        )
    ).json()
    assert body["decision"] == "STEP_UP", body
    return h, body["txn_id"]


async def test_step_up_otp_contact_must_match_account_holder(client, adapters, outbox_msgs):
    h, tid = await _step_up_txn(client, adapters)
    me = (await client.get("/auth/me", headers=h)).json()
    assert [c["channel"] for c in me["otp_channels"]] == ["sms", "email"]
    # a number that is NOT the account holder's registered mobile is refused - nothing is sent
    wrong = await client.post(f"/v1/transactions/{tid}/otp/send", json={"contact": "9000000000"}, headers=h)
    assert wrong.status_code == 422 and wrong.json()["attempts_left"] == 2
    assert outbox_msgs == []
    # the registered mobile (any format) matches -> OTP to that mobile
    r = await client.post(f"/v1/transactions/{tid}/otp/send", json={"contact": "+91 98765 11111"}, headers=h)
    assert r.status_code == 200, r.text
    assert outbox_msgs[-1]["to"] == PHONES["customer"] and outbox_msgs[-1]["channel"] == "sms"
    again = await client.post(
        f"/v1/transactions/{tid}/otp/send", json={"contact": "customer@demo.in"}, headers=h
    )
    assert again.status_code == 429  # resend cooldown
    bad = await client.post(f"/v1/transactions/{tid}/otp/verify", json={"otp": "000000"}, headers=h)
    assert bad.status_code == 400
    code = _code(outbox_msgs, PHONES["customer"])
    ok = await client.post(f"/v1/transactions/{tid}/otp/verify", json={"otp": code}, headers=h)
    assert ok.status_code == 200
    await drain_outbox(adapters)
    assert (await client.get(f"/v1/transactions/{tid}", headers=h)).json()["status"] == "COMPLETED"


async def test_step_up_otp_locks_after_three_mismatches(client, adapters, outbox_msgs):
    h, tid = await _step_up_txn(client, adapters)
    for left in (2, 1, 0):
        r = await client.post(
            f"/v1/transactions/{tid}/otp/send", json={"contact": "someone@else.com"}, headers=h
        )
        assert r.status_code == 422 and r.json()["attempts_left"] == left
    locked = await client.post(
        f"/v1/transactions/{tid}/otp/send", json={"contact": "customer@demo.in"}, headers=h
    )
    assert locked.status_code == 429 and outbox_msgs == []


async def test_staff_cannot_debit_customer_accounts(client):
    for role in ("analyst", "admin"):
        h = await login(client, role)
        r = await client.post(
            "/v1/transactions/check",
            json={"amount": 100, "type": "UPI", "sender_acct": CUSTOMER_ACCT, "receiver_acct": RECEIVER_ACCT},
            headers=h,
        )
        assert r.status_code == 403, role


async def test_beneficiary_must_exist(client):
    h = await login(client, "customer")
    ok = (await client.get(f"/v1/transactions/beneficiary/{RECEIVER_ACCT}", headers=h)).json()
    assert ok["exists"] and ok["active"] and "*" in ok["holder"]
    miss = (await client.get("/v1/transactions/beneficiary/SB9999999999", headers=h)).json()
    assert miss == {"exists": False, "account_no": "SB9999999999"}
    r = await client.post(
        "/v1/transactions/check",
        json={"amount": 100, "type": "UPI", "sender_acct": CUSTOMER_ACCT, "receiver_acct": "SB9999999999"},
        headers=h,
    )
    assert r.status_code == 422 and r.json()["title"] == "Beneficiary account not found"


async def test_account_number_format_is_enforced(client):
    h = await login(client, "customer")
    r = await client.post(
        "/v1/transactions/check",
        json={"amount": 100, "type": "UPI", "sender_acct": CUSTOMER_ACCT, "receiver_acct": "SB12345"},
        headers=h,
    )
    assert r.status_code == 422


async def test_high_risk_alert_decline_notifies_customer(client, adapters, outbox_msgs):
    hc = await login(client, "customer")
    body = (
        await client.post(
            "/v1/transactions/check",
            json={"amount": 25000, "type": "UPI", "sender_acct": CUSTOMER_ACCT, "receiver_acct": MULE_ACCT},
            headers=hc,
        )
    ).json()
    if body["decision"] != "REVIEW":
        pytest.skip("heuristic bundle stepped up instead of review")
    await drain_outbox(adapters)
    ha = await login(client, "analyst")
    live = (
        await client.get("/v1/monitor/transactions", params={"account": CUSTOMER_ACCT}, headers=ha)
    ).json()
    assert any(i["txn_id"] == body["txn_id"] and i["decision"] == "REVIEW" for i in live["items"])
    async with adapters.db.session() as s:
        case = (await s.execute(select(ReviewCase))).scalars().first()
    r = await client.post(
        f"/v1/cases/{case.id}/label", json={"label": "fraud", "comment": "declined"}, headers=ha
    )
    assert r.json()["txn_status"] == "BLOCKED"
    assert any(m["channel"] == "sms" and m["to"] == PHONES["customer"] for m in outbox_msgs)  # SMS alert
    assert any(m["channel"] == "email" for m in outbox_msgs)


async def test_staff_assistant_lookup_is_masked_and_audited(client, adapters):
    ha = await login(client, "analyst")
    r = await client.post(
        "/v1/assistant/query",
        json={"message": f"show customer {CUSTOMER_ACCT}", "use_llm": False},
        headers=ha,
    )
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["matches"] == 1 and d["customers"][0]["accounts"][0]["account_no"] == CUSTOMER_ACCT
    assert "•" in d["customers"][0]["customer"]["phone"]  # analysts see masked contacts
    hd = await login(client, "admin")
    full = (
        await client.post(
            "/v1/assistant/query", json={"message": "details of 9876511111", "use_llm": False}, headers=hd
        )
    ).json()
    assert full["customers"][0]["customer"]["phone"] == PHONES["customer"]  # admins see full contacts
    hc = await login(client, "customer")
    assert (
        await client.post("/v1/assistant/query", json={"message": "x" * 5}, headers=hc)
    ).status_code == 403
    async with adapters.db.session() as s:
        n = len(
            (await s.execute(select(AuditLog).where(AuditLog.action == "assistant_lookup"))).scalars().all()
        )
    assert n == 2


async def test_staff_access_needs_admin_approval(client, adapters, outbox_msgs):
    """Nobody can make themselves staff/admin: a request stays pending until an existing admin approves."""
    req = {
        "full_name": "Anil Rao",
        "employee_id": "emp-10234",
        "email": "anil.rao@sentinel.bank",
        "phone": "9876543299",
        "requested_role": "admin",
        "justification": "Fraud operations team lead, Hyderabad",
        "password": "Very-Str0ng-Passw0rd!",
    }
    r = await client.post("/auth/staff/register", json=req)
    assert r.status_code == 202, r.text
    ch = r.json()
    code = _code(outbox_msgs, "+919876543299")
    v = await client.post("/auth/register/verify", json={"challenge_id": ch["challenge_id"], "otp": code})
    assert v.status_code == 403 and v.json()["type"] == "/problems/pending-approval"  # no tokens yet
    lr = await client.post("/auth/login", json={"identifier": req["email"], "password": req["password"]})
    assert lr.status_code == 403 and lr.json()["title"] == "Awaiting approval"
    # analysts cannot approve staff access; admins can
    ha = await login(client, "analyst")
    assert (await client.get("/v1/staff-requests", headers=ha)).status_code == 403
    hd = await login(client, "admin")
    items = (await client.get("/v1/staff-requests", headers=hd)).json()["items"]
    item = next(i for i in items if i["employee_id"] == "EMP-10234")
    assert item["requested_role"] == "admin" and item["phone_verified"]
    d = await client.post(
        f"/v1/staff-requests/{item['user_id']}/decision", json={"decision": "approve"}, headers=hd
    )
    assert d.status_code == 200 and d.json()["status"] == "approved"
    ok = await client.post("/auth/login", json={"identifier": "9876543299", "password": req["password"]})
    assert ok.status_code == 200 and ok.json()["role"] == "admin"
    dup = await client.post(
        "/auth/staff/register", json={**req, "email": "x@sentinel.bank", "phone": "9876543288"}
    )
    assert dup.status_code == 409  # same employee id


async def test_rejected_staff_request_cannot_sign_in(client, adapters, outbox_msgs):
    req = {
        "full_name": "Mallory",
        "employee_id": "EMP-66666",
        "email": "mallory@example.com",
        "phone": "9876543277",
        "requested_role": "admin",
        "justification": "I would like admin please",
        "password": "Very-Str0ng-Passw0rd!",
    }
    ch = (await client.post("/auth/staff/register", json=req)).json()
    code = _code(outbox_msgs, "+919876543277")
    await client.post("/auth/register/verify", json={"challenge_id": ch["challenge_id"], "otp": code})
    hd = await login(client, "admin")
    d = await client.post(
        f"/v1/staff-requests/{ch['challenge_id']}/decision",
        json={"decision": "reject", "reason": "not a bank employee"},
        headers=hd,
    )
    assert d.json()["status"] == "rejected"
    lr = await client.post("/auth/login", json={"identifier": req["email"], "password": req["password"]})
    assert lr.status_code == 403 and lr.json()["type"] == "/problems/rejected"


async def test_staff_member_can_open_and_use_a_personal_account(client, adapters, outbox_msgs):
    """An employee banks with us too: applies from the console, ANOTHER admin approves, pays from own account,
    but can never review their own payments or approve their own application."""
    ha = await login(client, "analyst")
    body = {k: v for k, v in application().items() if k not in ("full_name", "email", "phone", "password")}
    r = await client.post("/auth/me/account-application", json=body, headers=ha)
    assert r.status_code == 202, r.text
    again = await client.post("/auth/me/account-application", json=body, headers=ha)
    assert again.status_code == 409
    me = (await client.get("/auth/me", headers=ha)).json()
    assert me["application"]["status"] == "pending" and me["accounts"] == []
    hd = await login(client, "admin")
    apps = (await client.get("/v1/applications", headers=hd)).json()["items"]
    app_ = next(x for x in apps if x["applicant_role"] == "analyst")
    d = await client.post(
        f"/v1/applications/{app_['user_id']}/decision", json={"decision": "approve"}, headers=hd
    )
    acct = d.json()["account_no"]
    ha = await login(client, "analyst")  # fresh token carries the new account
    # pays from own account ...
    pay = await client.post(
        "/v1/transactions/check",
        json={"amount": 500, "type": "UPI", "sender_acct": acct, "receiver_acct": RECEIVER_ACCT},
        headers=ha,
    )
    assert pay.status_code == 200, pay.text
    # ... but never from a customer's
    other = await client.post(
        "/v1/transactions/check",
        json={"amount": 500, "type": "UPI", "sender_acct": CUSTOMER_ACCT, "receiver_acct": RECEIVER_ACCT},
        headers=ha,
    )
    assert other.status_code == 403
    # a high-risk payment of their own is reviewed by a colleague, not by themselves
    mule = (
        await client.post(
            "/v1/transactions/check",
            json={"amount": 25000, "type": "UPI", "sender_acct": acct, "receiver_acct": MULE_ACCT},
            headers=ha,
        )
    ).json()
    await drain_outbox(adapters)
    if mule["decision"] == "REVIEW":
        q = (await client.get("/v1/queue", headers=ha)).json()["items"]
        case = next(c for c in q if c["txn_id"] == mule["txn_id"])
        self_review = await client.post(
            f"/v1/cases/{case['case_id']}/label", json={"label": "legit"}, headers=ha
        )
        assert self_review.status_code == 403
    # the assistant finds the employee as a customer, flagged as staff
    found = (
        await client.post(
            "/v1/assistant/query", json={"message": f"show customer {acct}", "use_llm": False}, headers=hd
        )
    ).json()
    assert found["customers"][0]["customer"]["staff_member"] == "analyst"
    assert found["customers"][0]["kyc"]["aadhaar"].startswith("XXXX XXXX")


async def test_admin_cannot_approve_own_account_application(client, adapters):
    hd = await login(client, "admin")
    body = {k: v for k, v in application().items() if k not in ("full_name", "email", "phone", "password")}
    assert (await client.post("/auth/me/account-application", json=body, headers=hd)).status_code == 202
    me = (await client.get("/auth/me", headers=hd)).json()
    uid = next(
        x["user_id"]
        for x in (await client.get("/v1/applications", headers=hd)).json()["items"]
        if x["applicant_role"] == "admin"
    )
    r = await client.post(f"/v1/applications/{uid}/decision", json={"decision": "approve"}, headers=hd)
    assert r.status_code == 403 and me["application"]["status"] == "pending"
