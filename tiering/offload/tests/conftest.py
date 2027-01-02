"""The suite encodes no video on the CPU. clipshim.install() puts launchers for ffmpeg, x265, x264 and vopenc first
on PATH for the whole session: a call that would encode on the CPU is answered from tests/clips (recorded once), a
call that is not an encode runs the real ffmpeg. A new encoded clip (a new test, or a changed command line) fails
with exit 97 and the key; record it by running the suite with TIERING_CLIP_RECORD=1 where the real encoders are (the
tiering-clips workflow, push to branch test-clips-record) and commit tests/clips. See tests/clips/README.md."""
import sys

import pytest

import clipshim
from tiering.offload import newznab, nntp_stat, ops, qualify, stitch
from tiering.offload import weekly  # noqa: F401  (loaded, so the fixture below can reach it)

clipshim.install()

_PKGS = ("offload", "tiering.offload")
_MISSING = object()


def _ours(name):
    return name in _PKGS or name.startswith(tuple(p + "." for p in _PKGS))


@pytest.fixture(autouse=True)
def _no_real_render_nodes(tmp_path_factory, monkeypatch):
    """the box's own /sys/class/drm (a card, the built-in chip) never decides a test: tests that need nodes build them"""
    monkeypatch.setattr(stitch, "DRM_SYSFS", str(tmp_path_factory.mktemp("drm")))
    monkeypatch.setattr(stitch, "_CHIP_SAID", [])


@pytest.fixture(autouse=True)
def _holds_proven(request, monkeypatch):
    """prune_holds deletes only a proven swap's original; the tests of the hold's own rules do not set the proof up.
    test_swapproof does."""
    import importlib
    if request.module.__name__.endswith("test_swapproof"):
        return
    for name in ("tiering.offload.swapproof", "offload.swapproof"):
        try:
            monkeypatch.setattr(importlib.import_module(name), "proven", lambda *a: True)
        except ImportError:
            pass


@pytest.fixture(autouse=True)
def _whole_library_in_one_night(monkeypatch):
    """Tests use a handful of rows: a night's share is all of them. The tests of the spread set their own."""
    for name in ("tiering.offload.weekly", "offload.weekly"):
        if name in sys.modules:
            monkeypatch.setattr(sys.modules[name], "ROTATION_DAYS", 1)


@pytest.fixture(autouse=True)
def _offload_package_as_before():
    """Each test sees the offload package as it was before the test. A test that imports a real
    submodule (importlib.import_module of offload.altmount) leaves it as an attribute of the
    package, and `from . import altmount` then returns that module even when a later test puts a
    stub in sys.modules. After each test, submodules it imported first are dropped again (from
    sys.modules and from the package) and package attributes it changed are put back.
    It must be torn down after monkeypatch (whose undo deletes the attributes it added), so the
    monkeypatch fixture below depends on it."""
    mods = {k for k in sys.modules if _ours(k)}
    attrs = {p: dict(vars(sys.modules[p])) for p in _PKGS if p in sys.modules}
    yield
    for k in [k for k in sys.modules if _ours(k) and k not in mods]:
        del sys.modules[k]
    for p, before in attrs.items():
        m = sys.modules.get(p)
        if m is None:
            continue
        d = vars(m)
        for k in [k for k in d if k not in before]:
            del d[k]
        for k, v in before.items():
            if d.get(k, _MISSING) is not v:
                d[k] = v


@pytest.fixture
def monkeypatch(_offload_package_as_before):
    with pytest.MonkeyPatch.context() as mp:
        yield mp


@pytest.fixture(autouse=True)
def _one_gop_at_a_time(monkeypatch):
    """GOPs encoded side by side seed each other's QPs in whichever order they finish, so a replay could ask for a clip
    the recording never made: one at a time, every run asks for the same encodes."""
    for name in ("tiering.offload.mp4stitch", "offload.mp4stitch"):
        if name in sys.modules:
            monkeypatch.setattr(sys.modules[name], "JOBS", 1)


@pytest.fixture(autouse=True)
def _apply_env(monkeypatch):
    """Apply guards: the env switches are set, and the temp dirs count as a real disk
    file system (tests of the guard patch ops._fs_type again)."""
    monkeypatch.setenv("TIERING_APPLY", "1")
    monkeypatch.setenv("TIERING_PROMOTE_RETRY_S", "0")  # no in-call retry unless a test asks
    try:  # a process that every PID namespace with /proc can see
        with open("/proc/1/comm") as f:
            canary = f.read().strip()
    except OSError:
        canary = "canary-proc"
    monkeypatch.setenv("TIERING_PROC_CANARY", canary)
    monkeypatch.setattr(ops, "_fs_type", lambda p: "xfs")


@pytest.fixture(autouse=True)
def _cpu_encode_on(monkeypatch):
    """Production keeps video encodes off the CPU; the tests that encode with libx265 and the like need
    them, so they run with the switch on. Tests of the rule itself set it to 0."""
    monkeypatch.setenv("TIERING_CPU_ENCODE", "1")


@pytest.fixture(autouse=True)
def _no_grab_delay(monkeypatch):
    # The real client spaces NZB grabs apart; tests do not wait for that.
    monkeypatch.setenv("NEWZNAB_GRAB_INTERVAL", "0")
    monkeypatch.setenv("NEWZNAB_MIN_INTERVAL_S", "0")


@pytest.fixture
def no_kept_answers(monkeypatch):
    # for tests of budgets and spacing that send the same search again and again
    monkeypatch.setattr(newznab, "SEARCH_KEEP_S", 0.0)
    monkeypatch.setattr(newznab, "SEARCH_SAVED_S", 0.0)


@pytest.fixture(autouse=True)
def _no_nntp_backoff(monkeypatch):
    monkeypatch.setattr(nntp_stat, "BACKOFF_S", 0.0)


@pytest.fixture(autouse=True)
def _no_reread_pause(monkeypatch):
    monkeypatch.setattr(qualify, "HASH_REREAD_PAUSE", 0.0)


@pytest.fixture(autouse=True)
def _no_container_cropping(monkeypatch):
    # not asked of the real ffmpeg in the middle of a test that fakes it; test_live_donor covers the question
    monkeypatch.setattr(stitch, "_CODED", [])


@pytest.fixture(autouse=True)
def _short_mismatch_pause(monkeypatch):
    # one immediate re-read of a wrong chunk, as before the pauses; tests of the pauses set their own
    monkeypatch.setattr(ops, "MISMATCH_PAUSES", (0.0,))
    monkeypatch.setattr(ops, "QUICK_PAUSES", (0.0,))


def pytest_configure(config):
    config.addinivalue_line("markers", "real_lost_gate: run ops.offload's real dead-range check (stitch.lost_blocker)")


@pytest.fixture(autouse=True)
def _lost_gate_off(monkeypatch, request):
    """ops.offload's dead-range check (stitch.lost_blocker) needs a minute of real frames before the punch, which the
    small Matroska files of the offload tests do not have; its own tests ask for it with real_lost_gate"""
    if "real_lost_gate" not in request.keywords:
        monkeypatch.setattr(stitch, "lost_blocker", lambda path, A, B: None)
        monkeypatch.setattr(stitch, "heard_from", lambda path, cues: cues[0][1])  # nor sound that decodes


@pytest.fixture(autouse=True)
def _nntp_budget_reset():
    """The provider budget is process-wide: each test starts and ends with no links counted or kept."""
    nntp_stat.reset()
    yield
    nntp_stat.reset()
