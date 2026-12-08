from tests.conftest import auth_header
from tests.settlement_fixtures import full_flow_project


def test_handovers_count_as_cash_out(client, users, db, client_row):
    full_flow_project(client, users, db, client_row)
    months = client.get("/api/cash/overview", headers=auth_header(users["manager"])).json()
    this_month = months[-1]
    assert this_month["handed_to_agents"] == 104
    assert this_month["cash_paid"] >= 104


def test_voided_handovers_do_not_count(client, users, db, client_row):
    project_id = full_flow_project(client, users, db, client_row)
    h = client.get(f"/api/projects/{project_id}/handovers", headers=auth_header(users["manager"])).json()[0]
    client.post(f"/api/projects/{project_id}/handovers/{h['id']}/void", json={"reason": "Wrong"},
                headers=auth_header(users["manager"]))
    months = client.get("/api/cash/overview", headers=auth_header(users["manager"])).json()
    assert months[-1]["handed_to_agents"] == 0
    assert months[-1]["cash_paid"] == 0
