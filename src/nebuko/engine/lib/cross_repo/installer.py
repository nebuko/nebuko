"""Run-start wiring: git credential helper, ``gh`` shim and ``PATH``.

Installed into the engine's own process environment, so the agent harness and
every child process inherit it. Nothing is written to the repo or global git
config. Without a credential map this is a no-op.
"""

from __future__ import annotations

import os
import shlex
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping, Optional

from nebuko.engine.lib.cross_repo.credentials import MAP_ENV, CredentialMap
from nebuko.engine.lib.cross_repo.gh_wrapper import SHIM_DIR_ENV

_SHIM_SUBDIR = "cross-repo-bin"
_HELPER_MODULE = "nebuko.engine.lib.cross_repo.git_helper"
_GIT_CONFIG_COUNT = "GIT_CONFIG_COUNT"


@dataclass(frozen=True)
class CrossRepoInstaller:
    map_path: Path
    shim_dir: Path

    def install(self) -> bool:
        """Install the helper and shim; ``False`` and no changes without a usable map."""
        cmap = CredentialMap.load(self.map_path)
        if cmap is None or not cmap.credentials:
            return False
        self._write_shim()
        os.environ.update(
            {
                MAP_ENV: str(self.map_path),
                SHIM_DIR_ENV: str(self.shim_dir),
                "PATH": os.pathsep.join(
                    [str(self.shim_dir), os.environ.get("PATH", "")]
                ),
            }
        )
        os.environ.update(_git_config_env(os.environ, self._helper_command()))
        return True

    def _write_shim(self) -> None:
        self.shim_dir.mkdir(parents=True, exist_ok=True)
        shim = self.shim_dir / "gh"
        shim.write_text(
            "#!/bin/sh\n"
            f"exec {shlex.quote(sys.executable)} -I -m "
            f"nebuko.engine.lib.cross_repo.gh_wrapper \"$@\"\n",
            encoding="utf-8",
        )
        shim.chmod(0o755)

    def _helper_command(self) -> str:
        return f"!{shlex.quote(sys.executable)} -I -m {_HELPER_MODULE}"


def _git_config_env(env: Mapping[str, str], helper: str) -> dict[str, str]:
    """``GIT_CONFIG_*`` entries appended after any the environment already sets.

    An empty ``credential.helper`` resets the list, so only ours answers.
    """
    count = int(env.get(_GIT_CONFIG_COUNT, "0") or 0)
    entries = [
        ("credential.helper", ""),
        ("credential.helper", helper),
        ("credential.useHttpPath", "true"),
    ]
    updates = {_GIT_CONFIG_COUNT: str(count + len(entries))}
    for offset, (key, value) in enumerate(entries):
        updates[f"GIT_CONFIG_KEY_{count + offset}"] = key
        updates[f"GIT_CONFIG_VALUE_{count + offset}"] = value
    return updates


def install_from_environment(env: Optional[Mapping[str, str]] = None) -> bool:
    """Install when ``NEBUKO_CREDENTIAL_MAP_FILE`` names a map; shim sits beside it."""
    source = os.environ if env is None else env
    raw = (source.get(MAP_ENV) or "").strip()
    if not raw:
        return False
    map_path = Path(raw)
    return CrossRepoInstaller(map_path, map_path.parent / _SHIM_SUBDIR).install()
