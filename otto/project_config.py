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


def _active_profile_name(raw: dict) -> str | None:
    """The active profile name: ``OTTO_PROFILE`` env wins, else the ``profile:``
    key in the project ``otto.yaml``, else None."""
    env = os.environ.get("OTTO_PROFILE")
    if env:
        return env
    name = raw.get("profile")
    return str(name) if name else None


def resolve_profile_dir(name: str, config_path: Path) -> Path | None:
    """Resolve a profile directory. User profiles (a ``profiles/<name>/`` dir
    next to the project ``otto.yaml``) win over Otto's bundled profiles
    (``<package>/profiles/<name>/``). Returns None if neither exists."""
    candidates = (
        config_path.parent / "profiles" / name,
        Path(__file__).resolve().parent / "profiles" / name,
    )
    for c in candidates:
        if c.is_dir():
            return c
    return None


def active_profile_dir(path: Path | None = None) -> Path | None:
    """The resolved directory of the active profile (or None)."""
    found = _find_config(path)
    if found is None:
        # OTTO_PROFILE selected with no otto.yaml present: resolve relative to
        # the current working directory.
        env = os.environ.get("OTTO_PROFILE")
        if not env:
            return None
        return resolve_profile_dir(env, Path.cwd() / "otto.yaml")
    raw = yaml.safe_load(found.read_text()) or {}
    name = _active_profile_name(raw)
    if not name:
        return None
    return resolve_profile_dir(name, found)


def _merge_layers(layers: list[dict]) -> dict:
    """Merge raw config dicts low→high. Scalar/list fields overwrite; the
    ``vars`` map deep-merges per key so a higher layer overrides one var
    without dropping the rest."""
    merged: dict = {}
    merged_vars: dict = {}
    for layer in layers:
        for key, value in layer.items():
            if key == "vars" and value is not None:
                merged_vars.update({str(k): str(v) for k, v in dict(value).items()})
            else:
                merged[key] = value
    if merged_vars:
        merged["vars"] = merged_vars
    return merged


def _build_config(merged: dict) -> ProjectConfig:
    """Coerce a merged raw dict into a ``ProjectConfig`` over the default."""
    coerced: dict = {}
    for key, value in merged.items():
        if key == "vars" and value is not None:
            coerced["vars"] = tuple(sorted((str(k), str(v)) for k, v in value.items()))
        elif key in _TUPLE_FIELDS and value is not None:
            coerced[key] = tuple(value)
        elif key in ProjectConfig.__dataclass_fields__:
            coerced[key] = value
    return replace(DEFAULT_CONFIG, **coerced)


def load_project_config(path: Path | None = None) -> ProjectConfig:
    """Load the project config, merging ``DEFAULT_CONFIG`` < active profile
    fragment < the project ``otto.yaml`` (``vars`` deep-merged per key).

    With no ``otto.yaml`` present and no ``OTTO_PROFILE`` set, returns the
    built-in ``DEFAULT_CONFIG`` unchanged. ``OTTO_PROFILE`` alone (no
    ``otto.yaml``) still loads that profile's fragment, resolved relative to the
    current working directory — this keeps ``load_project_config`` consistent
    with ``active_profile_dir`` (which also honours env-only profile selection).
    """
    found = _find_config(path)
    raw = (yaml.safe_load(found.read_text()) or {}) if found is not None else {}
    name = _active_profile_name(raw)
    if found is None and not name:
        return DEFAULT_CONFIG
    layers: list[dict] = []
    if name:
        config_path = found if found is not None else (Path.cwd() / "otto.yaml")
        pdir = resolve_profile_dir(name, config_path)
        if pdir is not None:
            frag = pdir / "otto.yaml"
            if frag.is_file():
                layers.append(yaml.safe_load(frag.read_text()) or {})
    layers.append(raw)  # top-level otto.yaml is highest precedence
    return _build_config(_merge_layers(layers))
