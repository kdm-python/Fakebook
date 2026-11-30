import time
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from backend.main import app, run_manager


client = TestClient(app, base_url="http://miltoncross.localhost:8000")
test_school_client = TestClient(app, base_url="http://school-test.localhost:8000")


@pytest.fixture(scope="module", autouse=True)
def running_app():
    with client, test_school_client:
        yield


HEADERS = {"X-Exercise-Request": "1"}


def start(client: TestClient, exercise_id: str, request_id: str | None = None) -> str:
    client.get("/api/exercises")
    response = client.post(
        "/api/runs",
        json={"exercise_id": exercise_id, "request_id": request_id or str(uuid4())},
        headers=HEADERS,
    )
    assert response.status_code == 200, response.text
    return response.json()["runId"]


def events(client: TestClient, run_id: str, cursor: int = 0) -> list[dict]:
    response = client.get(f"/api/runs/{run_id}/events?after={cursor}")
    assert response.status_code == 200, response.text
    return response.json()["events"]


def wait_for(client: TestClient, run_id: str, output: list[str], text: str | None = None,
             cursor: int = 0) -> tuple[dict | None, int]:
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        batch = events(client, run_id, cursor)
        completed = None
        for message in batch:
            cursor = message["seq"]
            if message["type"] == "output":
                output.append(message["text"])
            elif message["type"] == "completed":
                completed = message
        if (text is not None and text in "".join(output)) or (text is None and completed):
            return completed, cursor
        time.sleep(0.02)
    raise AssertionError(f"Timed out waiting for {text or 'completion'}")


def test_health() -> None:
    response = client.get("/api/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_exercise_list_does_not_expose_source_or_credentials() -> None:
    response = client.get("/api/exercises")
    assert response.status_code == 200

    body = response.text
    assert "fakebook" in body
    assert response.json()["school"] == {"id": "miltoncross", "title": "Miltoncross"}
    assert "RedSimpsons" not in body
    assert "exercise.py" not in body

    private_source = client.get("/backend/exercises/miltoncross/fakebook/exercise.py")
    assert private_source.status_code == 404


def test_school_hosts_have_separate_exercises_and_pages() -> None:
    miltoncross = client.get("/api/exercises").json()
    other = test_school_client.get("/api/exercises").json()
    assert {exercise["id"] for exercise in miltoncross["exercises"]} == {"fakebook"}
    assert other == {
        "school": {"id": "school-test", "title": "School Test"},
        "exercises": [{
            "id": "hello-world",
            "title": "Hello World",
            "description": "A short greeting exercise for testing another school.",
        }],
    }
    assert client.get("/").status_code == 200
    assert client.get("/fakebook").status_code == 200
    assert client.get("/fakebook-alternative").status_code == 404
    assert test_school_client.get("/hello-world").status_code == 200
    assert client.get("/hello-world").status_code == 404
    assert test_school_client.get("/fakebook").status_code == 404
    assert client.get("/rewards/fakebook/").status_code == 200


def test_unknown_and_malformed_school_hosts_are_rejected() -> None:
    for host in ("unknown.localhost:8000", "miltoncross.example.com", "x.miltoncross.localhost"):
        response = client.get("/", headers={"host": host})
        assert response.status_code == 404
        assert "School not found" in response.text
        assert "text/html" in response.headers["content-type"]
        assert client.get("/api/exercises", headers={"host": host}).status_code == 404
        assert client.get("/index.html", headers={"host": host}).status_code == 404
        assert client.get("/style.css", headers={"host": host}).status_code == 200


def test_bare_parent_domain_explains_that_school_is_missing() -> None:
    for host in ("localhost:8000", "bytelets.org"):
        response = client.get("/", headers={"host": host})
        assert response.status_code == 404
        assert "No school specified" in response.text
        assert "miltoncross.localhost:8000" in response.text


def test_http_runs_are_scoped_to_school_and_browser() -> None:
    run_id = start(test_school_client, "hello-world")
    other_browser = TestClient(app, base_url="http://school-test.localhost:8000")
    other_browser.get("/api/exercises")
    assert other_browser.get(f"/api/runs/{run_id}/events").status_code == 404
    assert client.get(f"/api/runs/{run_id}/events").status_code == 404
    assert other_browser.post(f"/api/runs/{run_id}/input",
                              json={"value": "Sam", "action_id": str(uuid4())},
                              headers=HEADERS).status_code == 404
    test_school_client.post(f"/api/runs/{run_id}/stop", headers=HEADERS)


def test_run_writes_require_same_origin_request_header() -> None:
    client.get("/api/exercises")
    response = client.post(
        "/api/runs", json={"exercise_id": "fakebook", "request_id": str(uuid4())}
    )
    assert response.status_code == 403


def test_origin_check_uses_public_host_behind_https_proxy() -> None:
    proxy_headers = {
        **HEADERS,
        "Origin": "https://school-test.localhost:8000",
        "Host": "school-test.localhost:8000",
    }
    run_id = start(test_school_client, "hello-world")
    response = test_school_client.post(
        f"/api/runs/{run_id}/stop", headers=proxy_headers
    )
    assert response.status_code == 200

    run_id = start(test_school_client, "hello-world")
    response = test_school_client.post(
        f"/api/runs/{run_id}/stop",
        headers={**proxy_headers, "Origin": "https://other.localhost:8000"},
    )
    assert response.status_code == 403
    test_school_client.post(f"/api/runs/{run_id}/stop", headers=HEADERS)


def test_http_input_and_cursor_replay() -> None:
    output: list[str] = []
    request_id = str(uuid4())
    run_id = start(test_school_client, "hello-world", request_id)
    assert start(test_school_client, "hello-world", request_id) == run_id
    _, cursor = wait_for(test_school_client, run_id, output, "What is your name? ")
    first = events(test_school_client, run_id, 0)
    second = events(test_school_client, run_id, 0)
    assert first == second
    assert test_school_client.get(f"/api/runs/{run_id}/events").headers["cache-control"] == "no-store"
    assert [event["seq"] for event in first] == list(range(1, len(first) + 1))
    action_id = str(uuid4())
    body = {"value": "Sam", "action_id": action_id}
    assert test_school_client.post(f"/api/runs/{run_id}/input",
                                   json=body, headers=HEADERS).status_code == 200
    assert test_school_client.post(f"/api/runs/{run_id}/input",
                                   json=body, headers=HEADERS).status_code == 200
    completed, cursor = wait_for(test_school_client, run_id, output, cursor=cursor)
    assert events(test_school_client, run_id, cursor) == []
    assert completed is not None
    assert completed["success"] is True
    assert "".join(output).count("Hello, Sam!") == 1


def test_original_exercise_success() -> None:
    output: list[str] = []
    run_id = start(client, "fakebook")
    _, cursor = wait_for(client, run_id, output, "Please enter your username: ")
    client.post(f"/api/runs/{run_id}/input",
                json={"value": "george", "action_id": str(uuid4())}, headers=HEADERS)
    _, cursor = wait_for(client, run_id, output, "Please enter your password: ", cursor)
    client.post(f"/api/runs/{run_id}/input",
                json={"value": "RedSimpsons", "action_id": str(uuid4())}, headers=HEADERS)
    completed, _ = wait_for(client, run_id, output, cursor=cursor)
    assert completed is not None
    assert completed["success"] is True
    assert completed["successPath"] == "/rewards/fakebook/"
    assert "Welcome George" in "".join(output)


def test_original_exercise_allows_unlimited_password_retries() -> None:
    output: list[str] = []
    run_id = start(client, "fakebook")
    _, cursor = wait_for(client, run_id, output, "Please enter your username: ")
    client.post(f"/api/runs/{run_id}/input",
                json={"value": "george", "action_id": str(uuid4())}, headers=HEADERS)
    _, cursor = wait_for(client, run_id, output, "Please enter your password: ", cursor)
    for _ in range(25):
        previous = len("".join(output))
        client.post(f"/api/runs/{run_id}/input",
                    json={"value": "wrong", "action_id": str(uuid4())}, headers=HEADERS)
        deadline = time.monotonic() + 10
        while "Please enter your password: " not in "".join(output)[previous:]:
            assert time.monotonic() < deadline
            for event in events(client, run_id, cursor):
                cursor = event["seq"]
                if event["type"] == "output":
                    output.append(event["text"])
            time.sleep(0.01)
    client.post(f"/api/runs/{run_id}/input",
                json={"value": "RedSimpsons", "action_id": str(uuid4())}, headers=HEADERS)
    completed, _ = wait_for(client, run_id, output, cursor=cursor)
    assert completed is not None
    assert completed["success"] is True
    assert completed["successPath"] == "/rewards/fakebook/"
    assert "Incorrect password" in "".join(output)


def test_running_exercise_can_be_stopped() -> None:
    output: list[str] = []
    run_id = start(client, "fakebook")
    _, cursor = wait_for(client, run_id, output, "Please enter your username: ")
    assert client.post(f"/api/runs/{run_id}/stop", headers=HEADERS).status_code == 200
    completed, _ = wait_for(client, run_id, output, cursor=cursor)
    assert completed is not None
    assert completed["success"] is False
    assert completed["reason"] == "stopped"


def test_websocket_stream_can_resume_from_http_cursor() -> None:
    from starlette.websockets import WebSocketDisconnect
    import pytest

    run_id = start(test_school_client, "hello-world")
    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect(f"/api/runs/{run_id}/stream"):
            pass
    output: list[str] = []
    _, cursor = wait_for(test_school_client, run_id, output, "What is your name? ")
    ws_headers = {
        "host": "school-test.localhost:8000",
        "cookie": f"fakebook_session={test_school_client.cookies['fakebook_session']}",
    }
    with test_school_client.websocket_connect(
        f"/api/runs/{run_id}/stream?after={cursor}", headers=ws_headers
    ) as websocket:
        test_school_client.post(f"/api/runs/{run_id}/input",
                                json={"value": "Sam", "action_id": str(uuid4())},
                                headers=HEADERS)
        while True:
            message = websocket.receive_json()
            if message["type"] == "completed":
                assert message["success"] is True
                break


def test_websocket_disconnect_does_not_stop_run() -> None:
    run_id = start(test_school_client, "hello-world")
    ws_headers = {
        "host": "school-test.localhost:8000",
        "cookie": f"fakebook_session={test_school_client.cookies['fakebook_session']}",
    }
    with test_school_client.websocket_connect(
        f"/api/runs/{run_id}/stream", headers=ws_headers
    ) as websocket:
        while websocket.receive_json()["type"] != "output":
            pass
        websocket.send_text("detach")
    output: list[str] = []
    _, cursor = wait_for(test_school_client, run_id, output, "What is your name? ")
    response = test_school_client.post(
        f"/api/runs/{run_id}/input",
        json={"value": "Sam", "action_id": str(uuid4())}, headers=HEADERS,
    )
    assert response.status_code == 200
    completed, _ = wait_for(test_school_client, run_id, output, cursor=cursor)
    assert completed is not None and completed["success"] is True


def test_abandoned_run_expires_and_completed_events_are_cleaned_up() -> None:
    run_id = start(test_school_client, "hello-world")
    output: list[str] = []
    _, cursor = wait_for(test_school_client, run_id, output, "What is your name? ")
    session = run_manager.sessions[run_id]
    session.last_seen -= run_manager.disconnect_seconds + 1
    test_school_client.portal.call(run_manager.sweep)
    completed, _ = wait_for(test_school_client, run_id, output, cursor=cursor)
    assert completed is not None and completed["reason"] == "disconnected"
    session.completed_at -= run_manager.retention_seconds + 1
    test_school_client.portal.call(run_manager.sweep)
    assert test_school_client.get(f"/api/runs/{run_id}/events").status_code == 404
