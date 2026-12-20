#!/usr/bin/env python3
"""Generate small MOBI and KF8 (AZW3) books for tests/MOBI_TEST_PLAN.md.

Every file is written from scratch here (no third-party content), and each
one exercises a specific case of the Mobipocket and KF8 importers:

  mobi-control.mobi           MOBI 6 with none of the cases below (a control)
  mobi-huffcdic.mobi          MOBI 6, HUFF/CDIC compressed text
  kf8-textlength.azw3         KF8, header text length covering flow 0 only
  kf8-structure.azw3          KF8 with skeleton/fragment files, kindle:pos links,
                              an embedded image (also the cover), CSS & SVG
                              flows, and a nested NCX
  kf8-insertpos.azw3          The same, with fragment insert positions inside a tag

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
            fdst=None, fdst_count=0, first_resource=NONE, frag=NONE, skel=NONE,
            exth_extra=()):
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
        struct.pack_into('>II', r, 0xC0, fdst, fdst_count)
    else:
        struct.pack_into('>HH', r, 0xC0, 1, text_records)
    struct.pack_into('>II', r, 0xC8, NONE, 1)      # FCIS
    struct.pack_into('>II', r, 0xD0, NONE, 1)      # FLIS
    struct.pack_into('>H', r, 0xF2, extra_flags)
    struct.pack_into('>III', r, 0xF4, ncx, frag, skel)  # NCX, fragments, skeletons
    struct.pack_into('>II', r, 0x100, NONE, NONE)  # no DATP, no guide index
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
        entries1 = [(255 << 8) | 0x80 | 8] * 256
        entries2 = [0] * 64
        # Big-endian tables, then the same tables little-endian, as kindlegen
        # writes them (readers such as libmobi expect the whole record).
        be = struct.pack('>256I', *entries1) + struct.pack('>64I', *entries2)
        le = struct.pack('<256I', *entries1) + struct.pack('<64I', *entries2)
        hdr = b'HUFF' + struct.pack('>IIIII', 0x18, 24, 24 + 1024,
                                    24 + len(be), 24 + len(be) + 1024)
        return hdr + be + le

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
    first_resource = len(records)  # where resources would start: there are none
    records.append(eof())
    records[0] = record0(title=title, version=6, compression=compression,
                         text_length=len(text), text_records=len(chunks),
                         first_non_book=first_non_book, ncx=ncx, huff=huff_info,
                         first_resource=first_resource)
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


def build_kf8(title):
    """KF8 whose header text length only covers flow 0 (the XHTML): readers
    must take the flow boundaries from the FDST record, not from the header."""
    css = (b'body { font-family: serif; }\n'
           b'h1 { text-align: center; font-size: 2.2em; color: #b00000; '
           b'border-bottom: 4px double #b00000; padding-bottom: 0.3em; }\n'
           b'h2 { text-align: center; font-variant: small-caps; color: #0050a0; }\n'
           b'p { text-indent: 0; margin: 0.8em 2em; text-align: justify; }\n'
           b'p.note { border: 2px solid #0050a0; background: #e8f0ff; padding: 0.5em; '
           b'font-family: sans-serif; text-align: center; }\n')
    body = [f'<h1 aid="1">{title}</h1>',
            '<p class="note">If this box is blue with a border, the heading above is '
            'red, centered and underlined, and the chapter titles are blue small '
            'caps, the stylesheet (KF8 flow 1) was found.</p>']
    for heading, para in CHAPTERS:
        body.append(f'<h2>{heading}</h2>')
        body += [f'<p>{para}</p>'] * 4
    sk = ('<?xml version="1.0" encoding="utf-8"?>\n'
          '<html xmlns="http://www.w3.org/1999/xhtml"><head>'
          f'<title>{title}</title>'
          '<link href="kindle:flow:0001?mime=text/css" rel="stylesheet" type="text/css"/>'
          '</head><body aid="0"></body></html>').encode()
    frag = ''.join(body).encode()
    insert = sk.index(b'<body aid="0">') + len(b'<body aid="0">')
    flow0 = sk + frag
    raw = flow0 + css
    chunks = split_text(raw)
    records = [None] + [palmdoc_literal(c) for c in chunks]
    first_non_book = len(records)
    skel_idx = len(records)
    records += kf8_skeleton_index([(0, len(sk))])
    frag_idx = len(records)
    records += kf8_fragment_index([(insert, 0, len(frag))])
    first_resource = len(records)  # where resources would start: there are none
    fdst_idx = len(records)
    bounds = [(0, len(flow0)), (len(flow0), len(raw))]
    records.append(fdst_record(bounds))
    records.append(eof())
    records[0] = record0(title=title, version=8, compression=2,
                         text_length=len(flow0), text_records=len(chunks),
                         first_non_book=first_non_book, fdst=fdst_idx,
                         fdst_count=len(bounds), first_resource=first_resource,
                         frag=frag_idx, skel=skel_idx)
    return pdb(title.replace(' ', '_'), records)


def kf8_skeleton_index(skels):
    """Skeleton INDX and its (empty) CNCX. KF8 stores each XHTML file as a
    skeleton (the file with its <body> emptied) followed in flow 0 by the
    fragments to insert back into it. skels: (start, length) in flow 0."""
    entries = [(b'SKEL%010d' % k, 0x03, vwi(1) + vwi(s) + vwi(l))
               for k, (s, l) in enumerate(skels)]
    return (indx_records(entries, [(1, 1, 0x01, 0), (6, 2, 0x02, 0), (0, 0, 0, 1)])
            + [b'\0' * 4])


def kf8_fragment_index(frags, bad_insert=False):
    """Fragment INDX and its CNCX. frags: (insert position in flow 0, file
    number, length), the label of each entry being its insert position."""
    pool, offs = cncx_pool(["P-//*[@aid='0']"])
    entries = []
    pos = 0
    for seq, (insert, filenum, length) in enumerate(frags):
        entries.append((b'%010d' % insert, 0x0F,
                        vwi(offs[0]) + vwi(filenum) + vwi(seq) + vwi(0 if bad_insert else pos)
                        + vwi(length)))
        pos += length
    return indx_records(entries, [(2, 1, 0x01, 0), (3, 1, 0x02, 0), (4, 1, 0x04, 0),
                                  (6, 2, 0x08, 0), (0, 0, 0, 1)]) + [pool]


def fdst_record(bounds):
    return (b'FDST' + struct.pack('>II', 12, len(bounds))
            + b''.join(struct.pack('>II', a, b) for a, b in bounds))


def png(width, height, gray):
    """A tiny grayscale PNG: gray(x, y) gives each pixel's value."""
    import zlib

    def chunk(kind, data):
        c = kind + data
        return struct.pack('>I', len(data)) + c + struct.pack('>I', zlib.crc32(c) & 0xFFFFFFFF)
    rows = b''.join(b'\0' + bytes(gray(x, y) for x in range(width)) for y in range(height))
    return (b'\x89PNG\r\n\x1a\n'
            + chunk(b'IHDR', struct.pack('>IIBBBBB', width, height, 8, 0, 0, 0, 0))
            + chunk(b'IDAT', zlib.compress(rows)) + chunk(b'IEND', b''))


def base32(n, width):
    """Kindle's base 32 (0-9, A-V), as used in kindle:pos links."""
    digits = '0123456789ABCDEFGHIJKLMNOPQRSTUV'
    out = ''
    while n:
        out = digits[n % 32] + out
        n //= 32
    return out.rjust(width, '0')


def cncx_pool(strings):
    """CNCX record for strings, and the offset of each."""
    pool = bytearray()
    offs = []
    for t in strings:
        offs.append(len(pool))
        b = t.encode()
        pool += _cncx_len(len(b)) + b
    return bytes(pool), offs


def build_kf8_structure(title, bad_insert=False):
    """KF8 with the structure kindlegen produces: flow 0 is a list of skeletons,
    each followed by the fragments to insert into it, and internal links are
    kindle:pos:fid:XXXX:off:YYYYYYYYYY references into those fragments.
    With bad_insert, the insert positions fall inside the <body> tag, as in some
    badly formed files: readers re-anchor them after the tag carrying the
    fragment's aid."""
    css = (b'h2 { color: #0050a0; }\n'
           b'p.target { border: 2px solid #b00000; padding: 0.3em; }\n')
    svg = (b'<svg xmlns="http://www.w3.org/2000/svg" width="60" height="60">'
           b'<circle cx="30" cy="30" r="25" fill="none" stroke="black" stroke-width="4"/></svg>')
    image = png(16, 16, lambda x, y: 0 if (x // 4 + y // 4) % 2 else 255)

    def skeleton(n):
        return ('<?xml version="1.0" encoding="utf-8"?>'
                '<html xmlns="http://www.w3.org/1999/xhtml"><head>'
                f'<title>{title} {n}</title>'
                '<link href="kindle:flow:0001?mime=text/css" rel="stylesheet" type="text/css"/>'
                '</head><body aid="0"></body></html>').encode()

    # Fragment 1's link targets fragment 2's <p class="target">, whose offset we
    # only know once fragment 2 is written: fill it in afterwards.
    frag2 = ('<h2 aid="3">Chapter Two: The Storm</h2>'
             f'<p aid="4">{CHAPTERS[1][1]}</p>'
             f'<p aid="5" class="target">LINK TARGET. {CHAPTERS[2][1]}</p>'
             '<p aid="6"><a href="kindle:pos:fid:0000:off:0000000000">Back to chapter one</a></p>').encode()
    target_off = frag2.index(b'<p aid="5"')
    frag1 = ('<h2 aid="1">Chapter One: The Lighthouse</h2>'
             f'<p aid="2">{CHAPTERS[0][1]}'
             f'<a href="kindle:pos:fid:0001:off:{base32(target_off, 10)}">Go to the link target</a></p>'
             '<p><img src="kindle:embed:0001?mime=image/png" alt="checkerboard"/></p>'
             '<p><img src="kindle:flow:0002?mime=image/svg+xml" alt="circle"/></p>').encode()

    flow0 = bytearray()
    skels, frags, frag_starts = [], [], []
    for n, frag in enumerate((frag1, frag2)):
        sk = skeleton(n + 1)
        start = len(flow0)
        insert = start + sk.index(b'<body aid="0">') + len(b'<body aid="0">')
        if bad_insert:
            insert -= 3  # inside the <body aid="0"> tag
        skels.append((start, len(sk)))
        frags.append((insert, n, len(frag)))
        frag_starts.append(start + len(sk))
        flow0 += sk + frag
    flow0 = bytes(flow0)
    raw = flow0 + css + svg

    chunks = split_text(raw)
    # Records in kindlegen's order: text, indices, resources, FDST, EOF.
    records = [None] + [palmdoc_literal(c) for c in chunks]
    first_non_book = len(records)

    skel_idx = len(records)
    records += kf8_skeleton_index(skels)
    frag_idx = len(records)
    records += kf8_fragment_index(frags, bad_insert)

    # NCX with all the tags kindlegen and calibre write: offset and length in
    # flow 0, label, depth, kindle:pos target, parent, first and last child.
    ncx_idx = len(records)
    pool, offs = cncx_pool(["Chapter One", "Chapter Two", "The Link Target"])
    tagx = [(1, 1, 0x01, 0), (2, 1, 0x02, 0), (3, 1, 0x04, 0), (4, 1, 0x08, 0),
            (6, 2, 0x10, 0), (21, 1, 0x20, 0), (22, 1, 0x40, 0), (23, 1, 0x80, 0),
            (0, 0, 0, 1)]
    f1, f2 = frag_starts
    entries = [
        (b'0', 0x1F, vwi(f1) + vwi(len(frag1)) + vwi(offs[0]) + vwi(0) + vwi(0) + vwi(0)),
        (b'1', 0xDF, vwi(f2) + vwi(len(frag2)) + vwi(offs[1]) + vwi(0) + vwi(1) + vwi(0)
                     + vwi(2) + vwi(2)),  # first and last child: entry 2
        (b'2', 0x3F, vwi(f2 + target_off) + vwi(len(frag2) - target_off) + vwi(offs[2])
                     + vwi(1) + vwi(1) + vwi(target_off) + vwi(1)),  # parent: entry 1
    ]
    records += indx_records(entries, tagx)
    records.append(pool)

    first_resource = len(records)
    records.append(image)

    fdst_idx = len(records)
    bounds = [(0, len(flow0)), (len(flow0), len(flow0) + len(css)), (len(flow0) + len(css), len(raw))]
    records.append(fdst_record(bounds))
    records.append(eof())
    records[0] = record0(title=title, version=8, compression=2,
                         text_length=len(raw), text_records=len(chunks),
                         first_non_book=first_non_book, fdst=fdst_idx,
                         fdst_count=len(bounds), first_resource=first_resource,
                         ncx=ncx_idx, frag=frag_idx, skel=skel_idx,
                         exth_extra=[(201, struct.pack('>I', 0))])  # cover: resource 0
    return pdb(title.replace(' ', '_'), records)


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

    files['kf8-textlength.azw3'] = build_kf8('KF8 Text Length Sample')

    files['kf8-structure.azw3'] = build_kf8_structure('KF8 Structure Sample')

    files['kf8-insertpos.azw3'] = build_kf8_structure('KF8 Insert Position Sample', bad_insert=True)

    for name, data in files.items():
        with open(os.path.join(outdir, name), 'wb') as f:
            f.write(data)
        print(f'{name}: {len(data)} bytes')


if __name__ == '__main__':
    main()
