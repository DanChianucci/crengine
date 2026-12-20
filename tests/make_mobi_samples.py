#!/usr/bin/env python3
"""Generate small MOBI and KF8 (AZW3) books for tests/MOBI_TEST_PLAN.md.

Every file is written from scratch here (no third-party content), and each
one exercises a specific case of the Mobipocket and KF8 importers:

  mobi-control.mobi           MOBI 6 with none of the cases below (a control)
  mobi-trailing-entry.mobi    MOBI 6, a 200-byte trailing entry per text record
  mobi-indx-bytelength.mobi   MOBI 6, NCX index with a tag given as a byte length
  mobi-huffcdic.mobi          MOBI 6, HUFF/CDIC compressed text (variable length
                              codes, compressed dictionary entries, several
                              CDIC records)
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
    """A HUFF/CDIC dictionary like kindlegen's.

    The text is split into dictionary entries (single bytes and phrases), and
    each entry gets a canonical Huffman code from its frequency, so codes have
    different lengths, some longer than the 8 bits table 1 resolves. Compound
    phrases are themselves stored compressed, in terms of shorter entries
    (up to two levels deep), and the dictionary spans several CDIC records of
    2**bits entries each.

    Decoders look up the top 8 bits of the code in table 1: either the code
    length and maxcode (when the prefix gives the length, which kindlegen also
    does for codes longer than 8 bits), or a code length to start from in
    table 2's mincode and maxcode per length. An entry's index is (maxcode - code) for its
    length, so codes are assigned from the top down, shortest first.
    """

    def __init__(self, texts, phrases, compound, bits=5):
        """texts: the text records; phrases: entries stored as is; compound:
        entries stored compressed, using shorter entries."""
        self.bits = bits
        singles = sorted({bytes([b]) for t in list(texts) + phrases + compound for b in t})
        self.entries = singles + list(phrases) + list(compound)
        self.compound = set(compound)
        assert len(set(self.entries)) == len(self.entries)
        self.order = sorted(self.entries, key=len, reverse=True)
        # frequencies: in the text, and in the compound entries
        freq = dict.fromkeys(self.entries, 0)
        for t in texts:
            for tok in self.tokenize(t):
                freq[tok] += 1
        for c in compound:
            for tok in self.tokenize(c, shorter_than=len(c)):
                freq[tok] += 1
        for c in compound:
            assert freq[c], f'compound entry {c!r} not used'
        self.lengths = self.code_lengths({e: max(f, 1) for e, f in freq.items()})
        assert min(self.lengths.values()) <= 8 < max(self.lengths.values()) <= 16
        self.assign_codes()

    def tokenize(self, data, shorter_than=None):
        """Greedy longest match against the entries."""
        out, i = [], 0
        while i < len(data):
            for e in self.order:
                if (shorter_than is None or len(e) < shorter_than) and data.startswith(e, i):
                    out.append(e)
                    i += len(e)
                    break
        return out

    @staticmethod
    def code_lengths(freq):
        import heapq
        heap = [(f, n, [e]) for n, (e, f) in enumerate(sorted(freq.items()))]
        heapq.heapify(heap)
        lengths = dict.fromkeys(freq, 0)
        n = len(heap)
        while len(heap) > 1:
            f1, _, e1 = heapq.heappop(heap)
            f2, _, e2 = heapq.heappop(heap)
            for e in e1 + e2:
                lengths[e] += 1
            heapq.heappush(heap, (f1 + f2, n, e1 + e2))
            n += 1
        return lengths

    def assign_codes(self):
        """Canonical codes, from the top of the code space down: the entries
        of each length get consecutive dictionary indices, shortest first."""
        maxlen = max(self.lengths.values())
        by_len = {L: [e for e in self.entries if self.lengths[e] == L] for L in range(1, maxlen + 1)}
        self.code, self.dictionary, self.table2 = {}, [], [(0, 0)] * 32
        lo = 1  # lowest code of the previous length
        for L in range(1, maxlen + 1):
            hi = 2 * lo - 1
            n = len(by_len[L])
            lo = hi - n + 1
            base = len(self.dictionary)
            if self.dictionary or n:
                self.table2[L - 1] = (lo, hi + base)  # mincode, maxcode
            for k, e in enumerate(by_len[L]):
                self.code[e] = (hi - k, L)
                self.dictionary.append(e)
        assert lo == 0, 'incomplete code'
        self.maxcode = {L: self.table2[L - 1][1] for L in range(1, maxlen + 1)}

    def table1(self):
        out = []
        for prefix in range(256):
            short = [(c, L) for c, L in self.code.values() if L <= 8 and c == prefix >> (8 - L)]
            if short:
                L = short[0][1]
                out.append((self.maxcode[L] << 8) | 0x80 | L)
            else:  # the codes with this prefix are longer
                lens = {L for c, L in self.code.values() if L > 8 and c >> (L - 8) == prefix}
                L = min(lens)
                if len(lens) == 1:  # all of the same length: resolved here, as kindlegen does
                    out.append((self.maxcode[L] << 8) | 0x80 | L)
                else:  # look them up in table 2, from the shortest
                    out.append((self.maxcode[L] << 8) | L)
        return out

    def huff_record(self):
        t1 = self.table1()
        t2 = [v for pair in self.table2 for v in pair]
        # Big-endian tables, then the same tables little-endian, as kindlegen
        # writes them (readers such as libmobi expect the whole record).
        be = struct.pack('>256I', *t1) + struct.pack('>64I', *t2)
        le = struct.pack('<256I', *t1) + struct.pack('<64I', *t2)
        hdr = b'HUFF' + struct.pack('>IIIII', 0x18, 24, 24 + 1024,
                                    24 + len(be), 24 + len(be) + 1024)
        return hdr + be + le

    def encode(self, tokens):
        acc = nbits = 0
        for t in tokens:
            c, L = self.code[t]
            acc = (acc << L) | c
            nbits += L
        pad = -nbits % 8  # zero bits: the longest code, longer than 7 bits
        return (acc << pad).to_bytes((nbits + pad) // 8, 'big')

    def cdic_records(self):
        records = []
        per = 1 << self.bits
        for start in range(0, len(self.dictionary), per):
            chunk = self.dictionary[start:start + per]
            offsets, blob = bytearray(), bytearray()
            for e in chunk:
                offsets += struct.pack('>H', 2 * len(chunk) + len(blob))
                if e in self.compound:
                    data = self.encode(self.tokenize(e, shorter_than=len(e)))
                    blob += struct.pack('>H', len(data)) + data
                else:
                    blob += struct.pack('>H', 0x8000 | len(e)) + e  # 0x8000: stored as is
            records.append(b'CDIC' + struct.pack('>III', 0x10, len(self.dictionary), self.bits)
                           + bytes(offsets) + bytes(blob))
        return records

    def compress(self, chunk):
        return self.encode(self.tokenize(chunk))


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


def build_mobi6(title, intro, *, compression=2, huff=None, extra=b'', extra_flags=0,
                ncx_builder=None):
    """huff: (phrases, compound phrases) for HUFF/CDIC compression. extra: a
    trailing entry for each text record, as extra_flags says."""
    text, offsets = mobi6_html(title, intro)
    chunks = split_text(text)
    if huff is not None:
        huff = HuffCdic(chunks, *huff)
        text_recs = [huff.compress(c) for c in chunks]
    else:
        text_recs = [palmdoc_literal(c) for c in chunks]
    if extra_flags & 1:
        text_recs = [r + b'\0' for r in text_recs]  # multibyte entry: no overlap bytes
    text_recs = [r + extra for r in text_recs]
    records = [None] + text_recs
    first_non_book = len(records)
    huff_info = (0, 0)
    if huff is not None:
        cdics = huff.cdic_records()
        huff_info = (len(records), 1 + len(cdics))
        records += [huff.huff_record()] + cdics
    ncx = NONE
    if ncx_builder is not None:
        ncx = len(records)
        records += ncx_builder(offsets)
    first_resource = len(records)  # where resources would start: there are none
    records.append(eof())
    records[0] = record0(title=title, version=6, compression=compression,
                         text_length=len(text), text_records=len(chunks),
                         first_non_book=first_non_book, extra_flags=extra_flags, ncx=ncx,
                         huff=huff_info, first_resource=first_resource)
    return pdb(title.replace(' ', '_'), records)


def build_huff_bomb(title):
    """A small MOBI 6 file whose HUFF/CDIC text would expand to terabytes.

    Every code is 3 bits long (code c stands for phrase 7 - c). Phrase 0 is
    "A", and phrases 1 to 4 are compressed, each one being 512 bytes of the
    code of the one before: 1365 of them. The text, a single code for phrase
    4, would then be 1365^4 "A"s (about 3.5 TB). Readers must give up rather
    than run out of memory. Phrases 5 to 7 are empty (the text's padding is
    code 0, phrase 7)."""
    def repeated(code, nbytes):
        bits = format(code, '03b') * (nbytes * 8 // 3)
        bits += '0' * (nbytes * 8 - len(bits))
        return int(bits, 2).to_bytes(nbytes, 'big')

    t1 = [(7 << 8) | 0x80 | 3] * 256  # all codes: 3 bits, known from the first 8
    t2 = [0] * 64
    be = struct.pack('>256I', *t1) + struct.pack('>64I', *t2)
    le = struct.pack('<256I', *t1) + struct.pack('<64I', *t2)
    huff = b'HUFF' + struct.pack('>IIIII', 0x18, 24, 24 + 1024,
                                 24 + len(be), 24 + len(be) + 1024) + be + le

    phrases = [(True, b'A')] + [(False, repeated(7 - k, 512)) for k in range(4)]
    phrases += [(True, b'')] * 3
    table, body = b'', b''
    for literal, data in phrases:
        table += struct.pack('>H', 2 * len(phrases) + len(body))
        body += struct.pack('>H', (0x8000 if literal else 0) | len(data)) + data
    cdic = b'CDIC' + struct.pack('>III', 16, len(phrases), 3) + table + body

    text = bytes([0b01100000])  # phrase 4 (code 3), then padding
    records = [None, text]
    first_non_book = len(records)
    records += [huff, cdic]
    first_resource = len(records)
    records.append(eof())
    records[0] = record0(title=title, version=6, compression=17480,
                         text_length=4096, text_records=1,
                         first_non_book=first_non_book, huff=(2, 2),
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


def bytelength_ncx(offsets):
    """An NCX index where tag 6 has a 2-bit mask with both bits set: the size
    in bytes of its values is given instead, before the values of all the tags."""
    titles = [h for h, _ in CHAPTERS]
    cncx = bytearray()
    title_offs = []
    for t in titles:
        title_offs.append(len(cncx))
        b = t.encode()
        cncx += _cncx_len(len(b)) + b
    tagx = [(1, 1, 0x01, 0), (2, 1, 0x02, 0), (3, 1, 0x04, 0), (4, 1, 0x08, 0),
            (6, 2, 0x30, 0), (0, 0, 0, 1)]
    entries = []
    for k, off in enumerate(offsets):
        tag6 = vwi(k) + vwi(0)
        # [size of the tag 6 values] [tags 1 to 4] [tag 6 values]
        vals = vwi(len(tag6)) + vwi(off) + vwi(100) + vwi(title_offs[k]) + vwi(0) + tag6
        entries.append((b'%d' % k, 0x3F, vals))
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


def kf8_fragment_index(frags):
    """Fragment INDX and its CNCX. frags: (insert position in flow 0, file
    number, length), the label of each entry being its insert position. The
    offset of a fragment counts from the end of its file's skeleton."""
    pool, offs = cncx_pool(["P-//*[@aid='0']"])
    entries = []
    pos, lastfile = 0, None
    for seq, (insert, filenum, length) in enumerate(frags):
        if filenum != lastfile:
            pos, lastfile = 0, filenum
        entries.append((b'%010d' % insert, 0x0F,
                        vwi(offs[0]) + vwi(filenum) + vwi(seq) + vwi(pos) + vwi(length)))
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
    records += kf8_fragment_index(frags)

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

    junk = (b'[TRAILING ENTRY: should not be shown] ' * 6)[:198]
    entry = junk + bytes([0x81, 0x48])  # its size, 200 = 1 * 128 + 72, written backwards
    assert len(entry) == 200
    files['mobi-trailing-entry.mobi'] = build_mobi6(
        'Trailing Entry Sample',
        'Each text record of this MOBI 6 file ends with a 200-byte trailing entry '
        '(extra data flags 0x3). Real ones hold binary indexing data; here it is '
        'readable text so you can spot it if it leaks into the book.',
        extra=entry, extra_flags=0x3, ncx_builder=default_ncx)

    files['mobi-indx-bytelength.mobi'] = build_mobi6(
        'INDX Byte Length Sample',
        'The table of contents index of this MOBI 6 file has a tag whose values '
        'are given as a size in bytes. The TOC should list the three chapters.',
        ncx_builder=bytelength_ncx)

    phrases = [w.encode() for w in (
        ' the ', ' and ', '<p>', '</p>', ' of ', ' he ', ' was ', ' his ',
        ' to ', ' in ', ' a ', 'ing ', 'ed ', ' it', 'The ', ' had ', ' with ',
        ' lamp ', ' sea ', ' ship', ' storm', ' keeper ', 'Chapter ', '<h2>', '</h2>',
        '<mbp:pagebreak/>', 'er ', 'th', 'he', 'in', 'an', 'on', 'es', 'ou')]
    # stored compressed: in terms of the phrases above, and of each other
    compound = [w.encode() for w in (
        '</p><p>', '<h2>Chapter ', '<mbp:pagebreak/><h2>Chapter ',
        '</p><p>The keeper climbed', ' the night of the great storm. ')]
    files['mobi-huffcdic.mobi'] = build_mobi6(
        'HUFF CDIC Sample',
        'This MOBI 6 file uses HUFF/CDIC compression (type 17480), as some '
        'Amazon-made files do. If you can read this, it was decompressed.',
        compression=17480, huff=(phrases, compound), ncx_builder=default_ncx)

    # Not checked with the other readers: they have no such limits.
    files['mobi-huffbomb.mobi'] = build_huff_bomb('HUFF CDIC Bomb')

    files['kf8-textlength.azw3'] = build_kf8('KF8 Text Length Sample')

    files['kf8-structure.azw3'] = build_kf8_structure('KF8 Structure Sample')

    files['kf8-insertpos.azw3'] = build_kf8_structure('KF8 Insert Position Sample', bad_insert=True)

    for name, data in files.items():
        with open(os.path.join(outdir, name), 'wb') as f:
            f.write(data)
        print(f'{name}: {len(data)} bytes')


if __name__ == '__main__':
    main()
