"""Cleaning untrusted text before it reaches an agent."""

from __future__ import annotations

import tempfile
from pathlib import Path

import pytest

from verdictwise.scrub import REDACTED, Scrubber, secrets_from_env

HOME = str(Path.home())


def scrubber(repo: Path | None = None, **env: str) -> Scrubber:
    return Scrubber(repo, env)


def test_ansi_and_control_characters_are_removed() -> None:
    s = scrubber()
    text = "\x1b[31;1mred\x1b[0m \x1b]0;title\x07ok\x00\x07\x08 \u202eevil\u202c \x9b2Jx"
    assert s.line(text) == "red ok evil x"


def test_newlines_kept_only_in_blocks() -> None:
    s = scrubber()
    assert s.line("a\nb\r\nc\td") == "a b c d"
    assert s.block("a\nb\r\n\nc\td") == "a\nb\nc d"


def test_block_keeps_the_last_lines() -> None:
    lines = "\n".join(f"line {i}" for i in range(40))
    out = scrubber().block(lines, max_lines=15).splitlines()
    assert out[0] == "... (25 earlier lines not shown)"
    assert out[1:] == [f"line {i}" for i in range(25, 40)]


def test_first_line_and_caps() -> None:
    s = scrubber()
    assert s.first_line("\n  first\nsecond") == "first"
    assert s.line("x" * 50, 10) == "xxxxxxx..."


def test_secret_values_from_env_names() -> None:
    env = {
        "MY_API_KEY": "key-value-123",
        "db_password": "hunter2hunter2",
        "GITHUB_TOKEN": "short",  # under 8 characters: not treated as a secret
        "CLIENT_SECRET": "s" * 8,
        "AZURE_CREDENTIALS": "cred-cred-cred",
        "PATH": "not-a-secret-at-all",
    }
    assert set(secrets_from_env(env)) == {
        "key-value-123",
        "hunter2hunter2",
        "s" * 8,
        "cred-cred-cred",
    }
    s = Scrubber(None, env)
    out = s.line("k=key-value-123 p=hunter2hunter2 t=short path=not-a-secret-at-all")
    assert out == f"k={REDACTED} p={REDACTED} t=short path=not-a-secret-at-all"


def test_secret_split_by_escape_codes_is_still_redacted() -> None:
    s = Scrubber(None, {"SIFTWISE_API_TOKEN": "abcdefgh12345"})
    assert s.line("token abcd\x1b[0mefgh12345") == f"token {REDACTED}"


def test_key_like_strings_are_redacted() -> None:
    gh = "ghp_" + "a" * 36
    assert scrubber().line(f"push with {gh}") == f"push with {REDACTED}"


def test_repo_paths_become_relative(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    s = scrubber(repo)
    win = str(repo / "tests" / "test_a.py")
    posix = win.replace("\\", "/")
    assert s.line(f"File {win}:12 in test") == "File tests/test_a.py:12 in test"
    assert s.line(f"File {posix}:12") == "File tests/test_a.py:12"
    assert s.line(f"cwd {repo}") == "cwd ."


def test_sibling_with_the_same_prefix_is_not_the_repo(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    other = tmp_path / "repo2" / "x.py"
    out = scrubber(repo).line(f"see {other}")
    assert out == "see <abs>/x.py"  # outside the repo, not "see 2/x.py"


@pytest.mark.parametrize(
    ("path", "shown"),
    [
        (str(Path(tempfile.gettempdir()) / "verdictwise-x" / "junit.xml"), "<abs>/junit.xml"),
        (str(Path(HOME) / "Documents" / "proj" / "a.py"), "<abs>/a.py"),
        ("/usr/lib/python3.12/json/decoder.py:337", "<abs>/decoder.py:337"),
        ("/home/alice/.venv/bin/python", "<abs>/python"),
        ("D:\\secret-project\\build\\out.log", "<abs>/out.log"),
        # pytest prints frames outside the rootdir as relative paths that climb out of it.
        ("..\\..\\..\\Roaming\\uv\\python\\Lib\\importlib\\__init__.py:90", "<abs>/__init__.py:90"),
        # Short POSIX paths (on Linux the temp dir is just "/tmp").
        ("/tmp", "<abs>/tmp"),
        ("/tmp/x.py", "<abs>/x.py"),
        ("/usr/lib/python3.12/os.py", "<abs>/os.py"),
    ],
)
def test_every_path_outside_the_repo_is_a_file_name_only(path: str, shown: str) -> None:
    assert scrubber().line(f"at {path} in f") == f"at {shown} in f"


@pytest.mark.parametrize(
    ("path", "shown"),
    [
        (
            "C:\\Python312\\Lib\\site-packages\\requests\\api.py:59",
            "<abs>/site-packages/requests/api.py:59",
        ),
        (
            "/home/alice/.venv/lib/python3.12/site-packages/requests/adapters.py:12",
            "<abs>/site-packages/requests/adapters.py:12",
        ),
        ("/usr/lib/python3/dist-packages/yaml/scanner.py", "<abs>/dist-packages/yaml/scanner.py"),
        ("../../lib/python3.12/site-packages/x.py", "<abs>/site-packages/x.py"),
        # A site-packages folder inside another one: the innermost names the library.
        ("/opt/site-packages/env/Lib/site-packages/pkg/m.py", "<abs>/site-packages/pkg/m.py"),
    ],
)
def test_site_packages_frames_keep_the_library_part(path: str, shown: str) -> None:
    assert scrubber().line(f"at {path} in f") == f"at {shown} in f"


@pytest.mark.parametrize(
    "text",
    [
        "see https://example.com/a/b",
        "ratio 1/2/3 and and/or",
        "tests/test_a.py::test_x[a/b]",
        "<tmp>/x and ~/y",
    ],
)
def test_text_that_is_not_an_absolute_path_is_kept(text: str) -> None:
    assert scrubber().line(text) == text
