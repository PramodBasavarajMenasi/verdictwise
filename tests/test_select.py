from __future__ import annotations

import json
import logging
import os
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest
from conftest import try_symlink, write_repo
from fakesiftwise import FakeSiftwise, full, running, selective
from gitrepo import GitRepo, isolated_git_env

from verdictwise import RunStatus, run_tests
from verdictwise.changes import ChangedFile, ChangeSet, ChangeStatus, FileStatus, get_changes
from verdictwise.leakcheck import assert_no_secrets
from verdictwise.select import CONFIG_FILES, Selection, check_server_url, select_tests

# Key-shaped on purpose (built at runtime), so the leak check would catch it.
TOKEN = "sk-" + "ant-" + "verdictwise-test-" + "Z" * 30

SHOP = {
    "src/shop/__init__.py": "",
    "src/shop/cart.py": "def total():\n    return 1\n",
    "src/shop/util.py": "X = 1\n",
    "tests/test_cart.py": "from shop.cart import total\n\ndef test_total():\n    assert total()\n",
    "tests/test_util.py": "import shop.util\n\ndef test_x():\n    assert shop.util.X\n",
    "docs/guide.md": "# guide\n",
}


@pytest.fixture
def fake() -> Iterator[FakeSiftwise]:
    with running() as server:
        yield server


@pytest.fixture
def shop(tmp_path: Path) -> Path:
    return write_repo(tmp_path / "repo", SHOP).resolve()


def env_for(fake: FakeSiftwise, **over: str) -> dict[str, str]:
    env = {
        "PATH": os.environ.get("PATH", ""),
        "SIFTWISE_SERVER": fake.url,
        "SIFTWISE_API_TOKEN": TOKEN,
        "SIFTWISE_REPO": "acme/shop",
    }
    env.update(over)
    return {k: v for k, v in env.items() if v != ""}


def change(*files: ChangedFile, prefix: str = "", root: str = "") -> ChangeSet:
    return ChangeSet(ChangeStatus.OK, files=files, prefix=prefix, repo_root=root)


def modified(path: str, **kw: object) -> ChangedFile:
    return ChangedFile(path, FileStatus.MODIFIED, **kw)  # type: ignore[arg-type]


def no_leak(*texts: str) -> None:
    for text in texts:
        assert_no_secrets(text, known_values=[TOKEN])


def check(sel: Selection, caplog: pytest.LogCaptureFixture | None = None) -> Selection:
    no_leak(repr(sel), caplog.text if caplog else "")
    return sel


# ---- configuration ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("unset", "expected"),
    [
        ("SIFTWISE_SERVER", "siftwise not configured (SIFTWISE_SERVER not set)"),
        ("SIFTWISE_API_TOKEN", "siftwise not configured (SIFTWISE_API_TOKEN not set)"),
    ],
)
def test_not_configured(fake: FakeSiftwise, shop: Path, unset: str, expected: str) -> None:
    sel = check(
        select_tests(shop, change(modified("src/shop/cart.py")), env=env_for(fake, **{unset: ""}))
    )
    assert (sel.mode, sel.reason) == ("full", expected)
    assert sel.to_run() is None
    assert fake.seen == []


@pytest.mark.parametrize(
    "url",
    [
        "http://example.com",
        "http://10.0.0.5:8000",
        "ftp://localhost",
        "https://user:hunter2hunter2@siftwise.example.com",
        "https://siftwise.example.com/?token=x",
        "file:///etc/passwd",
    ],
)
def test_unsafe_server_url_is_refused(shop: Path, url: str) -> None:
    env = {"SIFTWISE_SERVER": url, "SIFTWISE_API_TOKEN": TOKEN, "SIFTWISE_REPO": "a/b"}
    sel = select_tests(shop, change(modified("src/shop/cart.py")), env=env)
    assert sel.mode == "full"
    assert sel.reason.startswith("siftwise not configured")
    assert "hunter2" not in sel.reason and url not in sel.reason
    no_leak(repr(sel))


@pytest.mark.parametrize(
    "url",
    [
        "https://siftwise.example.com",
        "http://localhost:8000",
        "http://127.0.0.1",
        "http://[::1]:9/x/",
    ],
)
def test_allowed_server_urls(url: str) -> None:
    assert check_server_url(url).startswith(url.split(":")[0])


# ---- selection ----------------------------------------------------------------------------


def test_selected(fake: FakeSiftwise, shop: Path, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    fake.answer(selective(["tests/test_cart.py"]))
    sel = check(select_tests(shop, change(modified("src/shop/cart.py")), env=env_for(fake)), caplog)

    assert sel.mode == "selected"
    assert sel.node_ids == ("tests/test_cart.py",)
    assert sel.to_run() == ["tests/test_cart.py"]
    assert sel.siftwise_info is not None and sel.siftwise_info.total_known == 100
    assert "selected from history" in sel.reason

    (seen,) = fake.seen
    assert seen.path == "/select"
    assert seen.headers["Authorization"] == f"Bearer {TOKEN}"
    body = seen.body
    assert body["repo"] == "acme/shop"
    assert body["changed_files"] == ["src/shop/cart.py"]
    assert body["changed_files_known"] is True
    assert body["deleted_files"] == []
    # siftwise's own import graph: test_cart.py imports shop.cart.
    assert body["affected_files"] == {"tests/test_cart.py": ["src/shop/cart.py"]}
    assert "head" not in body and "commit_sha" not in body  # /select has no such field
    no_leak(json.dumps(body))


def test_extra_response_keys_are_ignored(fake: FakeSiftwise, shop: Path) -> None:
    fake.answer(selective(["tests/test_cart.py"], new_field_from_a_newer_siftwise={"x": 1}))
    sel = select_tests(shop, change(modified("src/shop/cart.py")), env=env_for(fake))
    assert sel.mode == "selected"


def test_python_files_run_whole_are_included(fake: FakeSiftwise, shop: Path) -> None:
    fake.answer(selective(["tests/test_cart.py"], whole=["tests/test_util.py"]))
    sel = select_tests(shop, change(modified("src/shop/cart.py")), env=env_for(fake))
    assert sel.node_ids == ("tests/test_cart.py", "tests/test_util.py")


def test_no_history_404(fake: FakeSiftwise, shop: Path) -> None:
    fake.answer({"detail": "unknown repo 'acme/shop'"}, status=404)
    sel = check(select_tests(shop, change(modified("src/shop/cart.py")), env=env_for(fake)))
    assert sel.mode == "full"
    assert sel.reason.startswith("no history for this repo")


def test_no_history_full_mode(fake: FakeSiftwise, shop: Path) -> None:
    fake.answer(full("no test history for this repo"))
    sel = select_tests(shop, change(modified("src/shop/cart.py")), env=env_for(fake))
    assert (sel.mode, sel.reason) == ("full", "siftwise: no test history for this repo")


def test_low_confidence_full_mode(fake: FakeSiftwise, shop: Path) -> None:
    """siftwise has no confidence field: 'unsure' is mode full with a reason."""
    fake.answer(full("changed file maps to no known tests: src/shop/new.py"))
    sel = select_tests(shop, change(modified("src/shop/cart.py")), env=env_for(fake))
    assert sel.mode == "full"
    assert sel.reason == "siftwise: changed file maps to no known tests: src/shop/new.py"


def test_budget_limited_is_full(fake: FakeSiftwise, shop: Path) -> None:
    fake.answer(selective(["tests/test_cart.py"], budget_limited=True))
    sel = select_tests(shop, change(modified("src/shop/cart.py")), env=env_for(fake))
    assert sel.mode == "full" and "budget" in sel.reason


# ---- siftwise unreachable or misbehaving ----------------------------------------------------


def test_timeout(fake: FakeSiftwise, shop: Path, caplog: pytest.LogCaptureFixture) -> None:
    fake.answer(selective(["tests/test_cart.py"]), delay_s=1.5)
    sel = check(
        select_tests(shop, change(modified("src/shop/cart.py")), env=env_for(fake), timeout_s=0.5),
        caplog,
    )
    assert (sel.mode, sel.reason) == ("full", "siftwise unreachable: timeout")


def test_connection_refused(shop: Path, caplog: pytest.LogCaptureFixture) -> None:
    with running() as server:
        url = server.url
    env = {"SIFTWISE_SERVER": url, "SIFTWISE_API_TOKEN": TOKEN, "SIFTWISE_REPO": "acme/shop"}
    sel = check(select_tests(shop, change(modified("src/shop/cart.py")), env=env), caplog)
    assert sel.mode == "full" and sel.reason.startswith("siftwise unreachable")


@pytest.mark.parametrize(
    ("status", "reason"),
    [(500, "siftwise error (HTTP 500)"), (401, "siftwise refused the token (HTTP 401)")],
)
def test_error_status(fake: FakeSiftwise, shop: Path, status: int, reason: str) -> None:
    fake.answer({"detail": f"boom {TOKEN}"}, status=status)  # even if the body echoed it
    sel = check(select_tests(shop, change(modified("src/shop/cart.py")), env=env_for(fake)))
    assert (sel.mode, sel.reason) == ("full", reason)


@pytest.mark.parametrize(
    ("data", "fragment"),
    [
        (None, "not JSON"),
        ([], "not a JSON object"),
        ({"mode": "selective"}, "missing 'reason'"),
        ("count", "'selected_count' has the wrong type"),
        ("bool", "'budget_limited' has the wrong type"),
        ("mode", "'mode' is not"),
        ("test", "'file_path' has the wrong type"),
    ],
)
def test_bad_json(fake: FakeSiftwise, shop: Path, data: object, fragment: str) -> None:
    if data is None:
        fake.answer(raw=b"<html>not json</html>")
    elif data == "count":
        fake.answer(selective(["tests/test_cart.py"], selected_count="1"))
    elif data == "bool":
        fake.answer(selective(["tests/test_cart.py"], budget_limited=0))
    elif data == "mode":
        fake.answer(selective(["tests/test_cart.py"], mode="partial"))
    elif data == "test":
        body = selective(["tests/test_cart.py"])
        body["tests"][0]["file_path"] = 7
        fake.answer(body)
    else:
        fake.answer(data)
    sel = select_tests(shop, change(modified("src/shop/cart.py")), env=env_for(fake))
    assert sel.mode == "full"
    assert fragment in sel.reason


def test_response_over_cap(fake: FakeSiftwise, shop: Path) -> None:
    fake.answer(selective(["tests/test_cart.py"]))
    sel = select_tests(
        shop, change(modified("src/shop/cart.py")), env=env_for(fake), max_response_bytes=100
    )
    assert sel.mode == "full" and "over 100 bytes" in sel.reason


def test_redirect_not_followed(fake: FakeSiftwise, shop: Path) -> None:
    fake.answer(
        selective(["tests/test_cart.py"]), status=302, headers={"Location": fake.url + "/elsewhere"}
    )
    sel = select_tests(shop, change(modified("src/shop/cart.py")), env=env_for(fake))
    assert sel.mode == "full" and "redirect" in sel.reason
    assert [s.path for s in fake.seen] == ["/select"]  # never went to /elsewhere


# ---- rules --------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "path",
    ["conftest.py", "tests/conftest.py", "pyproject.toml", "requirements-dev.txt",
     "sub/setup.py", "Pipfile.lock", ".siftwise.toml", ".python-version", "uv.lock"],
)  # fmt: skip
def test_config_file_change_runs_full(fake: FakeSiftwise, shop: Path, path: str) -> None:
    sel = select_tests(
        shop, change(modified("src/shop/cart.py"), modified(path)), env=env_for(fake)
    )
    assert sel.mode == "full"
    assert sel.reason.startswith("change touches config/build files")
    assert fake.seen == []


def test_config_file_renamed_away_runs_full(fake: FakeSiftwise, shop: Path) -> None:
    renamed = ChangedFile("old-setup.cfg.bak", FileStatus.RENAMED, old_path="setup.cfg")
    sel = select_tests(shop, change(renamed), env=env_for(fake))
    assert sel.mode == "full"


def test_config_file_list() -> None:
    assert {"conftest.py", "setup.py", "Pipfile", "Pipfile.lock", ".siftwise.toml"} <= CONFIG_FILES


def test_zero_tests_for_python_change_runs_full(fake: FakeSiftwise, shop: Path) -> None:
    fake.answer(selective([]))
    sel = select_tests(shop, change(modified("src/shop/cart.py")), env=env_for(fake))
    assert (sel.mode, sel.reason) == (
        "full",
        "siftwise selected 0 tests for a change to Python files",
    )


def test_zero_tests_for_docs_change_is_selected_and_empty(fake: FakeSiftwise, shop: Path) -> None:
    fake.answer(selective([]))
    sel = select_tests(shop, change(modified("docs/guide.md")), env=env_for(fake))
    assert sel.mode == "selected"
    assert sel.to_run() == []


def test_no_changes(fake: FakeSiftwise, shop: Path) -> None:
    sel = select_tests(shop, change(), env=env_for(fake))
    assert (sel.mode, sel.reason, sel.to_run()) == ("selected", "no changes against the base", [])
    assert fake.seen == []


def test_changed_test_files_always_added(fake: FakeSiftwise, shop: Path) -> None:
    (shop / "tests" / "test_new.py").write_text("def test_n():\n    pass\n", encoding="utf-8")
    fake.answer(selective(["tests/test_cart.py"]))
    changes = change(
        modified("src/shop/cart.py"),
        modified("tests/test_util.py"),
        ChangedFile("tests/test_new.py", FileStatus.UNTRACKED),
        ChangedFile("tests/test_cart.py", FileStatus.MODIFIED),  # already selected: not repeated
        ChangedFile("tests/test_removed.py", FileStatus.DELETED),
    )
    sel = select_tests(shop, changes, env=env_for(fake))
    assert sel.node_ids == ("tests/test_cart.py",)
    assert sel.also_added == ("tests/test_util.py", "tests/test_new.py")
    assert sel.to_run() == ["tests/test_cart.py", "tests/test_util.py", "tests/test_new.py"]
    body = fake.seen[0].body
    assert "tests/test_removed.py" in body["deleted_files"]


def test_deleted_test_file_from_siftwise_is_dropped(fake: FakeSiftwise, shop: Path) -> None:
    fake.answer(selective(["tests/test_cart.py", "tests/test_gone.py"]))
    changes = change(
        modified("src/shop/cart.py"), ChangedFile("tests/test_gone.py", FileStatus.DELETED)
    )
    sel = select_tests(shop, changes, env=env_for(fake))
    assert sel.node_ids == ("tests/test_cart.py",)
    assert any("tests/test_gone.py" in n and "no longer exists" in n for n in sel.notes)


def test_rename_sends_both_paths(fake: FakeSiftwise, shop: Path) -> None:
    fake.answer(selective(["tests/test_cart.py"]))
    renamed = ChangedFile("src/shop/basket.py", FileStatus.RENAMED, old_path="src/shop/cart.py")
    (shop / "src/shop/basket.py").write_text("def total():\n    return 1\n", encoding="utf-8")
    select_tests(shop, change(renamed), env=env_for(fake))
    body = fake.seen[0].body
    assert body["changed_files"] == ["src/shop/cart.py", "src/shop/basket.py"]
    assert body["deleted_files"] == ["src/shop/cart.py"]


@pytest.mark.parametrize(
    "bad", ["-p evil.py", "../outside/test_x.py", "--rootdir=/", "/etc/test_x.py"]
)
def test_unsafe_node_id_from_siftwise_is_dropped(fake: FakeSiftwise, shop: Path, bad: str) -> None:
    fake.answer(selective(["tests/test_cart.py", bad]))
    sel = select_tests(shop, change(modified("src/shop/cart.py")), env=env_for(fake))
    assert sel.node_ids == ("tests/test_cart.py",)
    assert any("dropped" in n for n in sel.notes)


def test_non_pytest_runner_is_ignored(fake: FakeSiftwise, shop: Path) -> None:
    body = selective(["tests/test_cart.py"])
    body["tests"].append({**body["tests"][0], "runner": "jest", "file_path": "web/a.test.ts"})
    fake.answer(body)
    sel = select_tests(shop, change(modified("src/shop/cart.py")), env=env_for(fake))
    assert sel.node_ids == ("tests/test_cart.py",)
    assert any("jest" in n for n in sel.notes)


@pytest.mark.parametrize(("runner", "file_path"), [(None, "tests/test_cart.py"), ("pytest", None)])
def test_unsure_test_entry_runs_full(
    fake: FakeSiftwise, shop: Path, runner: str | None, file_path: str | None
) -> None:
    body = selective(["tests/test_cart.py"])
    body["tests"][0].update(runner=runner, file_path=file_path)
    fake.answer(body)
    sel = select_tests(shop, change(modified("src/shop/cart.py")), env=env_for(fake))
    assert sel.mode == "full"


def test_change_unknown_runs_full(fake: FakeSiftwise, shop: Path) -> None:
    unknown = ChangeSet(ChangeStatus.UNKNOWN, reason="not a git repository")
    sel = select_tests(shop, unknown, env=env_for(fake))
    assert (sel.mode, sel.reason) == ("full", "the change is unknown (not a git repository)")
    assert fake.seen == []


def test_subdirectory_prefix(fake: FakeSiftwise, tmp_path: Path) -> None:
    root = write_repo(tmp_path / "mono", {f"pkg/{k}": v for k, v in SHOP.items()}).resolve()
    fake.answer(selective(["pkg/tests/test_cart.py", "other/tests/test_b.py"]))
    changes = change(modified("src/shop/cart.py"), prefix="pkg", root=str(root))
    sel = select_tests(root / "pkg", changes, env=env_for(fake))
    assert sel.node_ids == ("tests/test_cart.py",)
    assert any("other/tests/test_b.py" in n and "outside repo_path" in n for n in sel.notes)
    body = fake.seen[0].body
    assert body["changed_files"] == ["pkg/src/shop/cart.py"]
    assert body["affected_files"] == {"pkg/tests/test_cart.py": ["pkg/src/shop/cart.py"]}


def test_subdirectory_with_root_siftwise_toml_runs_full(fake: FakeSiftwise, tmp_path: Path) -> None:
    root = write_repo(
        tmp_path / "mono", {".siftwise.toml": "", **{f"pkg/{k}": v for k, v in SHOP.items()}}
    ).resolve()
    changes = change(modified("src/shop/cart.py"), prefix="pkg", root=str(root))
    sel = select_tests(root / "pkg", changes, env=env_for(fake))
    assert sel.mode == "full" and "outside repo_path" in sel.reason


def test_siftwise_toml_rules_are_sent(fake: FakeSiftwise, shop: Path) -> None:
    (shop / ".siftwise.toml").write_text(
        'always_run = ["tests/test_util.py"]\n\n[[depends]]\ntests = "tests/test_cart.py"\n'
        'on = ["docs/**"]\n',
        encoding="utf-8",
    )
    fake.answer(selective(["tests/test_cart.py"]))
    select_tests(shop, change(modified("src/shop/cart.py")), env=env_for(fake))
    body = fake.seen[0].body
    assert body["always_run"] == ["tests/test_util.py"]
    assert body["depends"] == [{"tests": "tests/test_cart.py", "on": ["docs/**"]}]


def test_invalid_siftwise_toml_runs_full(fake: FakeSiftwise, shop: Path) -> None:
    (shop / ".siftwise.toml").write_text("not = [valid", encoding="utf-8")
    sel = select_tests(shop, change(modified("src/shop/cart.py")), env=env_for(fake))
    assert sel.mode == "full" and "invalid .siftwise.toml" in sel.reason


# ---- the import graph must not read outside the repo --------------------------------------


def test_py_symlink_escaping_repo_runs_full(fake: FakeSiftwise, shop: Path, tmp_path: Path) -> None:
    outside = tmp_path / "secret.py"
    outside.write_text("SECRET = 1\n", encoding="utf-8")
    try_symlink(shop / "src" / "shop" / "leak.py", outside)
    sel = select_tests(shop, change(modified("src/shop/cart.py")), env=env_for(fake))
    assert sel.mode == "full" and "resolves outside the repo" in sel.reason
    assert fake.seen == []


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="FIFOs do not exist on Windows")
def test_py_fifo_runs_full_without_blocking(fake: FakeSiftwise, shop: Path) -> None:
    os.mkfifo(shop / "src" / "shop" / "pipe.py")  # type: ignore[attr-defined,unused-ignore]
    sel = select_tests(shop, change(modified("src/shop/cart.py")), env=env_for(fake))
    assert sel.mode == "full" and "not a regular file" in sel.reason


# ---- repo name from the origin remote -----------------------------------------------------


REMOTE_TOKEN = "ghp_" + "R" * 36


@pytest.fixture
def git_shop(tmp_path: Path) -> GitRepo:
    repo = GitRepo(tmp_path / "gitshop", isolated_git_env(tmp_path / "home"))
    for rel, body in SHOP.items():
        repo.write(rel, body)
    repo.commit_all("base")
    repo.git("checkout", "-q", "-b", "feature")
    repo.write("src/shop/cart.py", "def total():\n    return 2\n")
    return repo


def test_repo_name_from_origin_with_credentials(
    fake: FakeSiftwise, git_shop: GitRepo, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    git_shop.git(
        "remote", "add", "origin", f"https://deploy:{REMOTE_TOKEN}@github.com/acme/shop.git"
    )
    env = {**git_shop.env, **env_for(fake, SIFTWISE_REPO="")}
    env.pop("SIFTWISE_REPO", None)
    fake.answer(selective(["tests/test_cart.py"]))
    changes = get_changes(git_shop.path, env=env)
    sel = select_tests(git_shop.path, changes, env=env)

    assert sel.mode == "selected", sel.reason
    body = fake.seen[0].body
    assert body["repo"] == "acme/shop"
    for text in (repr(sel), repr(changes), json.dumps(body), caplog.text, sel.reason):
        assert_no_secrets(text, known_values=[REMOTE_TOKEN, TOKEN, "deploy:"])


@pytest.mark.parametrize("remote", [None, "nonsense", "https://deploy:" + REMOTE_TOKEN + "@host"])
def test_repo_name_unknown(fake: FakeSiftwise, git_shop: GitRepo, remote: str | None) -> None:
    if remote is not None:
        git_shop.git("remote", "add", "origin", remote)
    env = {**git_shop.env, **env_for(fake)}
    env.pop("SIFTWISE_REPO")
    sel = select_tests(git_shop.path, get_changes(git_shop.path, env=env), env=env)
    assert (sel.mode, sel.reason) == (
        "full",
        "siftwise not configured (repo name unknown; set SIFTWISE_REPO)",
    )
    assert_no_secrets(repr(sel), known_values=[REMOTE_TOKEN])


# ---- end to end ---------------------------------------------------------------------------


def test_change_select_and_run(fake: FakeSiftwise, git_shop: GitRepo) -> None:
    (git_shop.path / "pytest.ini").write_text("[pytest]\npythonpath = src\n", encoding="utf-8")
    git_shop.commit_all("ini")
    git_shop.git("branch", "-f", "main")
    git_shop.write("src/shop/cart.py", "def total():\n    return 0\n")  # breaks test_cart
    env = {**git_shop.env, **env_for(fake)}
    fake.answer(selective(["tests/test_cart.py"]))

    changes = get_changes(git_shop.path, env=env)
    sel = select_tests(git_shop.path, changes, env=env)
    assert sel.to_run() == ["tests/test_cart.py"]
    result = run_tests(git_shop.path, sel.to_run(), python=sys.executable, timeout_s=120)
    assert result.status is RunStatus.COMPLETED, result.reason
    assert [(t.node_id, t.outcome.value) for t in result.tests] == [
        ("tests/test_cart.py::test_total", "failed")
    ]
