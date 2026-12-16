"""Pure-Python Ed25519 sign/verify (RFC 8032), no third-party deps.

Used both by the activation-code generator (signing, private seed kept
server-side / in the owner's backup) and by 快乐跑步 itself (verifying
with the embedded public key only).  Slow but codes are tiny.
"""
import hashlib

_q = 2 ** 255 - 19
_l = 2 ** 252 + 27742317777372353535851937790883648493
_d = -121665 * pow(121666, _q - 2, _q) % _q
_I = pow(2, (_q - 1) // 4, _q)


def _xrecover(y):
    xx = (y * y - 1) * pow(_d * y * y + 1, _q - 2, _q) % _q
    x = pow(xx, (_q + 3) // 8, _q)
    if (x * x - xx) % _q != 0:
        x = x * _I % _q
    if (x * x - xx) % _q != 0:
        raise ValueError("bad point")
    if x % 2 != 0:
        x = _q - x
    return x


_By = 4 * pow(5, _q - 2, _q) % _q
_Bx = _xrecover(_By)
_B = (_Bx % _q, _By % _q)


def _edwards(P, Q):
    x1, y1 = P
    x2, y2 = Q
    denom = pow(1 + _d * x1 * x2 * y1 * y2, _q - 2, _q)
    x3 = (x1 * y2 + x2 * y1) * denom % _q
    denom = pow(1 - _d * x1 * x2 * y1 * y2, _q - 2, _q)
    y3 = (y1 * y2 + x1 * x2) * denom % _q
    return x3, y3


def _scalarmult(P, e):
    if e == 0:
        return 0, 1
    Q = _scalarmult(P, e // 2)
    Q = _edwards(Q, Q)
    if e & 1:
        Q = _edwards(Q, P)
    return Q


def _encodeint(y):
    return y.to_bytes(32, "little")


def _encodepoint(P):
    x, y = P
    bits = [(y >> i) & 1 for i in range(255)] + [x & 1]
    return bytes(sum(bits[i * 8 + j] << j for j in range(8)) for i in range(32))


def _bit(h, i):
    return (h[i // 8] >> (i % 8)) & 1


def _publickey(seed):
    h = hashlib.sha512(seed).digest()
    a = 2 ** 254 + sum(2 ** i * _bit(h, i) for i in range(3, 254))
    return _encodepoint(_scalarmult(_B, a)), a, h


def public_key(seed):
    """seed: 32 bytes -> 32-byte public key."""
    return _publickey(seed)[0]


def sign(seed, msg):
    """seed: 32 bytes, msg: bytes -> 64-byte signature."""
    pk, a, h = _publickey(seed)
    r = int.from_bytes(hashlib.sha512(h[32:64] + msg).digest(), "little") % _l
    R = _scalarmult(_B, r)
    S = (r + int.from_bytes(hashlib.sha512(_encodepoint(R) + pk + msg).digest(),
                            "little") * a) % _l
    return _encodepoint(R) + _encodeint(S)


def _decodeint(s):
    return int.from_bytes(s, "little")


def _decodepoint(s):
    y = sum(2 ** i * _bit(s, i) for i in range(255))
    x = _xrecover(y)
    if x & 1 != _bit(s, 255):
        x = _q - x
    return x, y


def verify(pk, msg, sig):
    """pk: 32 bytes, sig: 64 bytes -> True/False, never raises."""
    try:
        if len(pk) != 32 or len(sig) != 64:
            return False
        R = _decodepoint(sig[:32])
        A = _decodepoint(pk)
        S = _decodeint(sig[32:])
        if S >= _l:
            return False
        h = int.from_bytes(hashlib.sha512(sig[:32] + pk + msg).digest(),
                           "little") % _l
        return _scalarmult(_B, S) == _edwards(R, _scalarmult(A, h))
    except Exception:
        return False
