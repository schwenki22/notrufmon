"""The probe package for the current version must be built and committed (see CLAUDE.md)."""
import hashlib
import pathlib

import notrufmon

ROOT = pathlib.Path(__file__).resolve().parents[1]


def test_probe_package_for_current_version_exists():
    pkg = ROOT / "releases" / f"notrufmon-probe-{notrufmon.__version__}.tar.gz"
    assert pkg.exists(), "deploy/probe/release.sh ausführen und releases/ committen"
    want = (pkg.parent / (pkg.name + ".sha256")).read_text().split()[0]
    assert hashlib.sha256(pkg.read_bytes()).hexdigest() == want
