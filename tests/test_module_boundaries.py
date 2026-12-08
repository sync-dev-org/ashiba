"""Exercise the architecture check with the real Tach executable."""

import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def check(root):
    return subprocess.run(
        ["tach", "check"],
        cwd=root,
        text=True,
        encoding="utf-8",
        capture_output=True,
        check=False,
    )


@pytest.mark.req("SP-ASHIBA-030")
def test_product_obeys_its_module_boundaries():
    """All product imports use allowed modules and their public names."""
    assert (ROOT / "tach.toml").is_file()
    result = check(ROOT)
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.req("SP-ASHIBA-021")
@pytest.mark.parametrize(
    ("source", "cycle", "succeeds"),
    [
        ("from ashiba.errors import AshibaError\n", False, True),
        ("from ashiba.errors import _hidden\n", False, False),
        ("from ashiba.settings import Settings\n", False, False),
        ("from ashiba.errors import AshibaError\n", True, False),
    ],
    ids=["public-name", "private-name", "forbidden-import", "cycle"],
)
def test_tach_distinguishes_allowed_imports_private_names_and_cycles(
    tmp_path, source, cycle, succeeds
):
    """The configured checker permits public use and rejects boundary violations."""
    config = (ROOT / "tach.toml").read_text()
    if cycle:
        config = config.replace(
            'path = "ashiba.errors"\ndepends_on = []',
            'path = "ashiba.errors"\ndepends_on = ["ashiba.settings"]',
        )
    (tmp_path / "tach.toml").write_text(config)
    product = tmp_path / "src" / "ashiba"
    product.mkdir(parents=True)
    (product / "__init__.py").write_text("")
    (product / "settings.py").write_text(
        source if "ashiba.errors" in source else "class Settings: pass\n"
    )
    (product / "errors.py").write_text(
        "class AshibaError(Exception): pass\n_hidden = 1\n"
        + (source if "ashiba.settings" in source else "")
    )
    result = check(tmp_path)
    assert (result.returncode == 0) == succeeds, result.stdout + result.stderr
    if not succeeds:
        assert "error" in (result.stdout + result.stderr).lower()
