"""Load the module under test from THIS worktree, never from the live ~/scripts copy that another test (or sys.path) may have
already imported under the same name in a combined run."""
import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
_LIVE = ("/home/itsju/scripts/", "/home/itsju/05_AUTOMATION/scripts/")


def pin():
    r = str(ROOT)
    if r in sys.path:
        sys.path.remove(r)
    sys.path.insert(0, r)
    for name, mod in list(sys.modules.items()):
        f = getattr(mod, "__file__", None) or ""
        # when the tests run in the live checkout itself, ROOT is the live copy: purging it would delete the test
        # module that is being imported (KeyError at collection, found 2026-12-10)
        if f.startswith(_LIVE) and not f.startswith(r + "/"):
            del sys.modules[name]


def load(name):
    """Import `name` (top-level module) from ROOT by explicit path; registers it under its real name."""
    pin()
    have = sys.modules.get(name)
    if have is not None and str(getattr(have, "__file__", "")).startswith(str(ROOT)):
        return have      # one object per module per run, so every test patches the same module the code under test imports
    path = ROOT / f"{name}.py"
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod
