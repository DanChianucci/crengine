#!/usr/bin/env python3
"""Generate small MOBI books for tests/MOBI_TEST_PLAN.md.

Every file is written from scratch here (no third-party content), and each
one exercises a specific case of the Mobipocket importer:

  mobi-control.mobi           MOBI 6 with none of the cases below (a control)
  mobi-huffcdic.mobi          MOBI 6, HUFF/CDIC compressed text

Usage: make_mobi_samples.py [outdir] (default: next to this script)
"""
import os
import struct
import sys

NONE = 0xFFFFFFFF


# ---------------------------------------------------------------- containers

def pdb(name, records):
    """Palm database with type BOOK, creator MOBI."""
    n = len(records)
    hdr = bytearray(78)
    hdr[0:32] = name.encode('ascii')[:31].ljust(32, b'\0')
    struct.pack_into('>HH', hdr, 32, 0, 0)
    hdr[60:68] = b'BOOKMOBI'
    struct.pack_into('>IIH', hdr, 68, 2 * n - 1, 0, n)
    offset = 78 + 8 * n + 2
    table = bytearray()
    for i, r in enumerate(records):
        table += struct.pack('>II', offset, 2 * i)
        offset += len(r)
    return bytes(hdr) + bytes(table) + b'\0\0' + b''.join(records)


def record0(*, title, version, compression, text_length, text_records,
            first_non_book, extra_flags=0, ncx=NONE, huff=(0, 0),
            fdst=None, first_resource=NONE, frag=NONE, skel=NONE, exth_extra=()):
    header_length = 0x108  # MOBI header length (KF8 style, also fine for MOBI 6)
    r = bytearray(16 + header_length)
    # PalmDOC header
    struct.pack_into('>HHIHHHH', r, 0, compression, 0, text_length,
                     text_records, 4096, 0, 0)
    # MOBI header
    r[16:20] = b'MOBI'
    struct.pack_into('>IIII', r, 20, header_length, 2, 65001, 0x4B4F5245)
    struct.pack_into('>I', r, 36, version)
    r[40:80] = b'\xff' * 40
    struct.pack_into('>I', r, 0x50, first_non_book)
    struct.pack_into('>III', r, 0x5C, 9, 0, 0)     # locale (English)
    struct.pack_into('>I', r, 0x68, version)       # min version
    struct.pack_into('>I', r, 0x6C, first_resource)
    struct.pack_into('>II', r, 0x70, *huff)
    struct.pack_into('>I', r, 0x80, 0x40)          # EXTH present
    r[0x84:0xA4] = b'\0' * 32
    struct.pack_into('>IIII', r, 0xA4, NONE, NONE, 0, 0)  # no DRM
    if fdst is not None:
        struct.pack_into('>II', r, 0xC0, fdst, 2)
    else:
        struct.pack_into('>HH', r, 0xC0, 1, text_records)
    struct.pack_into('>II', r, 0xC8, NONE, 1)      # FCIS
    struct.pack_into('>II', r, 0xD0, NONE, 1)      # FLIS
    struct.pack_into('>H', r, 0xF2, extra_flags)
    struct.pack_into('>III', r, 0xF4, ncx, frag, skel)  # NCX, fragments, skeletons
    # EXTH: author (100), title (503)
    exth_recs = [(100, b'KOReader test suite'), (503, title.encode())] + list(exth_extra)
    body = b''.join(struct.pack('>II', t, 8 + len(v)) + v for t, v in exth_recs)
    exth = b'EXTH' + struct.pack('>II', 12 + len(body), len(exth_recs)) + body
    exth += b'\0' * (-len(exth) % 4)
    name_offset = len(r) + len(exth)
    name = title.encode()
    struct.pack_into('>II', r, 0x54, name_offset, len(name))
    out = bytes(r) + exth + name + b'\0\0'
    return out + b'\0' * (-len(out) % 4)


def split_text(data, size=4096):
    return [data[i:i + size] for i in range(0, len(data), size)]


def palmdoc_literal(chunk):
    """PalmDOC 'compression' using only literals: valid, just not smaller."""
    out = bytearray()
    for b in chunk:
        if b == 0 or 0x09 <= b <= 0x7F:
            out.append(b)
        else:
            out += bytes([1, b])
    return bytes(out)


def eof():
    return b'\xe9\x8e\r\n'


# ---------------------------------------------------------------- HUFF/CDIC

class HuffCdic:
    """A HUFF/CDIC dictionary with fixed 8-bit codes.

    Codes 0x00-0x7F stand for the ASCII byte itself; codes 0x80-0xFF stand
    for whole phrases. Code c maps to dictionary entry 255 - c (the decoder
    computes (maxcode - code) >> (32 - codelen), with maxcode = 0xFF...).
    """

    def __init__(self, phrases):
        assert len(phrases) <= 128
        self.phrases = list(phrases) + [b''] * (128 - len(phrases))
        # longest first, for greedy matching
        self.order = sorted((p for p in phrases if p), key=len, reverse=True)
        self.code = {p: 0x80 + i for i, p in enumerate(self.phrases) if p}

    def entry(self, code):
        if code < 0x80:
            return bytes([code])
        return self.phrases[code - 0x80] or b'?'

    def huff_record(self):
        table1 = b''.join(struct.pack('>I', (255 << 8) | 0x80 | 8) for _ in range(256))
        table2 = b'\0' * (64 * 4)
        hdr = b'HUFF' + struct.pack('>IIIII', 0x18, 24, 24 + 1024, 0, 0)
        return hdr + table1 + table2

    def cdic_record(self):
        entries = [self.entry(255 - i) for i in range(256)]
        offsets = bytearray()
        blob = bytearray()
        base = 2 * 256
        for e in entries:
            offsets += struct.pack('>H', base + len(blob))
            blob += struct.pack('>H', 0x8000 | len(e)) + e  # 0x8000: literal entry
        return b'CDIC' + struct.pack('>III', 0x10, 256, 8) + bytes(offsets) + bytes(blob)

    def compress(self, chunk):
        out = bytearray()
        i = 0
        while i < len(chunk):
            for p in self.order:
                if chunk.startswith(p, i):
                    out.append(self.code[p])
                    i += len(p)
                    break
            else:
                assert chunk[i] < 0x80, 'HUFF sample text must be ASCII'
                out.append(chunk[i])
                i += 1
        return bytes(out)


# ---------------------------------------------------------------- INDX (NCX)

def vwi(n):
    """Forward variable width integer (last byte has the high bit set)."""
    out = [n & 0x7F]
    n >>= 7
    while n:
        out.append(n & 0x7F)
        n >>= 7
    out.reverse()
    out[-1] |= 0x80
    return bytes(out)


def indx_records(entries, tagx):
    """entries: list of (label, control_byte, [values bytes in stream order]).
    tagx: list of (tag, values_per_entry, mask, end_flag)."""
    tagx_body = b''.join(bytes(t) for t in tagx)
    tagx_sec = b'TAGX' + struct.pack('>II', 12 + len(tagx_body), 1) + tagx_body
    # header record
    hdr = bytearray(0xC0)
    hdr[0:4] = b'INDX'
    struct.pack_into('>I', hdr, 4, 0xC0)            # header length
    struct.pack_into('>I', hdr, 4 + 5 * 4, 1)       # 1 index record
    struct.pack_into('>I', hdr, 4 + 6 * 4, 65001)   # encoding
    struct.pack_into('>I', hdr, 4 + 7 * 4, NONE)
    struct.pack_into('>I', hdr, 4 + 8 * 4, len(entries))
    struct.pack_into('>I', hdr, 4 + 12 * 4, 1)      # 1 CNCX record
    struct.pack_into('>I', hdr, 4 + 44 * 4, 0xC0)   # TAGX offset
    hdr = bytes(hdr) + tagx_sec
    # index record
    body = bytearray()
    starts = []
    for label, ctrl, values in entries:
        starts.append(0xC0 + len(body))
        body += bytes([len(label)]) + label + bytes([ctrl]) + values
    rec = bytearray(0xC0)
    rec[0:4] = b'INDX'
    struct.pack_into('>I', rec, 4, 0xC0)
    rec = rec + body
    rec += b'\0' * (-len(rec) % 4)
    idxt_off = len(rec)
    struct.pack_into('>I', rec, 4 + 4 * 4, idxt_off)
    struct.pack_into('>I', rec, 4 + 5 * 4, len(entries))
    rec += b'IDXT' + b''.join(struct.pack('>H', s) for s in starts)
    rec += b'\0' * (-len(rec) % 4)
    return [hdr, bytes(rec)]


# ---------------------------------------------------------------- content

CHAPTERS = [
    ("Chapter One: The Lighthouse",
     "The keeper climbed the spiral stair each evening at dusk, counting the steps "
     "as his father had taught him. There were one hundred and twelve of them, and "
     "he had never once lost count, not even on the night of the great storm. "),
    ("Chapter Two: The Storm",
     "The wind came from the west, carrying salt and sand, and the windows of the "
     "lamp room rattled in their frames. Far below, the sea threw itself against "
     "the rocks again and again, as if it meant to tear the island loose. "),
    ("Chapter Three: The Ship",
     "Just before midnight he saw it: a single light, low on the water, rising and "
     "falling with the swell. A ship, close to the reef and drifting closer. He "
     "trimmed the wick, polished the glass, and turned the great lens toward it. "),
]


def mobi6_html(title, intro, repeat=6):
    """HTML text of a MOBI 6 book, and the byte offset of each chapter heading."""
    parts = [f'<html><head><guide></guide></head><body>'
             f'<h1>{title}</h1><p>{intro}</p><mbp:pagebreak/>']
    offsets = []
    for heading, para in CHAPTERS:
        offsets.append(len(''.join(parts).encode()))
        parts.append(f'<h2>{heading}</h2>')
        parts += [f'<p>{para}</p>'] * repeat
        parts.append('<mbp:pagebreak/>')
    parts.append('<p>THE END</p></body></html>')
    return ''.join(parts).encode(), offsets


def build_mobi6(title, intro, *, compression=2, huff=None, ncx_builder=None):
    text, offsets = mobi6_html(title, intro)
    chunks = split_text(text)
    text_recs = []
    for c in chunks:
        if compression == 17480:
            data = huff.compress(c)
        else:
            data = palmdoc_literal(c)
        text_recs.append(data)
    records = [None] + text_recs
    first_non_book = len(records)
    huff_info = (0, 0)
    if huff is not None:
        huff_info = (len(records), 2)
        records += [huff.huff_record(), huff.cdic_record()]
    ncx = NONE
    if ncx_builder is not None:
        ncx = len(records)
        records += ncx_builder(offsets)
    records.append(eof())
    records[0] = record0(title=title, version=6, compression=compression,
                         text_length=len(text), text_records=len(chunks),
                         first_non_book=first_non_book, ncx=ncx, huff=huff_info)
    return pdb(title.replace(' ', '_'), records)


def default_ncx(offsets):
    """A plain NCX index, as kindlegen writes it: single-bit tag masks."""
    titles = [h for h, _ in CHAPTERS]
    cncx = bytearray()
    title_offs = []
    for t in titles:
        title_offs.append(len(cncx))
        b = t.encode()
        cncx += _cncx_len(len(b)) + b
    tagx = [(1, 1, 0x01, 0), (2, 1, 0x02, 0), (3, 1, 0x04, 0), (4, 1, 0x08, 0), (0, 0, 0, 1)]
    entries = []
    for k, off in enumerate(offsets):
        vals = vwi(off) + vwi(100) + vwi(title_offs[k]) + vwi(0)
        entries.append((b'%d' % k, 0x0F, vals))
    return indx_records(entries, tagx) + [bytes(cncx)]


def _cncx_len(n):
    # CNCX strings are prefixed with a forward VWI too
    return vwi(n)


def main():
    outdir = sys.argv[1] if len(sys.argv) > 1 else os.path.dirname(os.path.abspath(__file__))
    os.makedirs(outdir, exist_ok=True)

    files = {}

    files['mobi-control.mobi'] = build_mobi6(
        'Control Sample',
        'A plain MOBI 6 file: PalmDOC text, no trailing entries, a plain NCX index. '
        'It should look the same with the old and the new code.',
        ncx_builder=default_ncx)

    phrases = [w.encode() for w in (
        ' the ', ' and ', '</p><p>', '<p>', '</p>', ' of ', ' he ', ' was ', ' his ',
        ' to ', ' in ', ' a ', 'ing ', 'ed ', ' it', 'The ', ' had ', ' with ',
        ' lamp ', ' sea ', ' ship', ' storm', ' keeper ', 'Chapter ', '<h2>', '</h2>',
        '<mbp:pagebreak/>', 'er ', 'th', 'he', 'in', 'an', 'on', 'es', 'ou')]
    files['mobi-huffcdic.mobi'] = build_mobi6(
        'HUFF CDIC Sample',
        'This MOBI 6 file uses HUFF/CDIC compression (type 17480), as some '
        'Amazon-made files do. If you can read this, it was decompressed.',
        compression=17480, huff=HuffCdic(phrases), ncx_builder=default_ncx)

    for name, data in files.items():
        with open(os.path.join(outdir, name), 'wb') as f:
            f.write(data)
        print(f'{name}: {len(data)} bytes')


if __name__ == '__main__':
    main()
