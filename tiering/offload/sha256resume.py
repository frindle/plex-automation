"""A SHA-256 whose state can be saved and restored (hashlib cannot export it): libcrypto's
SHA256_* through ctypes, whose 112-byte SHA256_CTX is plain memory. Checked against hashlib at
import; if libcrypto, its symbols or the check fail, `new()` gives a hashlib object with
state() None: no checkpoints, nothing resumes."""
import ctypes
import ctypes.util
import hashlib
import sys

_L = None


def _load():
    lib = ctypes.CDLL(ctypes.util.find_library("crypto") or "libcrypto.so.3")
    for f in ("SHA256_Init", "SHA256_Update", "SHA256_Final"):
        getattr(lib, f).restype = ctypes.c_int
    return lib


class _Sha:
    def __init__(self, state=None):
        self.c = ctypes.create_string_buffer(112)
        if state is None:
            _L.SHA256_Init(self.c)
        else:
            ctypes.memmove(self.c, state, 112)

    def update(self, b):
        _L.SHA256_Update(self.c, bytes(b), len(b))

    def state(self):
        return bytes(self.c.raw)

    def hexdigest(self):
        c, out = ctypes.create_string_buffer(self.c.raw, 112), ctypes.create_string_buffer(32)
        _L.SHA256_Final(out, c)  # on a copy: the running state stays usable
        return out.raw.hex()


class _Plain:
    def __init__(self):
        self._h = hashlib.sha256()
        self.update, self.hexdigest = self._h.update, self._h.hexdigest

    def state(self):
        return None


def _ok():
    a = _Sha()
    a.update(b"abc" * 50)
    b = _Sha(a.state())
    b.update(b"x" * 100000)
    c = _Sha()
    c.update(b"abc" * 50 + b"x" * 100000)
    return (_Sha().hexdigest() == hashlib.sha256().hexdigest()
            and a.hexdigest() == hashlib.sha256(b"abc" * 50).hexdigest()
            and b.hexdigest() == c.hexdigest()
            == hashlib.sha256(b"abc" * 50 + b"x" * 100000).hexdigest())


def new(state=None):
    """A SHA-256 (restored from `state` bytes when given); None if it cannot be restored."""
    if _L is None or (state is not None and (
            len(state) != 112 or int.from_bytes(state[104:108], sys.byteorder) >= 64)):
        # 104: `num`, the bytes held of a 64-byte block; past it libcrypto copies out of bounds
        return None if state is not None else _Plain()
    return _Sha(state)


try:
    _L = _load()
    if not _ok():
        _L = None
except Exception:  # noqa: BLE001
    _L = None
