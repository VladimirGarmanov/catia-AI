"""Contract shared by native stations participating in one campaign."""

from importlib.metadata import version
from pathlib import Path

from .common import file_hash
from .geometry import DEFAULT


def build_contract(cfg):
    root = Path(__file__).parent
    return {
        "native_version": cfg["native_environment"]["file_version"],
        "operator_profile": cfg.get("campaign_profile", "default"),
        "source_files": {
            name: file_hash(root / name)
            for name in (
                "native.py",
                "runner.py",
                "geometry.py",
                "topology.py",
                "spline.py",
                "sketch_rank.py",
                "plan.py",
            )
        },
        "packages": {
            name: version(name)
            for name in ("cadquery", "cadquery-ocp", "numpy", "pypdfium2", "pywin32")
        },
        "tolerances": DEFAULT | cfg.get("tolerances", {}),
        "edge_tolerance_mm": cfg.get("edge_tolerance_mm", 1e-4),
        "standard": cfg.get("standard", "iso"),
        "third_angle": cfg.get("third_angle", False),
        "dpi": cfg.get("dpi", 180),
    }
