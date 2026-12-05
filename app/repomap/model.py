from enum import StrEnum

from pydantic import BaseModel, Field

REPO_MAP_SCHEMA_VERSION = 1


class SkipReason(StrEnum):
    TOO_LARGE = "too_large"
    BINARY = "binary"
    DECODE_ERROR = "decode_error"
    GENERATED = "generated"
    FILE_LIMIT = "file_limit"
    UNREADABLE = "unreadable"
    NOT_REGULAR = "not_regular"


class SymbolKind(StrEnum):
    CLASS = "class"
    FUNCTION = "function"
    METHOD = "method"


class Symbol(BaseModel):
    kind: SymbolKind
    name: str
    signature: str
    line: int = Field(ge=1)
    end_line: int = Field(ge=1)
    complexity: int = Field(ge=1)
    children: list["Symbol"] = Field(default_factory=list)


class RawImport(BaseModel):
    level: int = Field(ge=0)
    module: str
    names: list[str] = Field(default_factory=list)


class FileOutline(BaseModel):
    path: str
    lines: int = Field(ge=0)
    code_lines: int = Field(ge=0)
    complexity: int = Field(ge=0)
    is_test: bool
    has_syntax_errors: bool
    symbols: list[Symbol] = Field(default_factory=list)
    imports: list[str] = Field(default_factory=list)
    external_imports: list[str] = Field(default_factory=list)


class SkippedFile(BaseModel):
    path: str
    reason: SkipReason


class Hotspot(BaseModel):
    path: str
    score: float
    fan_in: int = Field(ge=0)
    complexity: int = Field(ge=0)
    code_lines: int = Field(ge=0)
    tested: bool
    reasons: list[str] = Field(default_factory=list)


class RepoMapStats(BaseModel):
    python_files: int = Field(ge=0)
    parsed_files: int = Field(ge=0)
    skipped_files: int = Field(ge=0)
    files_with_syntax_errors: int = Field(ge=0)
    test_files: int = Field(ge=0)
    total_lines: int = Field(ge=0)
    import_edges: int = Field(ge=0)


class RepoMap(BaseModel):
    schema_version: int = REPO_MAP_SCHEMA_VERSION
    stats: RepoMapStats
    hotspots: list[Hotspot] = Field(default_factory=list)
    files: list[FileOutline] = Field(default_factory=list)
    skipped: list[SkippedFile] = Field(default_factory=list)
    external_dependencies: list[str] = Field(default_factory=list)


class RenderedMap(BaseModel):
    text: str
    estimated_tokens: int = Field(ge=0)
    budget: int = Field(ge=0)
    included_files: int = Field(ge=0)
    omitted_files: int = Field(ge=0)
