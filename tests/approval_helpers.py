"""Walk a payout through its approval stages, for tests that only need it approved."""

from app.models import PaymentApproval, User, UserRole
from tests.conftest import SessionLocal, _make_user, auth_header

# Who signs each stage in the standard ``users`` fixture.
STAGE_SIGNERS = {"OM": "coordinator", "CM": "compliance", "Head of Finance": "manager", "CFO": "cfo", "Admin": "ceo"}
SECOND_HEAD_OF_FINANCE_EMAIL = "manager2@optiminastic.com"


def second_user(role: UserRole, email: str) -> User:
    """Another user with ``role``, for a stage whose usual signer raised the payout (maker-checker)."""
    with SessionLocal() as session:
        user = session.query(User).filter(User.email == email).first()
        if user is None:
            user = _make_user(session, email, role)
        session.expunge(user)
        return user


def second_head_of_finance() -> User:
    """Another Finance Manager, for payouts the standard manager raised (maker-checker)."""
    return second_user(UserRole.FINANCE_MANAGER, SECOND_HEAD_OF_FINANCE_EMAIL)


def _signer(users, label: str, approval_id: int) -> User:
    signer = users[STAGE_SIGNERS[label]]
    with SessionLocal() as session:
        raised_by = session.get(PaymentApproval, approval_id).requested_by_id
    if raised_by != signer.id:
        return signer
    return second_user(signer.role, f"second-{STAGE_SIGNERS[label]}@optiminastic.com")


def approve_all_stages(client, users, approval_id: int) -> dict:
    """Submit the payout and approve every stage it needs, in order. Returns the approved payout."""
    res = client.post(f"/api/approvals/{approval_id}/submit", headers=auth_header(users["manager"]))
    assert res.status_code == 200, res.text
    body = res.json()
    for stage in body["stages"]:
        signer = _signer(users, stage["label"], approval_id)
        res = client.post(f"/api/approvals/{approval_id}/decide", json={"approve": True}, headers=auth_header(signer))
        assert res.status_code == 200, res.text
        body = res.json()
    assert body["status"] == "Payment Ready", body["status"]
    return body
