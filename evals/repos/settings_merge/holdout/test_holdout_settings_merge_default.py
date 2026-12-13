from settings_merge.merge import merge_settings


def test_holdout_none_is_skipped_by_default() -> None:
    assert merge_settings({"x": "on", "y": 1}, {"x": None, "y": 2}) == {"x": "on", "y": 2}
