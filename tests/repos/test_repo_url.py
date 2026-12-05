import pytest

from app.core.errors import AppError, ErrorCode
from app.repos.controller import is_valid_ref, parse_repo_url, repo_api_path
from app.repos.model import RepoRef


@pytest.mark.parametrize(
    ("url", "owner", "name", "ref"),
    [
        ("https://github.com/pallets/itsdangerous", "pallets", "itsdangerous", None),
        ("https://github.com/pallets/itsdangerous/", "pallets", "itsdangerous", None),
        ("https://github.com/pallets/itsdangerous.git", "pallets", "itsdangerous", None),
        ("  https://github.com/pallets/itsdangerous  ", "pallets", "itsdangerous", None),
        ("https://github.com/a-b/x.y_z", "a-b", "x.y_z", None),
        ("https://github.com/pallets/flask/tree/main", "pallets", "flask", "main"),
        ("https://github.com/pallets/flask/tree/main/", "pallets", "flask", "main"),
        ("https://github.com/pallets/flask/tree/feature/x-1", "pallets", "flask", "feature/x-1"),
        ("https://github.com/pallets/flask/tree/v2.3.0", "pallets", "flask", "v2.3.0"),
    ],
)
def test_parse_valid_urls(url: str, owner: str, name: str, ref: str | None) -> None:
    repo = parse_repo_url(url)

    assert (repo.owner, repo.name, repo.ref) == (owner, name, ref)


@pytest.mark.parametrize(
    "url",
    [
        "",
        "github.com/pallets/flask",
        "http://github.com/pallets/flask",
        "https://gitlab.com/pallets/flask",
        "https://github.com.evil.com/pallets/flask",
        "https://github.com/pallets",
        "https://github.com/pallets/flask/issues",
        "https://github.com/pallets/flask?tab=readme",
        "https://github.com/pallets/flask#readme",
        "https://github.com/-bad/flask",
        "https://github.com/pallets/..",
        "https://github.com/pallets/.",
        "https://github.com/pallets/fla sk",
        "https://user:pass@github.com/pallets/flask",
        "https://github.com/pallets/flask/tree/../../etc",
    ],
)
def test_parse_rejects_invalid_urls(url: str) -> None:
    with pytest.raises(AppError) as caught:
        parse_repo_url(url)

    assert caught.value.code is ErrorCode.INVALID_REPO_URL
    assert caught.value.details["field"] in {"repo_url", "ref"}


def test_explicit_ref_overrides_url_ref() -> None:
    repo = parse_repo_url("https://github.com/pallets/flask/tree/main", ref="v3.0.0")

    assert repo.ref == "v3.0.0"


@pytest.mark.parametrize(
    "ref",
    [
        "main?per_page=1",
        "main#frag",
        "main%2F..",
        "../main",
        "a/../../b",
        "-upload-pack=evil",
        "/main",
        ".hidden",
        "feature/.hidden",
        "main/",
        "main.",
        "main.lock",
        "a//b",
        "main@{1}",
        "main~1",
        "main^",
        "a b",
        "a:b",
        "a\\b",
        "",
        "x" * 201,
    ],
)
def test_explicit_ref_is_strictly_validated(ref: str) -> None:
    with pytest.raises(AppError) as caught:
        parse_repo_url("https://github.com/pallets/flask", ref=ref)

    assert caught.value.code is ErrorCode.INVALID_REPO_URL
    assert caught.value.details == {"field": "ref"}


@pytest.mark.parametrize("ref", ["main", "v1.2.3", "feature/login-form", "release_2024", "a" * 40])
def test_valid_refs(ref: str) -> None:
    assert is_valid_ref(ref)


def test_api_path_encodes_ref_so_it_cannot_add_query_or_fragment() -> None:
    repo = RepoRef(owner="octo", name="demo")

    path = repo_api_path(repo, "commits", "main?per_page=1#x y")

    assert path == "/repos/octo/demo/commits/main%3Fper_page%3D1%23x%20y"


def test_api_path_keeps_slashes_inside_a_ref() -> None:
    repo = RepoRef(owner="octo", name="demo")

    assert repo_api_path(repo, "commits", "feature/x") == "/repos/octo/demo/commits/feature/x"
