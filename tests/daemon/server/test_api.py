import json
import logging
import os
import re
import shutil
import sqlite3
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient
from starlette.types import Receive, Scope, Send
from typer.testing import CliRunner

from hephaistos.cli.main import app as cli
from hephaistos.core import config, serialize
from hephaistos.core.db import sessions
from hephaistos.core.db.sessions import write_session
from hephaistos.core.terminals.tmux import TmuxKeeper
from hephaistos.core.utils import commit_graph, files, logs
from hephaistos.core.utils.errors import DatabaseBusyError
from hephaistos.core.utils.paths import Paths, short_path
from hephaistos.daemon import unit
from hephaistos.daemon.server import api, token, web
from hephaistos.daemon.server.app import create_app
from hephaistos.daemon.server.guard import Counts
from hephaistos.daemon.watcher.worker import PassFailed
from support import FakeWatcher, cli_json, commit, create, foreign_clone, git
from support import clone as clone_of

VERSION = "0.1.0 (test)"

runner = CliRunner()


@pytest.fixture
def counts() -> Counts:
    return Counts()


@pytest.fixture
def watcher() -> FakeWatcher:
    return FakeWatcher()


@pytest.fixture
def client(paths: Paths, repo: Path, counts: Counts, watcher: FakeWatcher) -> TestClient:
    """A client of the Server for the Machine with Clone `repo`, with a Worktree `side`."""
    git(repo, "worktree", "add", "--quiet", "-b", "side", str(repo.parent / "side"))
    assert runner.invoke(cli, ["observe"]).exit_code == 0
    app = create_app(paths, counts, VERSION, watcher.observe, None)
    headers = {"Authorization": f"Bearer {token.token(paths)}"}
    return TestClient(app, base_url="http://localhost:8264", headers=headers)


def test_info(client: TestClient) -> None:
    info = client.get("/api/info").json()
    assert info["version"] == VERSION
    major, minor = serialize.API_VERSION
    assert info["api"] == {"major": major, "minor": minor}
    assert info["machine"]["name"] == "laptop"
    assert info["home"] == str(Path.home())


def test_needs_the_token(
    client: TestClient, counts: Counts, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG, "hephaistos.daemon.server")
    missing = client.get("/api/info", headers={"Authorization": ""})
    assert (missing.status_code, missing.json()) == (
        401,
        {"error": "no token; see `hephaistos daemon token`", "checkout": None},
    )
    assert missing.headers["www-authenticate"] == "Bearer"
    wrong = client.get("/api/info?x=1", headers={"Authorization": "Bearer nope"})
    assert (wrong.status_code, wrong.json()["error"]) == (
        401,
        "wrong token; see `hephaistos daemon token`",
    )
    foreign = client.get("/api/info", headers={"Host": "evil.example:8264"})
    assert (foreign.status_code, foreign.json()["error"]) == (
        400,
        "host evil.example not allowed: this server accepts only localhost",
    )
    assert client.get("/api/info").status_code == 200
    assert (counts.refused, counts.requests) == (3, 1)
    assert counts.last_request_at is not None
    messages = [record.getMessage() for record in caplog.records]
    assert messages[:3] == [
        "refused GET /api/info from testclient: no token; see `hephaistos daemon token`",
        ("refused GET /api/info?x=1 from testclient: wrong token; see `hephaistos daemon token`"),
        (
            "refused GET /api/info from testclient:"
            " host evil.example not allowed: this server accepts only localhost"
        ),
    ]
    assert re.fullmatch(r"GET /api/info 200 \d+ ms", messages[3])


@pytest.mark.parametrize(
    ("url", "headers", "shown"),
    [
        ("/api/info", {"Host": "{token}@localhost"}, "host …@localhost not allowed"),
        ("/api/info?{token}=%FF", {}, "parameter … of the query is not UTF-8"),
    ],
)
def test_an_error_shows_no_token(
    client: TestClient, paths: Paths, url: str, headers: dict[str, str], shown: str
) -> None:
    """Where a request held it, the token of the Server, as each message of an error hides it."""
    value = token.token(paths)
    filled = {name: text.format(token=value) for name, text in headers.items()}
    response = client.get(url.format(token=value), headers=filled)
    assert response.status_code == 400
    assert response.json()["error"].startswith(shown)
    assert value not in response.text


def test_a_malformed_host_is_refused(client: TestClient, counts: Counts) -> None:
    """As another host is: `localhost` with a port that is no number."""
    malformed = client.get("/api/info", headers={"Host": "localhost:bogus"})
    assert (malformed.status_code, malformed.json()["error"]) == (
        400,
        "host localhost:bogus not allowed: this server accepts only localhost",
    )
    assert counts.refused == 1


def test_the_token_counts_only_in_the_header(
    paths: Paths, client: TestClient, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG, "hephaistos.daemon.server")
    value = token.token(paths)
    browser = TestClient(client.app, base_url="http://localhost:8264")
    assert browser.get(f"/api/info?tab=x&%74oken={value}").status_code == 401
    assert browser.get("/api/info", headers={"Cookie": f"hephaistos={value}"}).status_code == 401
    assert client.get(f"/api/info?Token={value}").status_code == 200
    logged = " ".join(record.getMessage() for record in caplog.records)
    assert "GET /api/info?tab=x&token=… from testclient" in logged
    assert "GET /api/info?Token=… 200" in logged
    assert value not in logged


@pytest.mark.tmux
def test_terminal_endpoints_return_what_the_cli_prints(
    client: TestClient, repo: Path, keeper: TmuxKeeper
) -> None:
    del keeper  # the tmux socket of this test alone, ended afterwards
    created = runner.invoke(cli, ["terminal", "create", "-n", "api", "-d", str(repo)])
    assert created.exit_code == 0, created.output
    [terminal] = cli_json("terminal", "list")
    assert terminal["checkout"]["repository"]["name"] == "proj"
    assert client.get("/api/terminals").json() == [terminal]
    assert client.get(f"/api/terminals/{terminal['id']}").json() == terminal
    shown = cli_json("terminal", "show", "api")  # observed again: only that time is newer
    assert {**shown, "observed_at": terminal["observed_at"]} == terminal


def test_endpoints_return_what_the_cli_prints(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    def api(path: str) -> Any:  # noqa: ANN401 - parsed JSON
        response = client.get(path)
        assert response.status_code == 200, response.text
        return response.json()

    # Viewing takes only read sessions: no command or endpoint below opens a write session.
    opened: list[bool] = []

    def opening(paths: Paths, *, read_only: bool, check_schema: bool = True) -> sqlite3.Connection:
        opened.append(read_only)
        return open_database(paths, read_only=read_only, check_schema=check_schema)

    open_database = sessions._open  # noqa: SLF001  # pyright: ignore[reportPrivateUsage] - where every session opens
    monkeypatch.setattr(sessions, "_open", opening)
    [machine] = cli_json("machine", "list")
    assert api("/api/machines") == [machine]
    assert api(f"/api/machines/{machine['id']}") == cli_json("machine", "show")
    [repository] = cli_json("repo", "list")
    assert api("/api/repositories") == [repository]
    assert api(f"/api/repositories/{repository['id']}") == cli_json("repo", "show", "proj")
    [clone] = cli_json("clone", "list")
    assert api("/api/clones") == [clone]
    assert api(f"/api/clones?repository={repository['id']}") == [clone]
    assert api(f"/api/clones/{clone['id']}") == cli_json("clone", "show", clone["path"])
    [worktree] = cli_json("worktree", "list")
    assert worktree["name"] == "side"
    assert api("/api/worktrees") == [worktree]
    assert api(f"/api/worktrees/{worktree['id']}") == cli_json("worktree", "show", "side")
    listed = cli_json("event", "list", "-n", "0", "--reverse")
    assert api("/api/events?limit=0") == listed
    first = listed[0]
    assert api(f"/api/events/{first['id']}") == cli_json("event", "show", first["id"])
    assert api("/api/events/kinds") == cli_json("event", "kinds")
    assert api("/api/config") == cli_json("config", "show")
    assert api("/api/db/tables") == cli_json("db", "tables")
    rows = "/api/db/tables/events?column=kind&column=id&limit=2&offset=1"
    assert api(rows) == cli_json(
        "db", "dump", "events", "-c", "kind", "-c", "id", "-n", "2", "--offset", "1", "--reverse"
    )
    assert opened
    assert all(opened)


def test_log_as_log_show_prints_it(paths: Paths, client: TestClient) -> None:
    start = datetime.now(UTC) - timedelta(minutes=10)
    for minute in range(5):
        _write_record(paths, start + timedelta(minutes=minute), f"record {minute}")
    show = ["log", "show", "--reverse", "--json", "--no-pager"]
    lines = runner.invoke(cli, show).output.splitlines()
    shown = client.get("/api/log").json()
    assert shown == {"entries": [json.loads(line) for line in lines], "skipped": 0}
    pages = client.get("/api/log", params={"limit": 2}).json()["entries"]
    while len(pages) < 5:
        before = pages[-1]["position"]
        pages += client.get("/api/log", params={"limit": 2, "before": before}).json()["entries"]
    messages = [entry["record"]["message"] for entry in pages]
    assert messages == [f"record {minute}" for minute in reversed(range(5))]
    errors = client.get("/api/log", params={"level": "error", "process": "daemon"}).json()
    assert errors["entries"] == []


def _write_record(paths: Paths, at: datetime, message: str) -> None:
    record: logs.Record = {
        "at": at.isoformat(),
        "level": "INFO",
        "process": "cli",
        "pid": 7,
        "message": message,
    }
    with logs.day_file(paths.state_dir, at.date()).open("a", encoding="utf-8") as file:
        file.write(logs.json_text(record) + "\n")


def test_config_and_status_with_text_not_utf8(
    paths: Paths, client: TestClient, monkeypatch: pytest.MonkeyPatch, raw: str
) -> None:
    """A setting so set is refused, its layer broken; names and the locale, only shown, have `�`."""
    (paths.config_dir / f"config.{raw}.toml").write_text("", encoding="utf-8")
    monkeypatch.setenv("HEPHAISTOS_GUI_CODE_FONT", raw)
    monkeypatch.setenv(f"HEPHAISTOS_{raw}", "1")
    for name in ("LC_ALL", "LC_CTYPE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("LANG", raw)
    shown = client.get("/api/config")
    assert shown.status_code == 200, shown.text
    [font] = [source for source in shown.json()["sources"] if source["kind"] == "variable"]
    assert (font["state"], font["error"]) == (
        "broken",
        "HEPHAISTOS_GUI_CODE_FONT: must be UTF-8, not raw-\\xff",
    )
    assert shown.json()["other_hosts"] == [str(paths.config_dir / "config.raw-\ufffd.toml")]
    assert {"name": "HEPHAISTOS_raw-\ufffd", "closest": None} in shown.json()["unknown_variables"]
    status = client.get("/api/status")
    assert status.status_code == 200, status.text
    assert status.json()["about"]["locale"] == "raw-\ufffd"


def test_config_says_what_it_applies(paths: Paths, client: TestClient) -> None:
    (paths.config_dir / "config.toml").write_text("[git]\ntimeout = 90\n", encoding="utf-8")
    shown = client.get("/api/config").json()
    [timeout] = [setting for setting in shown["settings"] if setting["key"] == "git.timeout"]
    assert timeout == {
        "key": "git.timeout",
        "description": config.DESCRIPTIONS["git.timeout"],
        "type": "float",
        "value": 90.0,
        "source": str(paths.config_dir / "config.toml"),
        "applied": 30.0,  # loaded before the edit
    }
    assert shown["sources"][0] == {
        "source": str(paths.config_dir / "config.toml"),
        "kind": "file",
        "state": "read",
        "error": None,
    }


def test_events_filter_and_page_back(client: TestClient) -> None:
    every = client.get("/api/events", params={"limit": 0}).json()
    assert len(every) > 3
    pages = client.get("/api/events", params={"limit": 2}).json()
    while len(pages) < len(every):
        older = client.get("/api/events", params={"limit": 2, "before": pages[-1]["id"]}).json()
        assert older
        pages += older
    assert pages == every
    kinds = client.get("/api/events", params={"kind": ["clone", "worktree"], "since": "1h"})
    assert {event["subject"]["type"] for event in kinds.json()} == {"clone", "worktree"}


def test_events_of_several_repositories_and_machines(client: TestClient) -> None:
    every = client.get("/api/events", params={"limit": 0}).json()
    [repository] = client.get("/api/repositories").json()
    [machine] = client.get("/api/machines").json()
    nobody = "0199e000-0000-7000-8000-000000000000"
    about = [event for event in every if event["repository"] is not None]
    assert 0 < len(about) < len(every)
    by = {"limit": 0, "repository": [nobody, repository["id"]], "machine": [machine["id"], nobody]}
    assert client.get("/api/events", params=by).json() == about
    assert client.get("/api/events", params={"machine": nobody}).json() == []


def test_events_of_a_checkout_or_priority_as_the_cli_lists_them(
    client: TestClient, repo: Path
) -> None:
    """The filters that the Events View links to, which only the CLI's tests cover otherwise."""
    git(repo, "commit", "--quiet", "--allow-empty", "--message", "two")  # of low priority
    assert runner.invoke(cli, ["observe"]).exit_code == 0
    [clone] = cli_json("clone", "list")
    [worktree] = cli_json("worktree", "list")
    every = cli_json("event", "list", "--limit", "0", "--reverse")
    side = str(repo.parent / "side")
    chosen = [
        ({"clone": clone["id"]}, ["--clone", str(repo)]),
        ({"worktree": worktree["id"]}, ["--worktree", side]),
        ({"priority": "normal"}, ["--priority", "normal"]),
    ]
    for params, options in chosen:
        expected = cli_json("event", "list", "--limit", "0", "--reverse", *options)
        assert 0 < len(expected) < len(every), options
        assert client.get("/api/events", params={"limit": 0, **params}).json() == expected


@pytest.mark.parametrize(
    ("path", "status", "error"),
    [
        ("/api/nothing", 404, "Not Found"),
        ("/api/clones/{id}", 404, "no clone with ID {id}"),
        ("/api/machines/{id}", 404, "no machine with ID {id}"),
        ("/api/events/{id}", 404, "no event with ID {id}"),
        ("/api/terminals/{id}", 404, "no terminal with ID {id}"),
        ("/api/events?before={id}", 400, "no event with ID {id}"),
        ("/api/events?since=soon", 400, "since: 'soon' is neither a duration like 2h"),
        ("/api/clones/xyz", 400, "path clone_id: Input should be a valid UUID"),
        ("/api/events?priority=top", 400, "query priority: Input should be 'low'"),
        ("/api/db/tables/nope", 404, "no table nope; `hephaistos db tables` lists them"),
        ("/api/db/tables/events?column=nope", 400, "events has no column nope"),
        ("/api/log?until=soon", 400, "until: 'soon' is neither a duration like 2h"),
        ("/api/log?before=yesterday", 400, "before: 'yesterday' is not a position like"),
        ("/api/changes", 400, "clone or worktree is required"),
        ("/api/changes?clone={id}", 404, "no clone with ID {id}"),
        ("/api/changes?worktree={id}", 404, "no worktree with ID {id}"),
        ("/api/diff?clone={id}&from=HEAD&to=index", 400, "query path: Field required"),
        ("/api/diff/files?clone={id}&from=HEAD&to=index&path=a", 404, "no clone with ID {id}"),
        ("/api/history?clone={id}", 404, "no clone with ID {id}"),
        ("/api/history?limit=0", 400, "query limit: Input should be greater than or equal to 1"),
    ],
)
def test_errors(client: TestClient, path: str, status: int, error: str) -> None:
    some_id = str(uuid.uuid4())
    response = client.get(path.format(id=some_id))
    assert response.status_code == status
    assert response.json()["error"].startswith(error.format(id=some_id))


def test_files_as_the_cli_lists_them(client: TestClient, repo: Path) -> None:
    (repo / "new.txt").write_text("hello\n", encoding="utf-8")
    response = client.get("/api/files", params={"path": str(repo), "fields": ["git", "size"]})
    assert response.status_code == 200, response.text
    assert response.json() == cli_json("files", "list", str(repo), "--fields", "size,git")
    entries = {entry["name"]: entry for entry in response.json()["entries"]}
    assert (entries["new.txt"]["status"], entries["new.txt"]["size"]) == ("?", 6)
    assert entries["new.txt"]["modified"] is None  # not asked for


@pytest.mark.parametrize(
    ("params", "status", "error"),
    [
        ({"path": "relative"}, 400, "not an absolute path"),
        ({"path": "/nowhere/at/all"}, 404, "No such file or directory"),
        ({"path": "/", "fields": ["colour"]}, 400, ""),
    ],
)
def test_files_refused(
    client: TestClient, params: dict[str, str | list[str]], status: int, error: str
) -> None:
    response = client.get("/api/files", params=params)
    assert response.status_code == status
    assert error in response.json()["error"]


@pytest.mark.skipif(os.geteuid() == 0, reason="root may list anything")
def test_files_refused_by_the_system(
    client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    closed = tmp_path / "closed"
    closed.mkdir(mode=0o000)
    try:
        denied = client.get("/api/files", params={"path": str(closed)})
    finally:
        closed.chmod(0o700)
    assert (denied.status_code, denied.json()["error"]) == (403, f"{closed}: Permission denied")

    def unreadable(*_: object, **__: object) -> files.Listing:
        raise files.FilesError("cannot list /x: Input/output error", "unreadable")

    monkeypatch.setattr(files, "listing", unreadable)
    failed = client.get("/api/files", params={"path": str(tmp_path)})
    assert (failed.status_code, failed.json()["error"]) == (
        500,
        "cannot list /x: Input/output error",
    )


def test_files_with_names_not_utf8_are_left_out_counted(
    client: TestClient, tmp_path: Path, raw: str
) -> None:
    """They would be asked for again by a name with their bytes replaced, which may be another."""
    tmp_path = tmp_path / "listed"
    tmp_path.mkdir()
    (tmp_path / raw).write_text("", encoding="utf-8")
    (tmp_path / "link").symlink_to(tmp_path / raw)
    (tmp_path / "good").write_text("", encoding="utf-8")
    response = client.get("/api/files", params={"path": str(tmp_path)})
    assert response.status_code == 200, response.text
    found = response.json()
    assert (found["count"], found["skipped"]) == (2, 1)
    entries = {entry["name"]: entry for entry in found["entries"]}
    assert set(entries) == {"good", "link"}
    assert entries["link"]["target"] == f"{tmp_path}/raw-\ufffd"  # only shown


def test_a_listing_in_a_working_tree_not_utf8_names_no_top(
    client: TestClient, tmp_path: Path, raw: str
) -> None:
    """Reached by a symlink of UTF-8, which git resolves: the listing still comes, without it."""
    repo = create(tmp_path / raw)
    (repo / "good").write_text("", encoding="utf-8")
    (tmp_path / "alias").symlink_to(repo)
    response = client.get("/api/files", params={"path": str(tmp_path / "alias"), "fields": ["git"]})
    assert response.status_code == 200, response.text
    found = response.json()
    assert found["top"] is None
    assert {entry["name"] for entry in found["entries"]} == {".git", "good"}
    assert next(entry for entry in found["entries"] if entry["name"] == "good")["status"] == "?"


def test_file_paths_not_utf8_are_left_out_counted(
    client: TestClient, tmp_path: Path, raw: str
) -> None:
    tmp_path = tmp_path / "listed"
    tmp_path.mkdir()
    (tmp_path / raw).mkdir()
    (tmp_path / raw / "below").write_text("", encoding="utf-8")
    (tmp_path / "good").write_text("", encoding="utf-8")
    response = client.get("/api/files/paths", params={"path": str(tmp_path)})
    assert response.status_code == 200, response.text
    assert (response.json()["paths"], response.json()["skipped"]) == (["good"], 1)


def test_file_paths_as_the_cli_lists_them(client: TestClient, repo: Path) -> None:
    (repo / "src").mkdir()
    (repo / "src" / "new.txt").write_text("hello\n", encoding="utf-8")
    response = client.get("/api/files/paths", params={"path": str(repo)})  # hidden ones too
    assert response.status_code == 200, response.text
    assert response.json() == cli_json("files", "paths", str(repo))
    assert "src/new.txt" in response.json()["paths"]
    assert response.json()["stopped"] is None


def test_file_paths_hidden_and_ignored_as_asked(client: TestClient, repo: Path) -> None:
    (repo / ".gitignore").write_text("build/\n", encoding="utf-8")
    (repo / "build").mkdir()
    (repo / "build" / "out").write_text("", encoding="utf-8")
    (repo / ".env").write_text("", encoding="utf-8")

    def listed(**params: str) -> list[str]:
        response = client.get("/api/files/paths", params={"path": str(repo), **params})
        assert response.status_code == 200, response.text
        return response.json()["paths"]

    assert ".env" in listed()  # hidden ones by default, as the Explorer shows them
    assert "build/out" not in listed()
    assert ".env" not in listed(hidden="false")
    assert "build/out" in listed(ignored="true")


@pytest.mark.skipif(os.geteuid() == 0, reason="root may list anything")
def test_file_paths_refused(client: TestClient, tmp_path: Path) -> None:
    response = client.get("/api/files/paths", params={"path": "/nowhere/at/all"})
    assert response.status_code == 404
    assert "No such file or directory" in response.json()["error"]
    assert client.get("/api/files/paths", params={"path": "relative"}).status_code == 400
    closed = tmp_path / "closed"
    closed.mkdir(mode=0o000)
    try:
        assert client.get("/api/files/paths", params={"path": str(closed)}).status_code == 403
    finally:
        closed.chmod(0o700)


def test_changes_of_a_clone_and_a_worktree(client: TestClient, repo: Path) -> None:
    [clone] = cli_json("clone", "list")
    [worktree] = cli_json("worktree", "list")
    (repo / "new.txt").write_text("one\ntwo\n", encoding="utf-8")
    (repo.parent / "side" / "other.txt").write_text("x\n", encoding="utf-8")
    found = client.get("/api/changes", params={"clone": clone["id"]}).json()
    assert found["branch"]["branch"] == "main"
    assert found["groups"] == [
        {
            "name": "untracked",
            "from": "index",
            "to": "working-tree",
            "count": 1,
            "changes": [
                {
                    "path": "new.txt",
                    "status": "?",
                    "orig_path": None,
                    "added": 2,
                    "deleted": 0,
                    "binary": False,
                    "size": None,
                    "old_size": None,
                    "files": None,
                    "more_files": False,
                }
            ],
        }
    ]
    side = client.get("/api/changes", params={"worktree": worktree["id"]}).json()
    assert [change["path"] for change in side["groups"][0]["changes"]] == ["other.txt"]
    compared = {"clone": clone["id"], "from": "HEAD", "to": "HEAD"}
    assert client.get("/api/changes", params=compared).json() == {
        "branch": None,
        "groups": [],
        "skipped": 0,
        "commit": None,
    }


def test_changes_with_paths_not_utf8_are_left_out_counted(
    client: TestClient, repo: Path, raw: str
) -> None:
    [clone] = cli_json("clone", "list")
    (repo / raw).write_text("x\n", encoding="utf-8")
    (repo / "good").write_text("x\n", encoding="utf-8")
    git(repo, "add", raw, "good")
    commit(repo, "files")
    (repo / raw).write_text("y\n", encoding="utf-8")
    (repo / "good").write_text("y\n", encoding="utf-8")
    (repo / f"{raw}.new").write_text("", encoding="utf-8")
    found = client.get("/api/changes", params={"clone": clone["id"]})
    assert found.status_code == 200, found.text
    assert found.json()["skipped"] == 2
    groups = {group["name"]: group for group in found.json()["groups"]}
    assert [change["path"] for change in groups["unstaged"]["changes"]] == ["good"]
    assert "untracked" not in groups
    asked = {"clone": clone["id"], "from": "HEAD", "to": "working-tree"}
    diffs = client.get("/api/diffs", params=asked)
    assert diffs.status_code == 200, diffs.text
    assert [diff["change"]["path"] for diff in diffs.json()["diffs"]] == ["good"]
    assert diffs.json()["skipped"] == 1


def test_a_symlink_to_a_path_not_utf8_shows_in_diffs(
    client: TestClient, repo: Path, raw: str
) -> None:
    [clone] = cli_json("clone", "list")
    (repo / "link").symlink_to(raw)
    git(repo, "add", "link")
    asked = {"clone": clone["id"], "from": "HEAD", "to": "working-tree", "new": True}
    diffs = client.get("/api/diffs", params=asked)
    assert diffs.status_code == 200, diffs.text
    assert diffs.json()["new"] == {"link": "raw-\ufffd"}


def test_changes_on_a_branch_not_utf8_are_refused(client: TestClient, repo: Path, raw: str) -> None:
    [clone] = cli_json("clone", "list")
    git(repo, "switch", "--quiet", "--create", raw)
    found = client.get("/api/changes", params={"clone": clone["id"]})
    assert (found.status_code, found.json()["error"]) == (
        400,
        "branch raw-\\xff is not UTF-8; rename it with `git branch -m`",
    )


def test_a_query_not_utf8_is_refused(client: TestClient, tmp_path: Path) -> None:
    """Not taken as `query-�`, which names another directory."""
    (tmp_path / "query-\ufffd").mkdir()
    replaced = client.get(f"/api/files?path={tmp_path}/query-%EF%BF%BD")
    assert replaced.status_code == 200, replaced.text
    response = client.get(f"/api/files?path={tmp_path}/query-%FF")
    assert (response.status_code, response.json()["error"]) == (
        400,
        "parameter path of the query is not UTF-8; encode it in UTF-8",
    )


def test_a_query_refused_is_not_shown_but_the_name_of_its_parameter(client: TestClient) -> None:
    """Its values may be secrets: none comes back, nor any other parameter."""
    response = client.get("/api/info?token=external-secret-0123456789&b%FFd=%FF")
    assert (response.status_code, response.json()["error"]) == (
        400,
        "parameter b\\xffd of the query is not UTF-8; encode it in UTF-8",
    )


def _with_query(client: TestClient, query: bytes) -> TestClient:
    """A client whose requests carry `query` as given, bytes that are not ASCII too, which an HTTP
    client percent-encodes, and uvicorn (by h11) refuses, as ASGI has the query percent-encoded."""

    async def sent(scope: Scope, receive: Receive, send: Send) -> None:
        await client.app({**scope, "query_string": query}, receive, send)

    return TestClient(sent, base_url=str(client.base_url), headers=dict(client.headers))


def test_a_query_with_raw_bytes_not_utf8_is_refused(client: TestClient, counts: Counts) -> None:
    """With 400, by the Guard, which logs it as sent, before Starlette would decode it."""
    query = b"token=abc&path=/tmp/raw-\xff"
    response = _with_query(client, query).get("/api/files")
    assert (response.status_code, response.json()["error"]) == (
        400,
        "parameter path of the query is not UTF-8; encode it in UTF-8",
    )
    assert counts.refused == 1


def test_a_route_refuses_a_query_with_raw_bytes_not_utf8_too() -> None:
    """Where no Guard comes first, as the routes do not rely on it."""
    router = APIRouter(route_class=api._UTF8Route)  # noqa: SLF001  # pyright: ignore[reportPrivateUsage]

    @router.get("/q")
    def asked(path: str) -> str:
        return path

    bare = FastAPI()
    bare.include_router(router)
    response = _with_query(TestClient(bare), b"path=/tmp/raw-\xff").get("/q")
    assert (response.status_code, response.json()["detail"]) == (
        400,
        "parameter path of the query is not UTF-8; encode it in UTF-8",
    )


def test_a_query_in_raw_utf8_is_taken_as_utf8(client: TestClient, tmp_path: Path) -> None:
    """Not as Latin-1, which would take it for `cafÃ©`."""
    (tmp_path / "café").mkdir()
    (tmp_path / "café" / "inside").touch()
    query = b"path=" + os.fsencode(tmp_path / "café")
    response = _with_query(client, query).get("/api/files")
    assert response.status_code == 200, response.text
    assert [entry["name"] for entry in response.json()["entries"]] == ["inside"]


def _posted(client: TestClient, body: bytes) -> tuple[int, str]:
    """The status and error of creating a Terminal with this body."""
    response = client.post(
        "/api/terminals", content=body, headers={"Content-Type": "application/json"}
    )
    return response.status_code, response.json()["error"]


_ASCII = '{"directory": "/tmp"}'


@pytest.mark.parametrize(
    "body",
    [
        # JSON escapes lone surrogates, which are not Unicode text: as a directory, or a key
        b'{"directory": "/tmp/\\udcff"}',
        b'{"directory": "/tmp/\\ud800"}',
        b'{"\\ud800": 1}',
        b'{"directory": "/tmp/\xff"}',
        # `json` takes these, by their first bytes, with a BOM or without
        _ASCII.encode("utf-16"),
        _ASCII.encode("utf-16-le"),
        _ASCII.encode("utf-16-be"),
        _ASCII.encode("utf-32-le"),
        _ASCII.encode("utf-32-be"),
        b'{"directory": ',
    ],
)
def test_a_body_not_json_in_utf8_is_refused(client: TestClient, body: bytes) -> None:
    status, error = _posted(client, body)
    assert status == 400
    # Pydantic says why; its words are only shown
    assert re.fullmatch(
        r"the body is not JSON in UTF-8 \(.+ at line 1 column \d+\); send JSON in UTF-8", error
    )


def test_a_body_in_utf8_is_taken_whole(client: TestClient) -> None:
    """Text that is not ASCII, also as a surrogate pair escaped, as JSON writes `😀`."""
    body = '{"directory": "café-\\ud83d\\ude00"}'.encode()
    assert _posted(client, body) == (400, "directory café-😀 is not absolute")


def test_a_token_file_not_utf8_is_renewed(
    client: TestClient, paths: Paths, caplog: pytest.LogCaptureFixture
) -> None:
    paths.token.write_bytes(b"\xff\n")
    response = client.get("/api/info")
    assert response.status_code == 401  # with the token before
    renewed = token.token(paths)
    assert (
        client.get("/api/info", headers={"Authorization": f"Bearer {renewed}"}).status_code == 200
    )
    assert f"the token in {paths.token} is not UTF-8" in caplog.text


def test_changes_refused(client: TestClient, repo: Path) -> None:
    [clone] = cli_json("clone", "list")
    nope = client.get("/api/changes", params={"clone": clone["id"], "from": "nope", "to": "HEAD"})
    assert (nope.status_code, nope.json()["error"]) == (
        400,
        "revision 'nope' does not exist in this clone (git: fatal: Needed a single revision)",
    )
    outside = client.get("/api/changes", params={"clone": clone["id"], "path": "../x"})
    assert outside.status_code == 400
    shutil.rmtree(repo)
    missing = client.get("/api/changes", params={"clone": clone["id"]})
    assert (missing.status_code, missing.json()) == (
        404,
        {
            "error": f"the clone at {short_path(repo)} is missing (no such directory)",
            "checkout": {"clone": clone["id"], "worktree": None, "gone": None},
        },
    )


def test_checkouts_on_another_machine_or_away_are_refused(
    client: TestClient, repo: Path, paths: Paths
) -> None:
    peer = foreign_clone(paths, "proj", clone_of(repo, repo.parent / "peer"))
    elsewhere = client.get("/api/changes", params={"clone": str(peer.id)})
    assert (elsewhere.status_code, elsewhere.json()) == (
        404,
        {
            "error": f"the clone at {short_path(peer.display_path)} is on another machine",
            "checkout": {"clone": str(peer.id), "worktree": None, "gone": None},
        },
    )
    [clone] = [found for found in cli_json("clone", "list") if found["id"] != str(peer.id)]
    [worktree] = cli_json("worktree", "list")
    side = repo.parent / "side"
    git(repo, "worktree", "lock", "--reason", "away", str(side))
    assert runner.invoke(cli, ["observe"]).exit_code == 0  # which reads the lock
    shutil.rmtree(side)
    away = client.get("/api/changes", params={"worktree": worktree["id"]})
    assert (away.status_code, away.json()) == (
        404,
        {
            "error": f"the worktree at {short_path(side)} is missing (locked: away)",
            "checkout": {"clone": clone["id"], "worktree": worktree["id"], "gone": None},
        },
    )


def test_gone_checkouts_say_what_happened(client: TestClient, repo: Path) -> None:
    [clone] = cli_json("clone", "list")
    [worktree] = cli_json("worktree", "list")
    side = short_path(repo.parent / "side")
    git(repo, "worktree", "remove", str(repo.parent / "side"))
    assert runner.invoke(cli, ["observe"]).exit_code == 0
    removed = client.get("/api/history", params={"worktree": worktree["id"]})
    assert (removed.status_code, removed.json()) == (
        410,
        {
            "error": f"the worktree at {side} was removed",
            "checkout": {"clone": clone["id"], "worktree": worktree["id"], "gone": "worktree"},
        },
    )
    assert client.get(f"/api/worktrees/{worktree['id']}").status_code == 410
    assert runner.invoke(cli, ["clone", "unregister", str(repo)]).exit_code == 0
    unregistered = client.get("/api/changes", params={"clone": clone["id"]})
    assert (unregistered.status_code, unregistered.json()) == (
        410,
        {
            "error": f"the clone at {short_path(repo)} was unregistered; its files are untouched",
            "checkout": {"clone": clone["id"], "worktree": None, "gone": "clone"},
        },
    )
    assert client.get(f"/api/clones/{clone['id']}").status_code == 410
    of_clone = client.get("/api/changes", params={"worktree": worktree["id"]})
    assert (of_clone.status_code, of_clone.json()["checkout"]["gone"]) == (410, "clone")
    assert of_clone.json()["error"].startswith(f"the clone of the worktree at {side} was")


def test_diff_of_a_file(client: TestClient, repo: Path) -> None:
    [clone] = cli_json("clone", "list")
    (repo / "new.txt").write_text("one\ntwo\n", encoding="utf-8")
    asked = {"clone": clone["id"], "from": "index", "to": "working-tree", "path": "new.txt"}
    found = client.get("/api/diff", params=asked).json()
    assert (found["change"]["status"], found["change"]["added"]) == ("?", 2)
    assert found["patch"].startswith("diff --git a/new.txt b/new.txt\n")
    assert found["patch"].endswith("@@ -0,0 +1,2 @@\n+one\n+two\n")
    files = client.get("/api/diff/files", params=asked).json()
    assert files == {"old": None, "new": "one\ntwo\n"}
    unchanged = client.get("/api/diff", params={**asked, "from": "HEAD", "to": "index"}).json()
    assert unchanged == {"change": None, "patch": None}
    directory = client.get("/api/diff", params={**asked, "path": "src/"})
    assert (directory.status_code, directory.json()["error"]) == (
        400,
        "src/: Is a directory",
    )
    git(repo, "add", "new.txt")
    (repo / "new.txt").write_text("one\n2\n", encoding="utf-8")
    for context, hunk in ((0, "@@ -2 +2 @@"), (3, "@@ -1,2 +1,2 @@")):
        patch = client.get("/api/diff", params={**asked, "context": context}).json()["patch"]
        assert hunk in patch
    assert client.get("/api/diff", params={**asked, "context": -1}).status_code == 400


def test_diffs_of_a_comparison(client: TestClient, repo: Path) -> None:
    [clone] = cli_json("clone", "list")
    for name in ("a.txt", "b.txt"):
        (repo / name).write_text(f"{name}\n", encoding="utf-8")
    git(repo, "add", "a.txt", "b.txt")
    (repo / "notes.md").write_text("untracked\n", encoding="utf-8")  # left out
    asked = {"clone": clone["id"], "from": "HEAD", "to": "working-tree"}
    found = client.get("/api/diffs", params={**asked, "new": True}).json()
    each = [
        client.get("/api/diff", params={**asked, "path": name}).json()
        for name in ("a.txt", "b.txt")
    ]
    new = {"a.txt": "a.txt\n", "b.txt": "b.txt\n"}
    assert found == {"diffs": each, "new": new, "next": None, "skipped": 0}
    rest = client.get("/api/diffs", params={**asked, "skip": 1}).json()
    assert rest == {"diffs": each[1:], "new": None, "next": None, "skipped": 0}


def test_history_in_pages_with_the_refs(client: TestClient, repo: Path) -> None:
    [clone] = cli_json("clone", "list")
    head = commit(repo, "second", "--message", "With a body.")
    first = client.get("/api/history", params={"clone": clone["id"], "limit": 1}).json()
    assert (first["head"], first["branch"]) == (head, "main")
    assert [(ref["kind"], ref["name"]) for ref in first["refs"]] == [
        ("branch", "main"),
        ("branch", "side"),
        ("remote", "origin/main"),
    ]
    [shown] = first["commits"]
    assert (shown["hash"], shown["subject"], shown["body"]) == (head, "second", "With a body.")
    assert shown["author"]["name"] == "Test"
    assert shown["refs"] == [
        {"name": "main", "full": "refs/heads/main", "kind": "branch", "commit": head}
    ]
    assert first["next"] == {"start": head, "path": None, "skip": 1}
    after = {key: value for key, value in first["next"].items() if value is not None}
    rest = client.get("/api/history", params={"clone": clone["id"], **after}).json()
    assert [commit["parents"] for commit in rest["commits"]] == [[]]
    assert rest["next"] is None
    found = client.get("/api/history", params={"clone": clone["id"], "search": "BODY with"})
    assert [commit["hash"] for commit in found.json()["commits"]] == [head]
    assert found.json()["found"] is None
    # A hash, on another branch: found, with the branch leading to it.
    git(repo, "switch", "--quiet", "--create", "other", "HEAD~1")
    aside = commit(repo, "aside")
    git(repo, "switch", "--quiet", "main")
    named = client.get("/api/history", params={"clone": clone["id"], "search": aside[:7]}).json()
    assert named["commits"] == []
    assert (named["found"]["commit"]["hash"], named["found"]["where"]) == (aside, "refs")
    assert [ref["name"] for ref in named["found"]["refs"]] == ["other"]
    asked = {"clone": clone["id"], "all": True, "limit": 1}
    walked = client.get("/api/history", params=asked).json()
    assert walked["next"] == {"start": None, "path": None, "skip": 1}
    rest = client.get("/api/history", params={**asked, "skip": 1}).json()
    newest = [commit["hash"] for commit in walked["commits"] + rest["commits"]]
    assert sorted(newest) == sorted([aside, head])  # by date: in either order within a second
    refused = client.get("/api/history", params={"clone": clone["id"], "skip": 1})
    assert (refused.status_code, refused.json()["error"]) == (
        400,
        "start is required unless all or branches is set",
    )
    ordered = {"clone": clone["id"], "all": True, "order": "topo"}
    topological = client.get("/api/history", params=ordered).json()["commits"]
    listed = [commit["hash"] for commit in topological]
    assert listed.index(aside) < listed.index(git(repo, "rev-parse", "main~1"))  # its parent
    unknown = client.get("/api/history", params={**ordered, "order": "author"})
    assert unknown.status_code == 400


def test_history_of_the_branches_a_graph_shows(client: TestClient, repo: Path) -> None:
    [clone] = cli_json("clone", "list")
    side = repo.parent / "side"
    aside = commit(side, "on side")
    git(repo, "branch", "parked")
    commit(repo, "on main")
    git(repo, "worktree", "add", "--quiet", "--detach", str(repo.parent / "loose"), "parked")
    loose = commit(repo.parent / "loose", "detached")
    asked: dict[str, Any] = {"clone": clone["id"], "branches": "local", "order": "topo"}
    listed = client.get("/api/history", params=asked).json()["commits"]
    hashes = [commit["hash"] for commit in listed]
    assert {aside, loose} <= set(hashes)  # the side branch, and the detached HEAD
    hidden = client.get("/api/history", params={**asked, "hide": ["side"]}).json()["commits"]
    assert aside not in {commit["hash"] for commit in hidden}
    worktrees = {**asked, "branches": "worktrees"}
    only = client.get("/api/history", params=worktrees).json()["commits"]
    assert {aside, loose} <= {commit["hash"] for commit in only}
    pages = [client.get("/api/history", params={**asked, "limit": 2}).json()]
    while (after := pages[-1]["next"]) is not None:
        assert after["start"] is None  # going on from the same branches, by skipping
        more = {**asked, "skip": after["skip"], "limit": 2}
        pages.append(client.get("/api/history", params=more).json())
    assert [commit["hash"] for page in pages for commit in page["commits"]] == hashes
    refused = client.get("/api/history", params={**asked, "branches": "remote"})
    assert refused.status_code == 400


def test_graph_of_a_clone_its_branches_and_heads(client: TestClient, repo: Path) -> None:
    [clone] = cli_json("clone", "list")
    [worktree] = cli_json("worktree", "list")
    side = repo.parent / "side"
    commit(side, "on side")
    commit(repo, "on main 1")
    commit(repo, "on main 2")
    answer = client.get("/api/graph", params={"worktree": worktree["id"]}).json()
    assert answer["default_branch"] == "main"
    by_name = {branch["name"]: branch for branch in answer["branches"]}
    assert (by_name["side"]["ahead"], by_name["side"]["behind"]) == (1, 2)
    assert by_name["side"]["against"] == "main"
    assert by_name["main"]["against"] == "origin/main"
    assert by_name["main"]["ahead"] == 2
    heads = answer["heads"]
    assert [(head["main"], head["branch"]) for head in heads] == [(True, "main"), (False, "side")]
    assert (heads[0]["clone"], heads[0]["worktree"]) == (clone["id"], None)
    assert (heads[1]["clone"], heads[1]["worktree"]) == (clone["id"], worktree["id"])
    assert heads[1]["commit"] == git(side, "rev-parse", "HEAD")
    assert (heads[1]["ahead"], heads[1]["behind"], heads[1]["against"]) == (1, 2, "main")
    assert heads[0]["against"] == "origin/main"  # the default branch, against its upstream
    assert client.get("/api/graph", params={"clone": clone["id"]}).json() == answer


def test_history_and_graph_count_refs_and_heads_not_utf8(
    client: TestClient, repo: Path, raw: str
) -> None:
    """Left out, each once: the branch `raw-\\xff`, a tag so named, and the Worktree on it."""
    [clone] = cli_json("clone", "list")
    git(repo, "tag", raw)
    git(repo, "worktree", "add", "--quiet", "-b", raw, str(repo.parent / "on-raw"))
    history = client.get("/api/history", params={"clone": clone["id"]}).json()
    assert history["skipped"] == {"branch": 1, "remote": 0, "tag": 1}
    graph = client.get("/api/graph", params={"clone": clone["id"]}).json()
    assert graph["skipped"] == {"branches": 1, "heads": 1}
    assert [head["branch"] for head in graph["heads"]] == ["main", "side"]


def test_lines_of_a_graph_as_its_history_lays_them_out(client: TestClient, repo: Path) -> None:
    [clone] = cli_json("clone", "list")
    side = repo.parent / "side"
    aside = commit(side, "on side")
    commit(repo, "on main")
    asked: dict[str, Any] = {"clone": clone["id"], "branches": "local", "order": "topo"}
    listed = client.get("/api/history", params=asked).json()["commits"]
    lines = client.get("/api/graph/lines", params={**asked, "limit": 100}).json()["commits"]
    assert [(line["hash"], line["parents"]) for line in lines] == [
        (commit["hash"], commit["parents"]) for commit in listed
    ]
    assert [line["refs"] for line in lines] == [commit["refs"] for commit in listed]
    until = client.get("/api/graph/lines", params={**asked, "limit": 100, "until_commit": [aside]})
    assert until.json()["commits"][-1]["hash"] == aside
    # Repeated: until each has come, the one the walk meets last too, though given first.
    first, later = listed[0]["hash"], listed[-2]["hash"]
    both = {**asked, "limit": 100, "until_commit": [later, first]}
    assert client.get("/api/graph/lines", params=both).json()["commits"][-1]["hash"] == later
    hidden = {**asked, "limit": 100, "hide": ["side"]}
    assert aside not in {
        line["hash"] for line in client.get("/api/graph/lines", params=hidden).json()["commits"]
    }
    assert client.get("/api/graph/lines", params=asked).status_code == 400  # no limit


def test_branch_tips_only_of_a_graph(client: TestClient, repo: Path) -> None:
    [clone] = cli_json("clone", "list")
    aside = commit(repo.parent / "side", "on side")
    fork = git(repo, "rev-parse", "HEAD")
    commit(repo, "main 1")
    main = commit(repo, "main 2")
    asked: dict[str, Any] = {"clone": clone["id"], "branches": "local", "tips": "true"}
    answer = client.get("/api/history", params=asked).json()
    kept = [commit["hash"] for commit in answer["commits"]]
    assert {main, aside, fork} <= set(kept)
    assert answer["next"] is None
    by_commit = {(line["commit"], line["parent"]): line for line in answer["lines"]}
    line = by_commit[main, fork]
    assert line["count"] == 1
    assert line["newest"] == line["oldest"]
    assert by_commit[aside, fork]["count"] == 0
    assert by_commit[aside, fork]["newest"] is None
    hidden = client.get("/api/history", params={**asked, "hide": ["side"]}).json()
    assert aside not in {commit["hash"] for commit in hidden["commits"]}
    unmerged = client.get("/api/history", params={**asked, "hide": ["side"], "keep": [aside]})
    assert aside not in {commit["hash"] for commit in unmerged.json()["commits"]}  # not walked
    git(repo, "merge", "--quiet", "--no-ff", "--message", "merge side", "side")
    merged = client.get("/api/history", params={**asked, "hide": ["side"], "keep": [aside]})
    assert aside in {commit["hash"] for commit in merged.json()["commits"]}
    for wrong in ({"branches": None}, {"path": "a"}, {"search": "a"}):
        assert client.get("/api/history", params={**asked, **wrong}).status_code == 400
    plain = client.get("/api/history", params={"clone": clone["id"]}).json()
    assert plain["lines"] is None


def test_history_in_an_order_writes_the_commit_graph_file(client: TestClient, repo: Path) -> None:
    [clone] = cli_json("clone", "list")
    client.get("/api/history", params={"clone": clone["id"]})
    commit_graph.settle()
    assert commit_graph.age(repo) is None  # in the order of git: no need
    answer = client.get("/api/history", params={"clone": clone["id"], "order": "date"})
    assert answer.status_code == 200  # answered without waiting for it
    commit_graph.settle()
    assert commit_graph.age(repo) is not None
    gone = client.get("/api/history", params={"clone": clone["id"], "ref": "gone"})
    assert (gone.status_code, gone.json()["error"]) == (
        400,
        "revision 'gone' does not exist in this clone (git: fatal: Needed a single revision)",
    )


def test_a_commits_changes_and_diff(client: TestClient, repo: Path) -> None:
    [clone] = cli_json("clone", "list")
    (repo / "new.txt").write_text("one\n", encoding="utf-8")
    git(repo, "add", "new.txt")
    head = commit(repo, "add new")
    asked = {"clone": clone["id"], "commit": head[:7]}
    found = client.get("/api/changes", params=asked).json()
    assert found["commit"]["name"] == head[:7]
    assert (found["commit"]["commit"]["hash"], found["commit"]["reachable"]) == (head, True)
    assert found["commit"]["amended_as"] is None
    [group] = found["groups"]
    assert (group["from"], group["to"]) == (git(repo, "rev-parse", "HEAD~1"), head)
    assert [change["path"] for change in group["changes"]] == ["new.txt"]
    diff = client.get("/api/diff", params={**asked, "path": "new.txt"}).json()
    assert diff["patch"].endswith("@@ -0,0 +1 @@\n+one\n")
    files = client.get("/api/diff/files", params={**asked, "path": "new.txt"}).json()
    assert files == {"old": None, "new": "one\n"}
    both = client.get("/api/diff", params={**asked, "path": "new.txt", "from": "HEAD"})
    assert (both.status_code, both.json()["error"]) == (
        400,
        "commit and from are mutually exclusive",
    )
    neither = client.get("/api/diff", params={"clone": clone["id"], "path": "new.txt"})
    required = "from is required unless commit is set"
    assert (neither.status_code, neither.json()["error"]) == (400, required)


def test_a_commit_amended_away(client: TestClient, repo: Path) -> None:
    [clone] = cli_json("clone", "list")
    old = commit(repo, "first try")
    new = commit(repo, "second try", "--amend")
    assert runner.invoke(cli, ["observe"]).exit_code == 0
    found = client.get("/api/changes", params={"clone": clone["id"], "commit": old}).json()
    assert found["commit"]["commit"]["subject"] == "first try"  # the reflog keeps it
    assert (found["commit"]["reachable"], found["commit"]["amended_as"]) == (False, new)
    git(repo, "reflog", "expire", "--expire-unreachable=now", "--all")
    git(repo, "gc", "--quiet", "--prune=now")
    found = client.get("/api/changes", params={"clone": clone["id"], "commit": old}).json()
    assert found == {
        "branch": None,
        "groups": [],
        "skipped": 0,
        "commit": {"name": old, "commit": None, "reachable": False, "amended_as": new},
    }


def test_a_bare_clone_has_history_and_commits(
    client: TestClient, repo: Path, tmp_path: Path
) -> None:
    bare = clone_of(repo, tmp_path / "bare.git", bare=True)
    assert runner.invoke(cli, ["clone", "register", str(bare), "--repo", "proj"]).exit_code == 0
    found = next(found for found in cli_json("clone", "list") if found["path"].endswith("bare.git"))
    history = client.get("/api/history", params={"clone": found["id"]}).json()
    assert len(history["commits"]) == 1
    head = history["commits"][0]["hash"]
    commit = client.get("/api/changes", params={"clone": found["id"], "commit": head})
    assert commit.json()["commit"]["reachable"]
    status = client.get("/api/changes", params={"clone": found["id"]})
    assert (status.status_code, status.json()["error"]) == (
        400,
        f"{found['path']} is bare: no working tree",
    )


def test_an_unexpected_error_is_logged_not_shown(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def broken(*_: object) -> None:
        raise KeyError("branch")

    monkeypatch.setattr(serialize, "machines_json", broken)
    response = client.get("/api/machines")
    assert (response.status_code, response.json()) == (
        500,
        {"error": "internal error; see the log on laptop", "checkout": None},
    )
    [record] = [record for record in caplog.records if record.levelno == logging.ERROR]
    assert record.getMessage() == "failed: GET /api/machines"
    assert record.exc_info is not None
    assert {name: response.headers[name] for name in web.HEADERS} == web.HEADERS


def test_a_busy_database_is_503_as_it_may_pass(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    def busy(*_: object) -> None:
        raise DatabaseBusyError(5)

    monkeypatch.setattr(serialize, "machines_json", busy)
    response = client.get("/api/machines")
    assert (response.status_code, response.json()) == (
        503,
        {"error": str(DatabaseBusyError(5)), "checkout": None},
    )


def test_api_answers_have_the_security_headers(client: TestClient) -> None:
    response = client.get("/api/info")
    assert response.status_code == 200
    assert {name: response.headers[name] for name in web.HEADERS} == web.HEADERS


def test_observe_has_the_watcher_pass(client: TestClient, watcher: FakeWatcher) -> None:
    observed = client.post("/api/observe")
    assert (observed.status_code, observed.content) == (204, b"")
    watcher.outcome = PassFailed("the database is busy")
    failed = client.post("/api/observe")
    assert (failed.status_code, failed.json()) == (
        503,
        {"error": "the pass failed: the database is busy", "checkout": None},
    )
    assert watcher.triggers == ["api", "api"]
    assert client.get("/api/observe").status_code == 405


def test_daemon_is_what_status_prints(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PATH", "/nonexistent")  # no systemctl
    result = runner.invoke(cli, ["daemon", "status", "--json"])
    assert result.exit_code == 3  # not running
    assert client.get("/api/daemon").json() == json.loads(result.output)


@pytest.mark.parametrize("active_state", ["active", "failed"])
def test_the_unit_says_its_active_state(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, active_state: str
) -> None:
    """In the words of systemd (`ActiveState`), in the API and the CLI alike."""
    exit_code = 1 if active_state == "failed" else None
    state = unit.UnitState(
        installed=True, enabled=True, active_state=active_state, exit_code=exit_code
    )
    monkeypatch.setattr(unit, "unit_state", lambda: state)
    monkeypatch.setattr(unit, "installed_text", lambda: unit.MARKER)
    monkeypatch.setattr(unit, "has_linger", lambda: True)
    printed = json.loads(runner.invoke(cli, ["daemon", "status", "--json"]).output)
    served = client.get("/api/daemon").json()
    assert served == printed
    assert served["unit"] == {
        "installed": True,
        "enabled": True,
        "active_state": active_state,
        "exit_code": exit_code,
        "linger": True,
    }


def test_status_is_what_status_prints_and_is_recorded(
    paths: Paths, repo: Path, counts: Counts, watcher: FakeWatcher, monkeypatch: pytest.MonkeyPatch
) -> None:
    recorded: list[list[str]] = []

    def record(found: Any) -> None:  # noqa: ANN401 - the checks
        recorded.append([check.name for check in found])

    app = create_app(paths, counts, VERSION, watcher.observe, None, record=record)
    client = TestClient(app, base_url="http://localhost:8264")
    client.headers["Authorization"] = f"Bearer {token.token(paths)}"
    del repo
    monkeypatch.setenv("PATH", "/nonexistent")  # no systemctl, nor git
    result = runner.invoke(cli, ["status", "--json"])
    assert result.exit_code == 0, result.output
    printed, answered = json.loads(result.output), client.get("/api/status").json()
    for shown in (printed, answered):
        del shown["log"]["since"]  # now, less a day
    assert answered == printed
    names = ["git", "tmux", "sqlite", "systemd", "ionice"]
    assert [check["name"] for check in answered["checks"]] == names
    assert recorded == [names]


def test_no_docs_but_the_schema_with_the_token(client: TestClient) -> None:
    assert client.get("/docs").status_code == 404
    assert client.get("/openapi.json").status_code == 200
    assert client.get("/openapi.json", headers={"Authorization": ""}).status_code == 401


@pytest.mark.parametrize(
    "asked",
    [
        {"ref": "--output=X"},
        {"start": "--output=X", "skip": 1},
        {"ref": "--output=X", "search": "x"},
        {"branches": "local", "hide": ["--output=X"]},
        {"branches": "local", "tips": "true", "keep": ["--output=X"]},
        {"branches": "local", "order": "topo", "until_commit": ["--output=X"], "limit": 10},
    ],
)
def test_revisions_that_look_like_options_reach_git_as_revisions(
    client: TestClient, repo: Path, asked: dict[str, Any]
) -> None:
    [clone] = cli_json("clone", "list")
    where = "/api/graph/lines" if "until_commit" in asked else "/api/history"
    response = client.get(where, params={"clone": clone["id"], **asked})
    assert response.status_code != 500, response.text
    assert not (repo / "X").exists()
    assert not Path("X").exists()


def test_events_of_a_kind_of_a_newer_version_as_the_cli_lists_them(
    paths: Paths, client: TestClient
) -> None:
    with write_session(paths) as session:
        session.conn.execute(
            "INSERT INTO events VALUES (?, ?, ?, 'terminal.opened', ?, 30, '{}', NULL, NULL)",
            (uuid.uuid4().bytes, session.tick(), session.machine_id.bytes, uuid.uuid4().bytes),
        )
    [event] = client.get("/api/events", params={"kind": "terminal"}).json()
    assert [event] == cli_json("event", "list", "--kind", "terminal")
    assert (event["kind"], event["subject"]["type"]) == ("terminal.opened", "terminal")
    assert client.get(f"/api/events/{event['id']}").json() == event


def test_an_outdated_database_is_shown_with_warnings(paths: Paths, client: TestClient) -> None:
    conn = sqlite3.connect(paths.database)
    with conn:
        conn.execute("UPDATE meta SET value = 'outdated' WHERE key = 'schema_hash'")
        conn.execute("CREATE TABLE old_things (note TEXT)")
    conn.close()
    tables = client.get("/api/db/tables")
    assert tables.status_code == 200, tables.text
    assert tables.json() == cli_json("db", "tables")
    assert len(tables.json()["warnings"]) == 2
    rows = client.get("/api/db/tables/old_things").json()
    assert rows == cli_json("db", "dump", "old_things", "--reverse")
    assert rows["warnings"] == tables.json()["warnings"][:1]
