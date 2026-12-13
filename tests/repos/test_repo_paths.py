import pytest

from app.repos.controller import normalize_repo_path


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("pkg/area.py", "pkg/area.py"),
        ("pkg\\area.py", "pkg/area.py"),
        ("./pkg/./area.py", "pkg/area.py"),
        (".\\pkg\\sub\\mod.py", "pkg/sub/mod.py"),
        ("README.md", "README.md"),
        (".hidden/x.py", ".hidden/x.py"),
    ],
)
def test_paths_are_normalized_to_posix(path: str, expected: str) -> None:
    assert normalize_repo_path(path) == expected


@pytest.mark.parametrize(
    "path",
    [
        "",
        "   ",
        ".",
        "./",
        "C:\\x",
        "C:x",
        "c:/x/y.py",
        "/etc/passwd",
        "\\etc\\passwd",
        "\\\\server\\share\\x.py",
        "..\\x",
        "../x",
        "pkg/../../x",
        "pkg\\..\\x",
        "pkg//x.py",
        "pkg/",
        "pkg/x.py\x00",
        "file.py:stream",
    ],
)
def test_unsafe_paths_are_refused(path: str) -> None:
    assert normalize_repo_path(path) is None
