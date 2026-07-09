"""Exit-criterion guard for Phase 6: the core imports with `pyyaml` only.

Every heavy third-party dep (`requests`, `cryptography`, `pywebpush`, `jwt`) is
optional and must be imported lazily, so `pip install otto-orchestrator` (core,
pyyaml-only) can import and run the whole package. This is checked in a FRESH
interpreter with those deps blocked — the current pytest process already
imported them, so an in-process block would be defeated by the module cache.
"""
from __future__ import annotations

import subprocess
import sys
import textwrap


def test_whole_package_imports_without_optional_deps():
    code = textwrap.dedent(
        r"""
        import sys, pkgutil, importlib
        BLOCK = ("requests", "cryptography", "pywebpush", "jwt")
        for m in BLOCK:
            sys.modules[m] = None  # any import of these raises ImportError

        import otto
        bad = []

        def _onerr(name):
            # walk_packages couldn't import a (sub)package to recurse into it.
            exc = sys.exc_info()[1]
            if isinstance(exc, ImportError):
                bad.append((name, repr(exc)))

        for info in pkgutil.walk_packages(otto.__path__, "otto.", onerror=_onerr):
            try:
                importlib.import_module(info.name)
            except ImportError as e:
                msg = str(e)
                if any(b in msg for b in BLOCK) or "None in sys.modules" in msg:
                    bad.append((info.name, msg))
            except Exception:
                # A non-ImportError at import time is a different concern and
                # not what this test guards.
                pass

        if bad:
            print("MODULES REQUIRING A HEAVY DEP AT IMPORT:")
            for name, why in bad:
                print(f"  {name}: {why}")
            sys.exit(1)
        print("OK")
        """
    )
    r = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True
    )
    assert r.returncode == 0, (
        "Core must import with pyyaml only — a module imports a heavy optional "
        f"dep at module scope:\n{r.stdout}\n{r.stderr}"
    )
    assert "OK" in r.stdout
