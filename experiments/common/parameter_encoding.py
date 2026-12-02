"""Independent physical-key transforms; never alter segment payloads or IDs.

SFC axes retain the original Morton input's unsigned float32 coordinate bits.
Hilbert uses a 2-D square with longitude as x, latitude as y, and the usual
order-one traversal (0,0),(0,1),(1,1),(1,0). Production keys use 32 bits/axis.
"""
import struct


def morton_decode(code, bits=32):
    if not 1 <= bits <= 32 or not 0 <= code < 1 << (2 * bits):
        raise ValueError("invalid Morton code or precision")
    x = y = 0
    for i in range(bits):
        x |= ((code >> (2 * i + 1)) & 1) << i
        y |= ((code >> (2 * i)) & 1) << i
    return x, y


def morton_encode(x, y, bits=32):
    _check_axes(x, y, bits)
    return sum((((x >> i) & 1) << (2 * i + 1)) |
               (((y >> i) & 1) << (2 * i)) for i in range(bits))


def _check_axes(x, y, bits):
    if not 1 <= bits <= 32 or not (0 <= x < 1 << bits and 0 <= y < 1 << bits):
        raise ValueError("invalid SFC axes or precision")


def hilbert_encode(x, y, bits=32):
    _check_axes(x, y, bits)
    distance = 0
    side = 1 << (bits - 1)
    while side:
        rx, ry = bool(x & side), bool(y & side)
        distance += side * side * ((3 * rx) ^ ry)
        if not ry:
            if rx:
                x, y = side - 1 - x, side - 1 - y
            x, y = y, x
        side >>= 1
    return distance


def hilbert_decode(distance, bits=32):
    if not 1 <= bits <= 32 or not 0 <= distance < 1 << (2 * bits):
        raise ValueError("invalid Hilbert code or precision")
    x = y = 0
    side = 1
    while side < 1 << bits:
        rx = (distance >> 1) & 1
        ry = (distance ^ rx) & 1
        if not ry:
            if rx:
                x, y = side - 1 - x, side - 1 - y
            x, y = y, x
        x += side * rx
        y += side * ry
        distance >>= 2
        side <<= 1
    return x, y


def transform_e7_key(key, value, bucket_seconds=3600, sfc="Z-Order"):
    if len(key) != 27 or key[0] != 0xE7 or value[:4] != struct.pack('<I', 0x32676553):
        raise ValueError("unexpected canonical segment record")
    if bucket_seconds <= 0:
        raise ValueError("bucket width must be positive")
    start = struct.unpack_from('<I', value, 4)[0]
    morton = int.from_bytes(key[5:13], 'big')
    if sfc == "Z-Order":
        spatial = morton
    elif sfc == "Hilbert":
        spatial = hilbert_encode(*morton_decode(morton))
    elif sfc == "Gray-code":
        spatial = gray_rank(morton)
    elif sfc == "Double-Gray-code":
        x, y = morton_decode(morton)
        spatial = gray_rank(morton_encode(x ^ (x >> 1), y ^ (y >> 1)))
    else:
        raise ValueError("unsupported SFC")
    return b'\xe7' + (start // bucket_seconds).to_bytes(4, 'big') + spatial.to_bytes(8, 'big') + key[13:]


def gray_rank(code):
    """Inverse binary-reflected Gray code; Haverkort ranking operation."""
    result = code
    shift = 1
    while shift < 64:
        result ^= result >> shift
        shift *= 2
    return result

def sfc_encode(x,y,kind,bits=32):
    if kind == 'Z-Order':return morton_encode(x,y,bits)
    if kind == 'Hilbert':return hilbert_encode(x,y,bits)
    if kind == 'Gray-code':return gray_rank(morton_encode(x,y,bits))
    if kind == 'Double-Gray-code':return gray_rank(morton_encode(x^(x>>1),y^(y>>1),bits))
    raise ValueError(kind)

def sfc_decode(code,kind,bits=32):
    if kind=='Z-Order':return morton_decode(code,bits)
    if kind=='Hilbert':return hilbert_decode(code,bits)
    x,y=morton_decode(code^(code>>1),bits)
    if kind=='Double-Gray-code':x,y=gray_rank(x),gray_rank(y)
    elif kind!='Gray-code':raise ValueError(kind)
    return x,y
