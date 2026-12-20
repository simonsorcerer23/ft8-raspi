"""scripts/release.sh baut Releases ueber arbeitskopie.py und raeumt sofort auf.

Hintergrund (ft8:release-klone-liegen, 20.12.2026): Vier manuelle Release-Klone
wt-ft8-release-v0.201.6 bis .9 lagen wochenlang mit 770 MB in ~/Dokumente/GitHub,
weil release.sh auf Branch 'main' bestand und mit arbeitskopie.py nicht lief.
"""
from __future__ import annotations

import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

WURZEL = Path(__file__).resolve().parents[2]
RELEASE_SH = WURZEL / "scripts" / "release.sh"

pytestmark = pytest.mark.skipif(shutil.which("ssh-keygen") is None, reason="ssh-keygen fehlt")


def _git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=check,
        env={
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_CONFIG_SYSTEM": "/dev/null",
            "HOME": str(repo.parent),
            "PATH": "/usr/bin:/bin",
        },
    )


def _baue_testumgebung(tmp_path: Path) -> tuple[Path, Path, Path, dict[str, str]]:
    """Erzeugt Bare-Origin, Hauptkopie mit Fake-Frontend/Gates und leichtem arbeitskopie.py-Stub."""
    repos_root = tmp_path / "GitHub"
    repos_root.mkdir()
    origin = tmp_path / "origin.git"
    origin.mkdir()
    _git(origin, "init", "--bare", "-q", "-b", "main")

    haupt = repos_root / "ft8-raspi"
    _git(repos_root, "clone", "-q", str(origin), str(haupt))
    key = tmp_path / "rel_key"
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "rel", "-f", str(key)], check=True)
    _git(haupt, "config", "user.name", "Test")
    _git(haupt, "config", "user.email", "test@example.invalid")
    _git(haupt, "config", "gpg.format", "ssh")
    _git(haupt, "config", "user.signingkey", f"{key}.pub")

    # Minimale Projektstruktur fuer release.sh
    (haupt / "scripts").mkdir()
    shutil.copy2(RELEASE_SH, haupt / "scripts" / "release.sh")
    for gate in ("typecheck.sh", "check_frontend_api.sh"):
        p = haupt / "scripts" / gate
        p.write_text("#!/usr/bin/env bash\nexit 0\n")
        p.chmod(0o755)

    (haupt / "frontend").mkdir()
    (haupt / "frontend" / "package.json").write_text('{"name":"ft8-test"}\n')
    static = haupt / "backend" / "ft8_appliance" / "web" / "static"
    static.mkdir(parents=True)
    (static / "index.html").write_text("<html>v0</html>\n")
    (haupt / "backend" / "ft8_appliance" / "__init__.py").write_text("")
    (haupt / "backend" / "ft8_appliance" / "_version.py").write_text('__version__ = "0.0.0"\n__tag__ = "v0.0.0"\n')
    (haupt / "backend" / "tests").mkdir()
    (haupt / "backend" / "tests" / "test_smoke.py").write_text("def test_ok():\n    assert True\n")
    (haupt / "CHANGELOG.md").write_text("# Changelog\n\n## v0.0.0 — 2026-01-01\n- Start\n")
    (haupt / ".gitignore").write_text("backend/.venv/\nfrontend/node_modules/\n__pycache__/\n")

    # .venv/bin/python-Wrapper auf aktuellen Test-Interpreter (behaelt dessen pyvenv.cfg + pytest)
    venv_bin = haupt / "backend" / ".venv" / "bin"
    venv_bin.mkdir(parents=True)
    py_wrap = venv_bin / "python"
    py_wrap.write_text(f'#!/usr/bin/env bash\nexec "{sys.executable}" "$@"\n')
    py_wrap.chmod(0o755)

    _git(haupt, "add", ".")
    _git(haupt, "commit", "-q", "-m", "feat: erster Stand")
    _git(haupt, "push", "-q", "-u", "origin", "main")
    _git(haupt, "remote", "set-head", "origin", "main")

    # Fake-npm (erzeugt node_modules als ignoriertes Artefakt + aktualisiert static/index.html)
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    npm = fake_bin / "npm"
    npm.write_text(
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n"
        "if [[ \"${1:-}\" == \"install\" ]]; then\n"
        "  mkdir -p node_modules/.dummy && echo x > node_modules/.dummy/pkg\n"
        "elif [[ \"${1:-}\" == \"run\" && \"${2:-}\" == \"build\" ]]; then\n"
        "  mkdir -p ../backend/ft8_appliance/web/static\n"
        "  echo '<html>built</html>' > ../backend/ft8_appliance/web/static/index.html\n"
        "fi\n"
    )
    npm.chmod(0o755)

    # Kompatibler arbeitskopie.py-Helfer mit identischer git-worktree-Semantik
    # (inkl. 'git worktree remove' OHNE --force, damit vergessene Artefakte auffallen!)
    ak = tmp_path / "arbeitskopie.py"
    ak.write_text(
        "import os, subprocess, sys\n"
        "from pathlib import Path\n"
        "repos = Path(os.environ['ARBEITSKOPIE_REPOS'])\n"
        "cmd = sys.argv[1]\n"
        "def g(cwd, *a):\n"
        "    subprocess.run(['git', '-C', str(cwd), *a], check=True)\n"
        "if cmd == 'anlegen':\n"
        "    repo, kurz = sys.argv[2], sys.argv[3]\n"
        "    haupt = repos / repo\n"
        "    ziel = repos / f'wt-{kurz}'\n"
        "    g(haupt, 'fetch', '--quiet', 'origin')\n"
        "    g(haupt, 'worktree', 'add', '--quiet', '-b', kurz, str(ziel), 'origin/main')\n"
        "elif cmd == 'abgeben':\n"
        "    kurz = sys.argv[2]\n"
        "    wt = repos / f'wt-{kurz}'\n"
        "    haupt = repos / 'ft8-raspi'\n"
        "    assert not subprocess.run(['git', '-C', str(wt), 'status', '--porcelain'], capture_output=True, text=True).stdout.strip()\n"
        "    g(wt, 'fetch', '--quiet', 'origin')\n"
        "    g(wt, 'rebase', 'origin/main')\n"
        "    g(wt, 'push', '--quiet', 'origin', 'HEAD:main')\n"
        "    g(wt, 'fetch', '--quiet', 'origin')\n"
        "    subprocess.run(['git', '-C', str(haupt), 'merge', '--quiet', '--ff-only', 'origin/main'], check=False)\n"
        "elif cmd == 'entfernen':\n"
        "    kurz = sys.argv[2]\n"
        "    wt = repos / f'wt-{kurz}'\n"
        "    haupt = repos / 'ft8-raspi'\n"
        "    assert not subprocess.run(['git', '-C', str(wt), 'status', '--porcelain'], capture_output=True, text=True).stdout.strip()\n"
        "    g(haupt, 'fetch', '--quiet', 'origin')\n"
        "    g(wt, 'merge-base', '--is-ancestor', 'HEAD', 'origin/main')\n"
        "    g(haupt, 'worktree', 'remove', str(wt))\n"
        "    g(haupt, 'branch', '-D', kurz)\n"
    )
    ak.chmod(stat.S_IRWXU)

    env = {
        **os.environ,
        "PATH": f"{fake_bin}:/usr/bin:/bin",
        "ARBEITSKOPIE_REPOS": str(repos_root),
        "ARBEITSKOPIE_PY": str(ak),
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_SYSTEM": "/dev/null",
        "HOME": str(tmp_path),
    }
    return repos_root, origin, haupt, env


def test_release_ueber_arbeitskopie_pusht_signiert_und_entfernt_worktree(tmp_path: Path) -> None:
    repos_root, origin, haupt, env = _baue_testumgebung(tmp_path)
    # Selbst eine fremde ungespeicherte Notiz in der Hauptkopie blockiert den Release-Bau nicht
    # und wird auch nicht versehentlich mitcommittet:
    (haupt / "README_FREMD.tmp").write_text("fremde Sitzung arbeitet")

    res = subprocess.run(
        [str(haupt / "scripts" / "release.sh"), "v0.1.0", "--yes"],
        cwd=str(haupt),
        env=env,
        capture_output=True,
        text=True,
    )
    assert res.returncode == 0, f"stdout:\n{res.stdout}\nstderr:\n{res.stderr}"

    # Keine wt-* Arbeitskopie darf liegen bleiben!
    uebrige_wt = list(repos_root.glob("wt-*"))
    assert uebrige_wt == [], f"Arbeitskopie blieb liegen: {uebrige_wt}"

    # Tag + Release-Commit sind auf origin/main gelandet, fremde Datei blieb unberuehrt
    origin_tags = _git(origin, "tag", "-l").stdout.splitlines()
    assert "v0.1.0" in origin_tags
    origin_subject = _git(origin, "log", "-1", "--pretty=%s", "main").stdout.strip()
    assert origin_subject == "release: build for v0.1.0"
    assert (haupt / "README_FREMD.tmp").exists()
    assert "__version__ = \"0.1.0\"" in (haupt / "backend" / "ft8_appliance" / "_version.py").read_text()


def test_release_abbruch_entfernt_arbeitskopie_und_hinterlaesst_keinen_tag(tmp_path: Path) -> None:
    repos_root, origin, haupt, env = _baue_testumgebung(tmp_path)

    res = subprocess.run(
        [str(haupt / "scripts" / "release.sh"), "v0.1.1"],
        cwd=str(haupt),
        env=env,
        input="n\n",
        capture_output=True,
        text=True,
    )
    assert res.returncode == 0, f"stdout:\n{res.stdout}\nstderr:\n{res.stderr}"
    assert list(repos_root.glob("wt-*")) == []
    assert "v0.1.1" not in _git(origin, "tag", "-l").stdout.splitlines()
    assert "v0.1.1" not in _git(haupt, "tag", "-l").stdout.splitlines()


def test_release_fehler_im_gate_entfernt_arbeitskopie(tmp_path: Path) -> None:
    repos_root, origin, haupt, env = _baue_testumgebung(tmp_path)
    (haupt / "backend" / "tests" / "test_smoke.py").write_text("def test_boom():\n    assert False\n")
    _git(haupt, "add", "backend/tests/test_smoke.py")
    _git(haupt, "commit", "-q", "-m", "test: absichtlich rot")
    _git(haupt, "push", "-q", "origin", "main")

    res = subprocess.run(
        [str(haupt / "scripts" / "release.sh"), "v0.1.2", "--yes"],
        cwd=str(haupt),
        env=env,
        capture_output=True,
        text=True,
    )
    assert res.returncode != 0
    assert list(repos_root.glob("wt-*")) == []
    assert "v0.1.2" not in _git(origin, "tag", "-l").stdout.splitlines()

