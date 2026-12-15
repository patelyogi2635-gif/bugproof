import json
import sys
from pathlib import Path
from typing import Any

from app.core.config import Settings
from app.main import create_app

SNAPSHOT = Path(__file__).resolve().parents[1] / "web" / "src" / "api" / "openapi.json"


def build_openapi() -> dict[str, Any]:
    """Build the API's OpenAPI document from default settings, without reading ``.env``.

    Returns:
        The OpenAPI document.
    """
    return create_app(Settings(_env_file=None)).openapi()


def render_openapi(document: dict[str, Any]) -> str:
    """Render the document the way the snapshot is stored, so diffs stay small.

    Args:
        document: OpenAPI document.

    Returns:
        Indented JSON with a trailing newline.
    """
    return json.dumps(document, indent=2, ensure_ascii=False) + "\n"


def main() -> int:
    """Write the snapshot that the UI's TypeScript types are generated from (``npm run gen:api``).

    Returns:
        Exit code 0.
    """
    SNAPSHOT.write_text(render_openapi(build_openapi()), encoding="utf-8", newline="\n")
    sys.stdout.write(f"wrote {SNAPSHOT}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
