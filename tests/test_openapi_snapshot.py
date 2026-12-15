from scripts.export_openapi import SNAPSHOT, build_openapi, render_openapi


def test_ui_openapi_snapshot_matches_the_api() -> None:
    expected = render_openapi(build_openapi())

    assert SNAPSHOT.read_text(encoding="utf-8") == expected, (
        "The API changed: run 'uv run python -m scripts.export_openapi', then 'npm run gen:api' in web/"
    )
