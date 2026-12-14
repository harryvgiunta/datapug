"""Bundle one verified, Python-ABI-independent OMP executable per platform wheel."""
from __future__ import annotations

import os
from pathlib import Path
import runpy

from hatchling.builders.hooks.plugin.interface import BuildHookInterface


class OmpBuildHook(BuildHookInterface):
    def initialize(self, version, build_data):
        if version == "editable":
            return

        # The isolated build environment has Hatchling, not the app's dependencies.
        bundle = runpy.run_path(str(Path(self.root) / "datapug" / "omp_bundle.py"))
        target = os.environ.get("DATAPUG_OMP_TARGET") or bundle["platform_target"]()
        platform = self.config["platforms"].get(target)
        if platform is None:
            raise ValueError(f"Unsupported DATAPUG_OMP_TARGET: {target}")

        binary = bundle["fetch_omp"](target)
        build_data["pure_python"] = False
        build_data["tag"] = f"py3-none-{platform}"
        build_data["force_include"][str(binary.resolve())] = f"datapug/_bin/{binary.name}"
