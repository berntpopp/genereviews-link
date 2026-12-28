"""Runtime contract for the exact production OCI target."""

from __future__ import annotations

import json
import os
import shutil
import subprocess

import pytest

IMAGE = os.getenv("GENEREVIEW_PRODUCTION_IMAGE")
MAX_PRODUCTION_IMAGE_BYTES = 2 * 1024**3
pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not IMAGE, reason="set GENEREVIEW_PRODUCTION_IMAGE to test the built image"),
]


def _run(*arguments: str) -> subprocess.CompletedProcess[str]:
    assert IMAGE is not None
    docker = shutil.which("docker")
    assert docker is not None
    return subprocess.run(  # noqa: S603 - explicit Docker argv tests the local image
        [docker, "run", "--rm", "--entrypoint", arguments[0], IMAGE, *arguments[1:]],
        check=False,
        capture_output=True,
        text=True,
        timeout=60,
    )


def test_production_image_imports_installed_application_and_corpus() -> None:
    result = _run(
        "python",
        "-I",
        "-c",
        (
            "import pathlib,genereview_link,genereview_link.corpus,genereview_link.db.restore;"
            "import genereview_link.corpus.readiness;"
            "root=pathlib.Path('/opt/venv/lib/python3.14/site-packages').resolve();"
            "paths=[pathlib.Path(x.__file__).resolve() for x in "
            "(genereview_link,genereview_link.corpus,genereview_link.corpus.readiness,"
            "genereview_link.db.restore)];"
            "migration=root/'genereview_link/db/migrations/control/0007_release_readiness.sql';"
            "assert migration.is_file(),migration;"
            "assert all(root in path.parents for path in paths),paths;print(*paths,sep='\\n')"
        ),
    )

    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("tool", ["pg_dump", "pg_restore", "psql"])
def test_production_image_carries_exact_postgresql_18_clients(tool: str) -> None:
    result = _run(tool, "--version")

    assert result.returncode == 0, result.stderr
    assert "PostgreSQL) 18." in result.stdout


def test_production_image_is_small_torch_free_and_code_only() -> None:
    assert IMAGE is not None
    docker = shutil.which("docker")
    assert docker is not None
    size_result = subprocess.run(  # noqa: S603 - explicit Docker argv tests the local image
        [docker, "image", "inspect", IMAGE, "--format", "{{.Size}}"],
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert int(size_result.stdout.strip()) < MAX_PRODUCTION_IMAGE_BYTES

    result = _run(
        "python",
        "-I",
        "-c",
        (
            "import importlib.util, json, pathlib;"
            "blocked = [m for m in ('torch', 'nvidia', 'triton') "
            "if importlib.util.find_spec(m) is not None];"
            "suffixes = ('.sqlite', '.db', '.dump', '.tar', '.tar.gz', '.zst');"
            "data_files = [str(p) for p in pathlib.Path('/home/app/web').rglob('*') "
            "if p.is_file() and p.name.endswith(suffixes)];"
            "print(json.dumps({'blocked': blocked, 'data_files': data_files}))"
        ),
    )

    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {"blocked": [], "data_files": []}
