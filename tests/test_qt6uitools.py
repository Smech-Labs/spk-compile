"""phase_qt6uitools must never copy from the build machine: it verifies the
cross-built libQt6UiTools.so and stops otherwise."""
import importlib.util, os, sys, tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("spk", os.path.join(HERE, "..", "spk-compile.py"))
spk = importlib.util.module_from_spec(spec)
spec.loader.exec_module(spk)


class Stop(Exception):
    pass


def _err(msg):
    raise Stop(msg)


spk.err = _err
spk.log = lambda *a, **k: None
spk.log_phase = lambda *a, **k: None

copies = []
spk.shutil.copy2 = lambda *a, **k: copies.append(a)

with tempfile.TemporaryDirectory() as t:
    lib = os.path.join(t, "usr", "lib", "libQt6UiTools.so")

    # Missing: stop, copy nothing.
    try:
        spk.phase_qt6uitools(t)
        sys.exit("FAIL: missing lib accepted")
    except Stop as e:
        assert "missing" in str(e), e

    # Present but not cross-built: stop.
    os.makedirs(os.path.dirname(lib))
    open(lib, "w").close()
    spk._is_cross_built = lambda p: False
    try:
        spk.phase_qt6uitools(t)
        sys.exit("FAIL: non-cross-built lib accepted")
    except Stop as e:
        assert "not cross-built" in str(e), e

    # Cross-built: OK.
    spk._is_cross_built = lambda p: True
    spk.phase_qt6uitools(t)

assert not copies, f"FAIL: phase copied files: {copies}"
print("test_qt6uitools: OK")
