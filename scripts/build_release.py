"""Build the manual-install ZIP from the integration and its license."""

import json
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

ROOT = Path(__file__).resolve().parents[1]
COMPONENT = ROOT / "custom_components" / "spotify_proxy"


def main() -> None:
    """Package the custom component under its installation path."""
    manifest = json.loads((COMPONENT / "manifest.json").read_text(encoding="utf-8"))
    output = ROOT / "dist" / f"spotify_proxy-{manifest['version']}.zip"
    output.parent.mkdir(exist_ok=True)
    with ZipFile(output, "w", compression=ZIP_DEFLATED) as archive:
        for path in sorted(COMPONENT.rglob("*")):
            if path.is_file() and "__pycache__" not in path.parts:
                archive.write(path, path.relative_to(ROOT).as_posix())
    print(output)


if __name__ == "__main__":
    main()
