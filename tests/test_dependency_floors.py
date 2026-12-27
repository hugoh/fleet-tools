"""repokit must import with the oldest versions of its siblings it allows.

In the workspace it always runs against their current source, so a floor that
is too low only breaks for people who install it from PyPI.
"""

import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def test_repokit_imports_with_its_lowest_dependencies(tmp_path: Path) -> None:
    subprocess.run(
        [
            "uv",
            "run",
            "--isolated",
            "--no-project",
            "--no-sources",
            "--resolution",
            "lowest-direct",
            "--with",
            str(ROOT / "repokit"),
            "python",
            "-c",
            "import repokit",
        ],
        cwd=tmp_path,
        check=True,
        capture_output=True,
        text=True,
    )
