import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient


@pytest.fixture
def client(monkeypatch):
    import myclaw.web.api as api

    app = FastAPI()
    app.add_api_route("/spaces/{space_id}", api.api_get_space, methods=["GET"])
    app.add_api_route("/spaces/{space_id}/members", api.api_add_member, methods=["POST"])
    app.add_api_route(
        "/spaces/{space_id}/members/{user_id}",
        api.api_remove_member,
        methods=["DELETE"],
    )
    return api, TestClient(app)


def test_missing_space_routes_return_http_404(client, monkeypatch):
    api, http = client
    monkeypatch.setattr(api, "get_space", lambda _space_id: None)

    assert http.get("/spaces/missing").status_code == 404
    assert http.post(
        "/spaces/missing/members",
        params={"user_id": "member", "role": "viewer", "added_by": "admin"},
    ).status_code == 404
    assert http.delete(
        "/spaces/missing/members/member", params={"removed_by": "admin"}
    ).status_code == 404


def test_space_member_permission_and_role_errors_are_http_responses(client, monkeypatch):
    api, http = client
    monkeypatch.setattr(api, "get_space", lambda _space_id: {"id": "space"})
    monkeypatch.setattr(api, "add_member", lambda *_args: False)
    monkeypatch.setattr(api, "remove_member", lambda *_args: False)

    denied = http.post(
        "/spaces/space/members",
        params={"user_id": "member", "role": "viewer", "added_by": "not-admin"},
    )
    invalid_role = http.post(
        "/spaces/space/members",
        params={"user_id": "member", "role": "root", "added_by": "admin"},
    )
    denied_remove = http.delete(
        "/spaces/space/members/member", params={"removed_by": "not-admin"}
    )

    assert denied.status_code == 403
    assert invalid_role.status_code == 422
    assert denied_remove.status_code == 403
