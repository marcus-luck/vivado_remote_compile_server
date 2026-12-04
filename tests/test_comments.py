"""Tests of the comments on builds: rules, JSON API and front end routes."""

import sys

from fastapi import testclient
import pytest

from buildserver import api
from buildserver import comments
from buildserver import config
from buildserver import db
from buildserver import storage

ADMIN = "admin@example.com"
DEV = "dev@team.example.com"
EVE = "eve@team.example.com"


@pytest.fixture
def env(tmp_path, auth_settings, sign_in):
    """Provides the database and clients signed in as admin, dev and eve."""
    settings = config.Settings(
        data_dir=tmp_path,
        build_command=[sys.executable, "build.py", "{name}"],
        build_script="build.py",
        artifact_dir="out/{name}",
    )
    app = api.create_app(settings, auth_settings)
    clients = {}
    for email in (ADMIN, DEV, EVE):
        clients[email] = testclient.TestClient(app)
        sign_in(clients[email], email)
    database = db.Database(storage.Storage(tmp_path).db_path)
    return database, clients


def dev_build(database: db.Database, name: str = "fw_v1") -> str:
    """Queues a build as dev and returns its id."""
    build_id = f"build_{name}"
    database.create(build_id, name, "pkg.zip", DEV)
    return build_id


def post(client, build_id: str, body: str):
    return client.post(f"/api/builds/{build_id}/comments", json={"body": body})


def test_author_adds_edits_and_deletes_a_comment(env):
    database, clients = env
    dev = clients[DEV]
    build_id = dev_build(database)

    resp = post(dev, build_id, "  timing met\r\nat 250 MHz \n")
    assert resp.status_code == 201
    comment = resp.json()
    assert comment["body"] == "timing met\nat 250 MHz"
    assert comment["author"] == DEV and comment["edited_at"] is None
    assert dev.get(f"/api/builds/{build_id}").json()["comment_count"] == 1
    assert dev.get("/api/builds").json()[0]["comment_count"] == 1

    url = f"/api/builds/{build_id}/comments/{comment['id']}"
    edited = dev.patch(url, json={"body": "timing met at 300 MHz"}).json()
    assert edited["body"] == "timing met at 300 MHz" and edited["edited_at"]
    listed = dev.get(f"/api/builds/{build_id}/comments").json()
    assert [c["body"] for c in listed] == ["timing met at 300 MHz"]

    assert dev.delete(url).status_code == 204
    assert dev.delete(url).status_code == 404
    assert dev.get(f"/api/builds/{build_id}/comments").json() == []
    assert dev.get(f"/api/builds/{build_id}").json()["comment_count"] == 0


def test_only_the_author_edits_and_an_admin_also_deletes(env):
    database, clients = env
    dev, admin = clients[DEV], clients[ADMIN]
    build_id = dev_build(database)
    devs = post(dev, build_id, "from dev").json()
    admins = post(admin, build_id, "from admin").json()
    base = f"/api/builds/{build_id}/comments"

    for client, comment in ((admin, devs), (dev, admins)):
        url = f"{base}/{comment['id']}"
        assert client.patch(url, json={"body": "x"}).status_code == 403
    assert dev.delete(f"{base}/{admins['id']}").status_code == 403
    assert admin.delete(f"{base}/{devs['id']}").status_code == 204
    assert [c["body"] for c in dev.get(base).json()] == ["from admin"]


def test_strangers_neither_see_nor_comment(env):
    database, clients = env
    eve = clients[EVE]
    build_id = dev_build(database)
    comment = post(clients[DEV], build_id, "private").json()
    base = f"/api/builds/{build_id}/comments"
    url = f"{base}/{comment['id']}"

    assert eve.get(base).status_code == 404
    assert post(eve, build_id, "hi").status_code == 404
    assert eve.patch(url, json={"body": "x"}).status_code == 404
    assert eve.delete(url).status_code == 404
    assert eve.get(f"/ui/builds/{build_id}/comments").status_code == 404
    assert database.get_comment(comment["id"])["body"] == "private"


def test_comment_text_is_checked(env):
    database, clients = env
    dev = clients[DEV]
    build_id = dev_build(database)
    assert post(dev, build_id, " \n ").status_code == 422
    too_long = "x" * (comments.MAX_BODY_CHARS + 1)
    assert post(dev, build_id, too_long).status_code == 422
    longest = "x" * comments.MAX_BODY_CHARS
    assert post(dev, build_id, longest).status_code == 201

    comment = post(dev, build_id, "ok").json()
    url = f"/api/builds/{build_id}/comments/{comment['id']}"
    assert dev.patch(url, json={"body": ""}).status_code == 422
    assert database.get_comment(comment["id"])["body"] == "ok"


def test_a_comment_belongs_to_its_build(env):
    database, clients = env
    dev = clients[DEV]
    first, second = dev_build(database, "first"), dev_build(database, "second")
    comment = post(dev, first, "on first").json()
    url = f"/api/builds/{second}/comments/{comment['id']}"
    assert dev.patch(url, json={"body": "x"}).status_code == 404
    assert dev.delete(url).status_code == 404
    assert dev.get(f"/api/builds/{second}/comments").json() == []


def test_comments_go_with_the_build_not_with_the_author(env):
    database, clients = env
    admin = clients[ADMIN]
    build_id = dev_build(database)
    post(clients[DEV], build_id, "kept").json()

    dev_id = database.get_user_by_email(DEV)["id"]
    assert admin.delete(f"/api/users/{dev_id}").status_code == 204
    comments_url = f"/api/builds/{build_id}/comments"
    assert [c["author"] for c in admin.get(comments_url).json()] == [DEV]

    assert admin.delete(f"/api/builds/{build_id}").status_code == 204
    assert database.list_comments(build_id) == []
    assert database.add_comment(build_id, ADMIN, "too late") is None


def test_ui_comments_row(env):
    database, clients = env
    dev, admin = clients[DEV], clients[ADMIN]
    build_id = dev_build(database)
    row = f"/ui/builds/{build_id}/comments"

    table = dev.get("/ui/builds").text
    assert f'id="comments-{build_id}"' in table and "hx-preserve" in table
    assert "Comments</button>" in table and "💬" not in table
    assert "No comments yet." in dev.get(row).text

    resp = dev.post(row, data={"body": "<b>bold</b>"})
    assert resp.status_code == 200 and resp.headers["HX-Trigger"] == "refresh"
    assert (
        "&lt;b&gt;bold&lt;/b&gt;" in resp.text and "Edit</button>" in resp.text
    )
    assert "💬 1" in dev.get("/ui/builds").text
    comment_id = database.list_comments(build_id)[0]["id"]

    resp = dev.post(row, data={"body": " "})
    assert resp.status_code == 200 and "HX-Trigger" not in resp.headers
    assert "comment is empty" in resp.text

    # Admins delete but do not edit other people's comments.
    shown = admin.get(row).text
    assert "Edit</button>" not in shown and "Delete</button>" in shown
    assert f'hx-post="ui/builds/{build_id}/comments"' in shown
    assert "/edit" not in admin.get(f"{row}?edit={comment_id}").text

    form = dev.get(f"{row}?edit={comment_id}").text
    assert f"comments/{comment_id}/edit" in form
    resp = dev.post(f"{row}/{comment_id}/edit", data={"body": ""})
    assert "comment is empty" in resp.text
    assert f"comments/{comment_id}/edit" in resp.text
    resp = dev.post(f"{row}/{comment_id}/edit", data={"body": "plain"})
    assert "plain" in resp.text and "edited" in resp.text

    resp = admin.post(f"{row}/{comment_id}/delete")
    assert resp.headers["HX-Trigger"] == "refresh"
    assert "No comments yet." in resp.text
    assert "💬" not in dev.get("/ui/builds").text
