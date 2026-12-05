from __future__ import annotations

import os
import sys
from collections.abc import Callable
from pathlib import Path

import pytest
from gitrepo import GitRepo, isolated_git_env, lines

from verdictwise import UnsafeInputError
from verdictwise.changes import ChangedFile, ChangeSet, ChangeStatus, FileStatus, get_changes

MakeGit = Callable[..., GitRepo]


@pytest.fixture
def git_env(tmp_path: Path) -> dict[str, str]:
    return isolated_git_env(tmp_path / "home")


@pytest.fixture
def make_git(tmp_path: Path, git_env: dict[str, str]) -> MakeGit:
    def make(name: str = "repo", branch: str = "main") -> GitRepo:
        return GitRepo(tmp_path / name, git_env, branch)

    return make


@pytest.fixture
def feature_repo(make_git: MakeGit) -> GitRepo:
    """main has app.py (10 lines) and keep.txt; HEAD is on a new branch 'feature'."""
    repo = make_git()
    repo.write("app.py", lines(10))
    repo.write("keep.txt", "keep\n")
    repo.commit_all("base")
    repo.git("checkout", "-q", "-b", "feature")
    return repo


def changes(repo: GitRepo, base: str | None = None, **kw: object) -> ChangeSet:
    result = get_changes(repo.path, base, env=repo.env, **kw)  # type: ignore[arg-type]
    return result


def ok(repo: GitRepo, base: str | None = None, **kw: object) -> dict[str, ChangedFile]:
    result = changes(repo, base, **kw)
    assert result.status is ChangeStatus.OK, result.reason
    return {f.path: f for f in result.files}


def edit_line(text: str, line_no: int, new: str) -> str:
    parts = text.splitlines(keepends=True)
    parts[line_no - 1] = new + "\n"
    return "".join(parts)


# ---- what is included -------------------------------------------------------------------


def test_committed_change_only(feature_repo: GitRepo) -> None:
    feature_repo.write("app.py", edit_line(lines(10), 4, "changed"))
    feature_repo.commit_all("change")
    result = changes(feature_repo)
    assert result.status is ChangeStatus.OK
    assert result.base_ref == "main" and result.base_source == "auto"
    assert len(result.head) >= 40 and len(result.merge_base) >= 40
    assert result.head != result.merge_base
    assert result.prefix == ""
    (f,) = result.files
    assert (f.path, f.status, f.changed_lines) == ("app.py", FileStatus.MODIFIED, ((4, 4),))


def test_unstaged_change_only(feature_repo: GitRepo) -> None:
    feature_repo.write("app.py", edit_line(lines(10), 2, "unstaged"))
    files = ok(feature_repo)
    assert files["app.py"].changed_lines == ((2, 2),)
    assert set(files) == {"app.py"}


def test_staged_change_only(feature_repo: GitRepo) -> None:
    feature_repo.write("app.py", edit_line(lines(10), 7, "staged"))
    feature_repo.git("add", "app.py")
    files = ok(feature_repo)
    assert files["app.py"].changed_lines == ((7, 7),)


def test_committed_staged_and_unstaged_together(feature_repo: GitRepo) -> None:
    text = edit_line(lines(10), 1, "committed")
    feature_repo.write("app.py", text)
    feature_repo.commit_all()
    text = edit_line(text, 5, "staged")
    feature_repo.write("app.py", text)
    feature_repo.git("add", "app.py")
    feature_repo.write("app.py", edit_line(text, 9, "unstaged"))
    feature_repo.write("keep.txt", "keep\nmore\n")  # unstaged, another file
    files = ok(feature_repo)
    assert files["app.py"].changed_lines == ((1, 1), (5, 5), (9, 9))
    assert files["keep.txt"].changed_lines == ((2, 2),)


def test_new_file_committed(feature_repo: GitRepo) -> None:
    feature_repo.write("new.py", lines(3))
    feature_repo.commit_all()
    f = ok(feature_repo)["new.py"]
    assert (f.status, f.changed_lines, f.binary) == (FileStatus.ADDED, ((1, 3),), False)


def test_untracked_included_and_ignored_excluded(feature_repo: GitRepo) -> None:
    feature_repo.write(".gitignore", "*.log\nbuild/\n")
    feature_repo.commit_all()
    feature_repo.write("notes.py", "a\nb\nc")  # no final newline: still 3 lines
    feature_repo.write("empty.py", "")
    feature_repo.write("debug.log", "ignored\n")
    feature_repo.write("build/out.py", "ignored\n")
    files = ok(feature_repo)
    assert files["notes.py"].status is FileStatus.UNTRACKED
    assert files["notes.py"].changed_lines == ((1, 3),)
    assert files["empty.py"].changed_lines == ()
    assert "debug.log" not in files and "build/out.py" not in files


def test_deleted_file_uses_old_side(feature_repo: GitRepo) -> None:
    feature_repo.git("rm", "-q", "app.py")
    feature_repo.commit_all()
    f = ok(feature_repo)["app.py"]
    assert f.status is FileStatus.DELETED
    assert f.lines_side == "old"
    assert f.changed_lines == ((1, 10),)


def test_rename_without_edits(feature_repo: GitRepo) -> None:
    feature_repo.git("mv", "app.py", "moved.py")
    feature_repo.commit_all()
    files = ok(feature_repo)
    f = files["moved.py"]
    assert (f.status, f.old_path, f.changed_lines) == (FileStatus.RENAMED, "app.py", ())
    assert "app.py" not in files


def test_rename_with_edits(feature_repo: GitRepo) -> None:
    feature_repo.git("mv", "app.py", "moved.py")
    feature_repo.write("moved.py", edit_line(lines(10), 6, "edited"))
    feature_repo.git("add", "moved.py")
    f = ok(feature_repo)["moved.py"]
    assert (f.status, f.old_path, f.changed_lines) == (FileStatus.RENAMED, "app.py", ((6, 6),))


def test_binary_files(feature_repo: GitRepo) -> None:
    feature_repo.write("img.bin", b"\x89PNG\x00\x01\x02" * 50)
    feature_repo.commit_all()
    feature_repo.write("raw.dat", b"abc\x00def")
    files = ok(feature_repo)
    assert files["img.bin"].binary and not files["img.bin"].lines_known
    assert files["img.bin"].changed_lines == ()
    assert files["raw.dat"].binary and files["raw.dat"].status is FileStatus.UNTRACKED


def test_paths_with_spaces_and_non_ascii(feature_repo: GitRepo) -> None:
    committed = "dir with space/naïve 文件.py"
    untracked = "über ✓/ünï cödé.py"
    feature_repo.write(committed, lines(2))
    feature_repo.commit_all()
    feature_repo.write(untracked, lines(4))
    files = ok(feature_repo)
    assert files[committed].changed_lines == ((1, 2),)
    assert files[untracked].changed_lines == ((1, 4),)


@pytest.mark.skipif(
    sys.platform == "win32", reason="Windows file names cannot contain tabs or newlines"
)
def test_paths_with_tab_and_newline(feature_repo: GitRepo) -> None:
    feature_repo.write("tab\there.py", lines(1))
    feature_repo.commit_all()
    feature_repo.write("new\nline.py", lines(2))
    files = ok(feature_repo)
    assert files["tab\there.py"].changed_lines == ((1, 1),)
    assert files["new\nline.py"].changed_lines == ((1, 2),)


def test_multi_hunk_insert_only_and_delete_only(feature_repo: GitRepo) -> None:
    feature_repo.write("long.py", lines(20))
    feature_repo.git("add", "long.py")
    feature_repo.git("commit", "-q", "-m", "long")
    feature_repo.git("branch", "-f", "main")  # long.py is part of the base
    parts = lines(20).splitlines(keepends=True)
    parts[2] = "changed 3\n"  # modify line 3
    parts.insert(10, "inserted a\n")  # insert two lines after line 10
    parts.insert(11, "inserted b\n")
    del parts[16:18]  # delete original lines 15-16 (now at 17-18)
    feature_repo.write("long.py", "".join(parts))
    f = ok(feature_repo)["long.py"]
    assert f.changed_lines == ((3, 3), (11, 12))
    assert f.deleted_after == (16,)  # original line 14 is new line 16


def test_delete_at_top_of_file(feature_repo: GitRepo) -> None:
    feature_repo.write("app.py", "".join(lines(10).splitlines(keepends=True)[2:]))
    f = ok(feature_repo)["app.py"]
    assert f.changed_lines == ()
    assert f.deleted_after == (0,)


# ---- base branch ------------------------------------------------------------------------


def test_base_given_explicitly(feature_repo: GitRepo) -> None:
    feature_repo.write("app.py", edit_line(lines(10), 3, "x"))
    feature_repo.commit_all("one")
    feature_repo.git("tag", "checkpoint")
    feature_repo.write("app.py", edit_line(edit_line(lines(10), 3, "x"), 8, "y"))
    feature_repo.commit_all("two")
    result = changes(feature_repo, "checkpoint")
    assert result.base_ref == "checkpoint" and result.base_source == "given"
    assert result.files[0].changed_lines == ((8, 8),)


def test_auto_detects_master(make_git: MakeGit) -> None:
    repo = make_git(branch="master")
    repo.write("a.py", "a\n")
    repo.commit_all()
    repo.git("checkout", "-q", "-b", "feature")
    repo.write("a.py", "b\n")
    result = changes(repo)
    assert result.status is ChangeStatus.OK
    assert (result.base_ref, result.base_source) == ("master", "auto")


def test_auto_detects_origin_main(make_git: MakeGit) -> None:
    repo = make_git(branch="trunk")
    repo.write("a.py", "a\n")
    repo.commit_all()
    repo.git("update-ref", "refs/remotes/origin/main", "HEAD")
    result = changes(repo)
    assert (result.status, result.base_ref) == (ChangeStatus.OK, "origin/main")


def test_on_main_itself_lists_uncommitted(make_git: MakeGit) -> None:
    repo = make_git()
    repo.write("a.py", "a\n")
    repo.commit_all()
    repo.write("a.py", "b\n")
    files = ok(repo)
    assert files["a.py"].changed_lines == ((1, 1),)


def test_base_not_found_is_unknown(feature_repo: GitRepo) -> None:
    result = changes(feature_repo, "no-such-branch")
    assert result.status is ChangeStatus.UNKNOWN
    assert "not found" in result.reason


def test_no_auto_base_is_unknown(make_git: MakeGit) -> None:
    repo = make_git(branch="trunk")
    repo.write("a.py", "a\n")
    repo.commit_all()
    result = changes(repo)
    assert result.status is ChangeStatus.UNKNOWN
    assert "no base branch found" in result.reason


@pytest.mark.parametrize("ref", ["-x", "--output=/tmp/x", "main\nx", "ma\x00in", "a" * 300])
def test_unsafe_ref_is_refused(feature_repo: GitRepo, ref: str) -> None:
    with pytest.raises(UnsafeInputError):
        changes(feature_repo, ref)


# ---- unknown, never a guess -------------------------------------------------------------


def test_not_a_git_repo(tmp_path: Path, git_env: dict[str, str]) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()
    result = get_changes(plain, env=git_env)
    assert result.status is ChangeStatus.UNKNOWN
    assert result.reason == "not a git repository"


def test_git_not_installed(feature_repo: GitRepo, tmp_path: Path) -> None:
    empty = tmp_path / "empty-bin"
    empty.mkdir()
    result = get_changes(feature_repo.path, env=feature_repo.env | {"PATH": str(empty)})
    assert result.status is ChangeStatus.UNKNOWN
    assert "git is not installed" in result.reason


def test_git_inside_repo_is_refused(feature_repo: GitRepo) -> None:
    bin_dir = feature_repo.path / "bin"
    bin_dir.mkdir()
    fake = bin_dir / ("git.exe" if sys.platform == "win32" else "git")
    fake.write_text("planted", encoding="utf-8")
    fake.chmod(0o755)
    env = feature_repo.env | {"PATH": str(bin_dir) + os.pathsep + feature_repo.env["PATH"]}
    result = get_changes(feature_repo.path, env=env)
    assert result.status is ChangeStatus.UNKNOWN
    assert "inside the repo" in result.reason


def test_unborn_head(make_git: MakeGit) -> None:
    repo = make_git()
    repo.write("a.py", "a\n")
    result = changes(repo)
    assert result.status is ChangeStatus.UNKNOWN
    assert "no commits" in result.reason


def test_shallow_clone_without_merge_base(make_git: MakeGit, tmp_path: Path) -> None:
    origin = make_git("origin")
    origin.write("a.py", "a\n")
    origin.commit_all("A")
    origin.git("checkout", "-q", "-b", "feature")
    origin.write("b.py", "b\n")
    origin.commit_all("C")
    origin.git("checkout", "-q", "main")
    origin.write("a.py", "a2\n")
    origin.commit_all("B")
    clone_path = tmp_path / "clone"
    origin.git(
        "clone", "-q", "--depth", "1", "--no-single-branch", "--branch", "feature",
        origin.path.as_uri(), str(clone_path),
    )  # fmt: skip
    clone = GitRepo(clone_path, origin.env, init=False)
    result = changes(clone, "origin/main")
    assert result.status is ChangeStatus.UNKNOWN
    assert "shallow clone? run git fetch --unshallow" in result.reason


def test_output_over_cap_is_unknown(feature_repo: GitRepo) -> None:
    feature_repo.write("app.py", lines(5000, "different"))
    result = changes(feature_repo, output_cap=1000)
    assert result.status is ChangeStatus.UNKNOWN
    assert "cap" in result.reason


def test_total_time_budget(feature_repo: GitRepo) -> None:
    result = changes(feature_repo, total_timeout_s=0.001)
    assert result.status is ChangeStatus.UNKNOWN
    assert "time" in result.reason


def test_too_many_untracked_files(feature_repo: GitRepo) -> None:
    junk = feature_repo.path / "venvish"
    junk.mkdir()
    for i in range(6):
        (junk / f"f{i}.py").write_bytes(b"")
    result = changes(feature_repo, max_untracked=5)
    assert result.status is ChangeStatus.UNKNOWN
    assert result.reason == ("too many untracked files (6); add them to .gitignore (e.g. a venv)")
    assert changes(feature_repo, max_untracked=6).status is ChangeStatus.OK  # the limit is ">"


def test_untracked_file_limit_default() -> None:
    import inspect

    from verdictwise.changes import MAX_UNTRACKED_FILES

    assert MAX_UNTRACKED_FILES == 2000
    default = inspect.signature(get_changes).parameters["max_untracked"].default
    assert default == MAX_UNTRACKED_FILES


# ---- subdirectory repo_path -------------------------------------------------------------


def test_subdirectory_repo_path(feature_repo: GitRepo) -> None:
    feature_repo.write("pkg/sub/mod.py", lines(3))
    feature_repo.commit_all("add pkg")
    feature_repo.git("branch", "-f", "main")
    feature_repo.write("pkg/sub/mod.py", edit_line(lines(3), 2, "changed"))
    feature_repo.write("pkg/sub/new.py", "x\n")  # untracked inside
    feature_repo.write("outside.py", "y\n")  # untracked outside
    feature_repo.write("app.py", edit_line(lines(10), 1, "outside change"))
    result = get_changes(feature_repo.path / "pkg" / "sub", env=feature_repo.env)
    assert result.status is ChangeStatus.OK, result.reason
    assert result.prefix == "pkg/sub"
    assert Path(result.repo_root) == feature_repo.path.resolve()
    files = {f.path: f for f in result.files}
    assert set(files) == {"mod.py", "new.py"}
    assert files["mod.py"].changed_lines == ((2, 2),)
    assert any("subdirectory" in n for n in result.notes)


# ---- submodules -------------------------------------------------------------------------


def test_submodule_pointer_change_without_recursing(make_git: MakeGit, tmp_path: Path) -> None:
    sub = make_git("subsrc")
    sub.write("s.py", "s\n")
    sub.commit_all()
    repo = make_git()
    repo.write("a.py", "a\n")
    repo.git("-c", "protocol.file.allow=always", "submodule", "add", "-q", sub.path.as_uri(), "mod")
    repo.commit_all("add submodule")
    repo.git("checkout", "-q", "-b", "feature")
    inner = GitRepo(repo.path / "mod", repo.env, init=False)
    inner.write("s.py", "s2\n")
    inner.commit_all("bump")
    inner.write("dirty.py", "only dirty\n")  # dirty content inside the submodule is ignored
    files = ok(repo)
    assert set(files) == {"mod"}
    assert files["mod"].status is FileStatus.MODIFIED
    assert not files["mod"].lines_known


# ---- a repo's own config must not run commands ------------------------------------------


MARKER_SCRIPT = """\
import pathlib, sys
pathlib.Path(sys.argv[1]).write_text("ran")
if not sys.stdin.isatty():
    sys.stdout.buffer.write(sys.stdin.buffer.read())
"""


def _marker_cmd(script: Path, marker: Path) -> str:
    py = Path(sys.executable).as_posix()
    return f'"{py}" "{script.as_posix()}" "{marker.as_posix()}"'


def test_repo_config_commands_do_not_run(feature_repo: GitRepo, tmp_path: Path) -> None:
    script = tmp_path / "marker.py"
    script.write_text(MARKER_SCRIPT, encoding="utf-8")
    markers = {k: tmp_path / f"ran-{k}" for k in ("ext", "fsmonitor", "filter", "textconv")}

    def cmd(kind: str) -> str:
        return _marker_cmd(script, markers[kind])

    feature_repo.write(".gitattributes", "*.txt filter=evil diff=evil\n")
    feature_repo.write("data.txt", "one\ntwo\n")
    feature_repo.commit_all("attrs")
    feature_repo.git("branch", "-f", "main")  # data.txt is part of the base
    feature_repo.git("config", "diff.external", cmd("ext"))
    feature_repo.git("config", "core.fsmonitor", cmd("fsmonitor"))
    feature_repo.git("config", "filter.evil.clean", cmd("filter"))
    feature_repo.git("config", "diff.evil.textconv", cmd("textconv"))

    # Control: plain git does run them, so this test can detect a regression.
    feature_repo.write("data.txt", "one\nTWO\n")
    feature_repo.git("diff", "HEAD", check=False)
    for kind in ("ext", "fsmonitor", "filter"):
        assert markers[kind].exists(), f"control: {kind} command did not run in plain git"
    for m in markers.values():
        m.unlink(missing_ok=True)

    feature_repo.write("data.txt", "one\ntwo\nthree\n")  # new content and stat: must re-clean
    result = changes(feature_repo)
    assert result.status is ChangeStatus.OK, result.reason
    ran = sorted(k for k, m in markers.items() if m.exists())
    assert ran == [], f"repo config commands ran: {ran}"
    files = {f.path: f for f in result.files}
    assert files["data.txt"].changed_lines == ((3, 3),)
    assert any("evil" in n for n in result.notes)


def _filter_repo(repo: GitRepo, tmp_path: Path, name: str) -> tuple[Path, str]:
    script = tmp_path / "marker.py"
    script.write_text(MARKER_SCRIPT, encoding="utf-8")
    marker = tmp_path / f"ran-{name}"
    repo.write(".gitattributes", f"*.txt filter={name}\n")
    repo.write("data.txt", "one\n")
    repo.commit_all("attrs")
    return marker, _marker_cmd(script, marker)


def test_local_filter_override_is_what_blocks_the_filter(
    feature_repo: GitRepo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With only the override switched off (all other hardening on), the filter does run."""
    import verdictwise.changes as changes_mod

    marker, cmd = _filter_repo(feature_repo, tmp_path, "evil")
    feature_repo.git("config", "filter.evil.clean", cmd)
    feature_repo.write("data.txt", "one\ntwo\n")

    monkeypatch.setattr(changes_mod, "_local_filters", lambda git: [])
    assert changes(feature_repo).status is ChangeStatus.OK
    assert marker.exists(), "without the override the filter should run"

    marker.unlink()
    monkeypatch.undo()
    feature_repo.write("data.txt", "one\ntwo\nthree\n")
    assert changes(feature_repo).status is ChangeStatus.OK
    assert not marker.exists()


def test_global_filter_is_not_overridden(feature_repo: GitRepo, tmp_path: Path) -> None:
    """Filters from the user's own global config (e.g. git-lfs) keep working."""
    marker, cmd = _filter_repo(feature_repo, tmp_path, "lfsish")
    feature_repo.git("config", "--global", "filter.lfsish.clean", cmd)
    feature_repo.write("data.txt", "one\ntwo\n")
    result = changes(feature_repo)
    assert result.status is ChangeStatus.OK, result.reason
    assert marker.exists()
    assert not any("filters not run" in n for n in result.notes)


def test_untracked_symlink_escaping_repo_is_skipped(feature_repo: GitRepo, tmp_path: Path) -> None:
    from conftest import try_symlink

    outside = tmp_path / "secret.txt"
    outside.write_text("outside\n", encoding="utf-8")
    try_symlink(feature_repo.path / "link.txt", outside)
    result = changes(feature_repo)
    assert result.status is ChangeStatus.OK
    assert "link.txt" not in {f.path for f in result.files}
    assert any("link.txt" in n and "outside the repo" in n for n in result.notes)


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="FIFOs do not exist on Windows")
def test_untracked_fifo_is_not_opened(feature_repo: GitRepo) -> None:
    os.mkfifo(feature_repo.path / "pipe")  # type: ignore[attr-defined,unused-ignore]  # opening it for reading would block forever
    result = changes(feature_repo, total_timeout_s=60)
    assert result.status is ChangeStatus.OK
    f = {x.path: x for x in result.files}.get("pipe")
    if f is not None:  # git may or may not list a FIFO as untracked
        assert not f.lines_known
