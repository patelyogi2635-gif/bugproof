from textwrap import dedent

import pytest

from app.core.config import Settings
from app.repomap.controller import (
    build_module_index,
    new_parser,
    package_parts,
    parse_outline,
    resolve_file_imports,
    resolve_import,
)
from app.repomap.model import RawImport

FLAT = [
    "pkg/__init__.py",
    "pkg/core.py",
    "pkg/utils.py",
    "pkg/sub/__init__.py",
    "pkg/sub/deep.py",
    "tests/test_core.py",
    "setup.py",
]
SRC = ["src/lib/__init__.py", "src/lib/api.py", "src/lib/helpers.py", "tests/test_api.py"]


def raw_imports(text: str, settings: Settings) -> list[RawImport]:
    return parse_outline("pkg/mod.py", dedent(text), new_parser(), settings)[1]


def as_tuples(imports: list[RawImport]) -> list[tuple[int, str, list[str]]]:
    return [(item.level, item.module, item.names) for item in imports]


def test_import_statements_are_collected_in_source_order(settings: Settings) -> None:
    imports = raw_imports(
        """
        import os, sys as system
        import a.b.c as abc
        from collections import OrderedDict, defaultdict as dd
        from . import sibling
        from .. import parent_mod
        from ..pkg.mod import thing
        from .star import *
        from __future__ import annotations
        """,
        settings,
    )

    assert as_tuples(imports) == [
        (0, "os", []),
        (0, "sys", []),
        (0, "a.b.c", []),
        (0, "collections", ["OrderedDict", "defaultdict"]),
        (1, "", ["sibling"]),
        (2, "", ["parent_mod"]),
        (2, "pkg.mod", ["thing"]),
        (1, "star", ["*"]),
    ]


def test_imports_inside_functions_and_blocks_are_collected(settings: Settings) -> None:
    imports = raw_imports(
        """
        try:
            import ujson as json
        except ImportError:
            import json

        if TYPE_CHECKING:
            from pkg.types import Thing

        def lazy():
            import heavy.module
            return heavy
        """,
        settings,
    )

    assert [item.module for item in imports] == ["ujson", "json", "pkg.types", "heavy.module"]


def test_module_index_flat_layout() -> None:
    index = build_module_index(sorted(FLAT))

    assert index["pkg"] == "pkg/__init__.py"
    assert index["pkg.core"] == "pkg/core.py"
    assert index["pkg.sub"] == "pkg/sub/__init__.py"
    assert index["pkg.sub.deep"] == "pkg/sub/deep.py"
    assert index["tests.test_core"] == "tests/test_core.py"
    assert index["setup"] == "setup.py"


def test_module_index_src_layout() -> None:
    index = build_module_index(sorted(SRC))

    assert index["lib"] == "src/lib/__init__.py"
    assert index["lib.api"] == "src/lib/api.py"
    assert index["src.lib.api"] == "src/lib/api.py"


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("pkg/core.py", ["pkg"]),
        ("pkg/__init__.py", ["pkg"]),
        ("pkg/sub/deep.py", ["pkg", "sub"]),
        ("pkg/sub/__init__.py", ["pkg", "sub"]),
        ("setup.py", []),
    ],
)
def test_package_parts(path: str, expected: list[str]) -> None:
    assert package_parts(path, build_module_index(sorted(FLAT))) == expected


@pytest.mark.parametrize(
    ("importer", "raw", "targets", "external"),
    [
        ("pkg/core.py", RawImport(level=0, module="pkg.utils"), ["pkg/utils.py"], None),
        ("pkg/core.py", RawImport(level=0, module="pkg", names=["utils"]), ["pkg/utils.py"], None),
        ("pkg/core.py", RawImport(level=0, module="pkg.utils", names=["helper"]), ["pkg/utils.py"], None),
        (
            "pkg/core.py",
            RawImport(level=0, module="pkg", names=["utils", "VERSION"]),
            ["pkg/__init__.py", "pkg/utils.py"],
            None,
        ),
        ("pkg/core.py", RawImport(level=0, module="pkg.sub.deep.missing"), ["pkg/sub/deep.py"], None),
        ("pkg/core.py", RawImport(level=0, module="requests.adapters"), [], "requests"),
        ("pkg/core.py", RawImport(level=0, module="os", names=["path"]), [], "os"),
        ("pkg/core.py", RawImport(level=1, module="", names=["utils"]), ["pkg/utils.py"], None),
        ("pkg/core.py", RawImport(level=1, module="utils", names=["helper"]), ["pkg/utils.py"], None),
        ("pkg/core.py", RawImport(level=1, module="sub.deep", names=["x"]), ["pkg/sub/deep.py"], None),
        ("pkg/sub/deep.py", RawImport(level=2, module="core", names=["x"]), ["pkg/core.py"], None),
        ("pkg/sub/deep.py", RawImport(level=2, module="", names=["utils"]), ["pkg/utils.py"], None),
        ("pkg/sub/__init__.py", RawImport(level=1, module="", names=["deep"]), ["pkg/sub/deep.py"], None),
        ("pkg/core.py", RawImport(level=2, module="", names=["anything"]), [], None),
        ("setup.py", RawImport(level=1, module="", names=["pkg"]), [], None),
        ("pkg/core.py", RawImport(level=1, module="missing", names=["x"]), ["pkg/__init__.py"], None),
        ("pkg/core.py", RawImport(level=0, module="pkg.core"), [], None),
        ("pkg/core.py", RawImport(level=1, module="", names=["*"]), ["pkg/__init__.py"], None),
        ("tests/test_core.py", RawImport(level=0, module="pkg.core", names=["main"]), ["pkg/core.py"], None),
    ],
)
def test_resolve_import_flat(importer: str, raw: RawImport, targets: list[str], external: str | None) -> None:
    assert resolve_import(raw, importer, build_module_index(sorted(FLAT))) == (targets, external)


@pytest.mark.parametrize(
    ("importer", "raw", "targets"),
    [
        ("src/lib/api.py", RawImport(level=0, module="lib.helpers", names=["x"]), ["src/lib/helpers.py"]),
        ("src/lib/api.py", RawImport(level=1, module="helpers", names=["x"]), ["src/lib/helpers.py"]),
        ("tests/test_api.py", RawImport(level=0, module="lib", names=["api"]), ["src/lib/api.py"]),
    ],
)
def test_resolve_import_src_layout(importer: str, raw: RawImport, targets: list[str]) -> None:
    assert resolve_import(raw, importer, build_module_index(sorted(SRC))) == (targets, None)


def test_resolve_file_imports_drops_unmapped_targets_and_sorts(settings: Settings) -> None:
    outline, raws = parse_outline(
        "pkg/core.py",
        "import requests\nimport os\nfrom . import utils\nfrom .sub import deep\nfrom pkg import core\n",
        new_parser(),
        settings,
    )
    index = build_module_index(sorted(FLAT))

    resolved = resolve_file_imports(outline, raws, index, frozenset({"pkg/core.py", "pkg/utils.py"}))

    assert resolved.imports == ["pkg/utils.py"]
    assert resolved.external_imports == ["os", "requests"]
