"""Load the per-project Otto configuration (``otto.yaml``).

This is the single funnel through which every previously-hardcoded identifier
(GitHub owner, repo roster, assignees, worker slots, label prefix, branch
model) enters the engine. A baked-in generic default keeps the package
importable with no config file present (tests, first-run), and partial
user configs merge over that default.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, replace
from pathlib import Path

import yaml

_TUPLE_FIELDS = (
    "repos",
    "assignees",
    "claimers",
    "worker_slots",
    "approve_authors",
)


@dataclass(frozen=True)
class ProjectConfig:
    owner: str = ""
    repos: tuple[str, ...] = ()
    default_branch: str = "main"
    workspace_root: str | None = None
    assignees: tuple[str, ...] = ("any",)
    claimers: tuple[str, ...] = ()
    worker_slots: tuple[str, ...] = ("A", "B", "C")
    approve_authors: tuple[str, ...] = ()
    label_prefix: str = "otto:"
    branch_model: str = "trunk"
    vars: tuple[tuple[str, str], ...] = ()

    @property
    def vars_map(self) -> dict[str, str]:
        """The ``vars`` tuple-of-pairs exposed as a plain mutable dict."""
        return dict(self.vars)


DEFAULT_CONFIG = ProjectConfig()


def _find_config(path: Path | None) -> Path | None:
    if path is not None:
        return path if path.is_file() else None
    env = os.environ.get("OTTO_CONFIG")
    if env:
        p = Path(env)
        return p if p.is_file() else None
    here = Path.cwd()
    for d in (here, *here.parents):
        candidate = d / "otto.yaml"
        if candidate.is_file():
            return candidate
    return None


def load_project_config(path: Path | None = None) -> ProjectConfig:
    found = _find_config(path)
    if found is None:
        return DEFAULT_CONFIG
    raw = yaml.safe_load(found.read_text()) or {}
    coerced: dict = {}
    for key, value in raw.items():
        if key == "vars" and value is not None:
            coerced["vars"] = tuple(
                sorted((str(k), str(v)) for k, v in dict(value).items())
            )
        elif key in _TUPLE_FIELDS and value is not None:
            coerced[key] = tuple(value)
        elif key in ProjectConfig.__dataclass_fields__:
            coerced[key] = value
    return replace(DEFAULT_CONFIG, **coerced)
