from settings_merge.merge import merge_settings, parse_bool


def test_new_keys_are_added() -> None:
    assert merge_settings({"a": 1}, {"b": 2}) == {"a": 1, "b": 2}


def test_no_override() -> None:
    assert merge_settings({"a": 1}) == {"a": 1}


def test_keep_none_copies_none() -> None:
    assert merge_settings({"a": 1}, {"a": None}, keep_none=True) == {"a": None}


def test_inputs_are_not_changed() -> None:
    base = {"a": 1}
    merge_settings(base, {"a": 2})
    assert base == {"a": 1}


def test_parse_bool() -> None:
    assert parse_bool(" YES ")
    assert not parse_bool("off")
