"""Walk a payout through its approval stages, for tests that only need it approved."""

from tests.conftest import auth_header

# Who signs each stage in the standard ``users`` fixture.
STAGE_SIGNERS = {"Head of Finance": "manager", "CFO": "cfo", "CEO": "ceo"}


def approve_all_stages(client, users, approval_id: int) -> dict:
    """Submit the payout and approve every stage it needs, in order. Returns the approved payout."""
    res = client.post(f"/api/approvals/{approval_id}/submit", headers=auth_header(users["manager"]))
    assert res.status_code == 200, res.text
    body = res.json()
    for stage in body["stages"]:
        signer = users[STAGE_SIGNERS[stage["label"]]]
        res = client.post(f"/api/approvals/{approval_id}/decide", json={"approve": True}, headers=auth_header(signer))
        assert res.status_code == 200, res.text
        body = res.json()
    assert body["status"] == "Payment Ready", body["status"]
    return body
