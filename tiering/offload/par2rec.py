"""PAR2 recovery: rebuild missing input slices from recovery blocks (PAR2 2.0 spec).

Arithmetic is GF(2^16) with generator polynomial 0x1100B, on 16-bit little-endian words.
Input slice i has constant c_i = 2**n_i, where n_i is the i-th n >= 1 that is not divisible by
3, 5, 17 or 257 (so gcd(n, 65535) = 1). Recovery block e is the sum over i of c_i**e * slice_i
(slices zero-padded to the slice size, addition is XOR).

``Repair`` takes the present slices one by one, so memory stays at k x slice_size plus one slice.
Multiplication is table based: a word's log is looked up once per slice, then each of the k
products is one add and one lookup. A zero word has the log ZERO, which lands in a run of zeros
of the exp table, so no masking is needed.
"""
from __future__ import annotations

from functools import cache

import numpy as np

POLY = 0x1100B
ORDER = 65535
ZERO = 2 * ORDER  # log of 0: any sum with it lands in the zero run of EXP (indices >= ZERO)


class RepairError(Exception):
    """Repair is impossible with what was given: the reason, in words."""


@cache
def _tables() -> tuple[np.ndarray, np.ndarray]:
    """(LOG, EXP): LOG is uint32 over 0..65535 with LOG[0] = ZERO; EXP is uint16 over 0..2*ZERO,
    EXP[i] = 2**(i mod 65535) below ZERO and 0 from ZERO on."""
    exp = np.zeros(2 * ZERO + 1, np.uint16)
    log = np.full(ORDER + 1, ZERO, np.uint32)
    x = 1
    for i in range(ORDER):
        exp[i] = x
        log[x] = i
        x <<= 1
        if x & 0x10000:
            x ^= POLY
    exp[ORDER:ZERO] = exp[:ORDER]
    return log, exp



def mul_pow(lc: int, e: int) -> int:
    """(2**lc) ** e."""
    return int(_tables()[1][lc * e % ORDER])


def input_logs(n: int) -> list[int]:
    """The exponents n_i of the first n input constants."""
    if n > 32768:  # phi(65535): the number of usable exponents
        raise RepairError("PAR2 allows at most 32768 input slices")
    out, k = [], 0
    while len(out) < n:
        k += 1
        if k % 3 and k % 5 and k % 17 and k % 257:
            out.append(k)
    return out


def input_constants(n: int) -> list[int]:
    _, exp = _tables()
    return [int(exp[k]) for k in input_logs(n)]


def _words(data: bytes, slice_size: int) -> np.ndarray:
    if len(data) > slice_size:
        raise RepairError("slice longer than the slice size")
    return np.frombuffer(data.ljust(slice_size, b"\0"), "<u2")


def _accumulate(accs: list[np.ndarray], words: np.ndarray, logs: list[int]) -> None:
    """accs[r] ^= words * 2**logs[r] for each r (a log of ZERO multiplies by 0)."""
    log, exp = _tables()
    lw = log[words]
    for acc, lf in zip(accs, logs):
        acc ^= exp[lw + np.uint32(lf)]


def encode(slices: list[bytes], exponents: list[int]) -> list[bytes]:
    """The recovery blocks for ``exponents`` of the input ``slices`` (all one slice size, in
    input order). For tests and for checking a set; not fast."""
    size = len(slices[0])
    accs = [np.zeros(size // 2, np.uint16) for _ in exponents]
    for lc, s in zip(input_logs(len(slices)), slices):
        _accumulate(accs, _words(s, size), [lc * e % ORDER for e in exponents])
    return [a.astype("<u2").tobytes() for a in accs]


def _invert(m: list[list[int]]) -> list[list[int]]:
    """Gauss-Jordan inverse of a square matrix over GF(2^16); RepairError when singular."""
    log, exp = _tables()
    k = len(m)
    if not k:
        return []
    a = np.array([row + [int(i == j) for j in range(k)] for i, row in enumerate(m)], np.uint16)
    for c in range(k):
        p = next((r for r in range(c, k) if a[r, c]), None)
        if p is None:
            raise RepairError("the chosen recovery blocks cannot rebuild these slices (singular)")
        a[[c, p]] = a[[p, c]]
        a[c] = exp[log[a[c]] + np.uint32(ORDER - int(log[a[c, c]]))]
        for r in range(k):
            if r != c and a[r, c]:
                a[r] ^= exp[log[a[c]] + log[a[r, c]]]
    return a[:, k:].tolist()


class Repair:
    """Rebuild the ``missing`` input slices (indices in input order) from ``recovery``
    ([(exponent, data)], at least len(missing) blocks of distinct exponents).

    feed(index, data) every other input slice once, in any order; then result() gives
    {missing index: slice_size bytes} (the caller trims the last slice of a file)."""

    def __init__(self, slice_size: int, n_slices: int, missing: list[int],
                 recovery: list[tuple[int, bytes]]):
        k = len(missing)
        if slice_size <= 0 or slice_size % 4:
            raise RepairError("bad slice size")
        if len(set(missing)) != k or not all(0 <= i < n_slices for i in missing):
            raise RepairError("bad missing slice indices")
        blocks = list(dict(recovery).items())[:k]  # one block per exponent
        if len(blocks) < k:
            raise RepairError(f"{len(blocks)} recovery blocks cannot rebuild {k} slices")
        if any(not 0 <= e < ORDER or len(d) != slice_size for e, d in blocks):
            raise RepairError("bad recovery block")
        self.size, self.k, self.missing = slice_size, k, sorted(missing)
        self._logs = input_logs(n_slices)
        self._exps = [e for e, _ in blocks]
        self._rec = [d for _, d in blocks]
        self._minv = _invert([[mul_pow(self._logs[i], e) for i in self.missing] for e in self._exps])
        self._accs = [np.zeros(slice_size // 2, np.uint16) for _ in range(k)]
        self._fed: set[int] = set()

    def feed(self, index: int, data: bytes) -> None:
        if not 0 <= index < len(self._logs) or index in self.missing:
            raise RepairError(f"slice {index} is not a present input slice")
        if index in self._fed:
            raise RepairError(f"slice {index} fed twice")
        self._fed.add(index)
        if self.k:
            lc = self._logs[index]
            _accumulate(self._accs, _words(data, self.size), [lc * e % ORDER for e in self._exps])

    def result(self) -> dict[int, bytes]:
        left = len(self._logs) - self.k - len(self._fed)
        if left:
            raise RepairError(f"{left} present slices not fed")
        log, _ = _tables()
        # rhs_r = recovery_r minus the present slices' share (XOR) = sum_j M[r][j] * missing_j
        out = [np.zeros(self.size // 2, np.uint16) for _ in range(self.k)]
        for r, (acc, rec) in enumerate(zip(self._accs, self._rec)):
            _accumulate(out, acc ^ np.frombuffer(rec, "<u2"), [int(log[self._minv[j][r]]) for j in range(self.k)])
        return {m: o.astype("<u2").tobytes() for m, o in zip(self.missing, out)}
