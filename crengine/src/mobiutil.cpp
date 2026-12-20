/*******************************************************

   CoolReader Engine

   mobiutil.cpp: helpers shared by the Mobipocket and KF8 importers

   Text record decompression (PalmDOC, HUFF/CDIC), trailing entries,
   and INDX index parsing.

   This file is distributed under the GNU GPL license.

*******************************************************/

#include "../include/mobiutil.h"
#include "../include/lvstring.h"

#include <algorithm>

namespace mobi {

namespace {

// HUFF/CDIC phrases can be stored compressed, in terms of other phrases:
// how deep that may go before we give up on the file.
const int MAX_PHRASE_NESTING = 32;
// Limits on what bad data can make us decode: the most a text record or a
// phrase may expand to (in real books: 4096 bytes and a few hundred), and
// all the expanded phrases together (a few tens of KB).
const size_t MAX_EXPANSION = 64 * 1024;
const size_t MAX_EXPANDED_PHRASES = 16 * 1024 * 1024;

// The 32 bits of data starting at bit position bit (most significant bit
// first), with zeros past its end.
inline u32 bitsAt( const std::string & data, size_t bit ) {
    size_t byte = bit / 8;
    uint64_t window = 0;
    for ( size_t i = 0; i < 5; i++ ) {
        window <<= 8;
        if ( byte + i < data.size() )
            window |= (uint8_t)data[byte + i];
    }
    return (u32)(window >> (8 - bit % 8));
}

bool hasTagx( const std::string & hdr, u32 off ) {
    return (uint64_t)off + 12 <= (uint64_t)hdr.size() && startsWith(hdr, off, "TAGX");
}

// A TAGX entry: tag, number of values, bitmask (in the current control byte),
// and eof (set on the entries that close a control byte)
struct TagxTag {
    uint8_t tag, numOfValues, bitmask, eof;
};

// Reads the tags of an index entry, whose control bytes are at d[start] and
// tag values follow them, up to end. Returns where the values stopped.
// The control bytes say which tags are present, and how many values each
// has. For a tag with all the bits of a multi-bit mask set, the size in
// bytes of its values is given instead, before the values of all the tags.
size_t readTagMap( const std::string & d, const std::vector<TagxTag> & tagxTags, u32 controlByteCount,
                 size_t start, size_t end, IndexEntry & entry ) {
    const uint8_t * data = (const uint8_t *)d.data();
    size_t pos = start + controlByteCount;
    struct Present {
        uint8_t tag;
        bool inBytes; // count is a size in bytes, not a number of values
        u32 count;
    };
    std::vector<Present> present;
    u32 cbIndex = 0;
    for ( const TagxTag & tg : tagxTags ) {
        if ( cbIndex >= controlByteCount )
            break;
        if ( tg.eof ) {
            cbIndex++;
            continue;
        }
        u32 bits = data[start + cbIndex] & tg.bitmask;
        if ( bits == 0 )
            continue; // tag absent
        Present p = { tg.tag, false, 0 };
        if ( bits == tg.bitmask && (tg.bitmask & (tg.bitmask - 1)) != 0 ) {
            p.inBytes = true;
            if ( !readVwi(data, end, pos, p.count) )
                return pos;
        } else {
            // the bits give how many sets of values there are
            u32 sets = bits;
            for ( u32 m = tg.bitmask; !(m & 1); m >>= 1 )
                sets >>= 1;
            p.count = sets * tg.numOfValues;
        }
        present.push_back(p);
    }
    for ( const Present & p : present ) {
        std::vector<u32> & values = entry.tags[p.tag];
        u32 v;
        if ( p.inBytes ) {
            size_t stop = std::min(end, pos + p.count);
            while ( pos < stop && readVwi(data, stop, pos, v) )
                values.push_back(v);
        } else {
            for ( u32 i = 0; i < p.count && readVwi(data, end, pos, v); i++ )
                values.push_back(v);
        }
    }
    return pos;
}

} // anonymous namespace

bool readVwi( const uint8_t * data, size_t size, size_t & pos, u32 & value ) {
    value = 0;
    while ( pos < size ) {
        uint8_t b = data[pos++];
        u32 v = b & 0x7F;
        // value<<7 | v must stay within 32 bits
        if ( value > (0xFFFFFFFFu - v) >> 7 )
            return false;
        value = (value << 7) | v;
        if ( b & 0x80 )
            return true;
    }
    return false;
}

size_t trimTrailingEntries( const char * data, size_t size, u32 extraFlags ) {
    const uint8_t * d = (const uint8_t *)data;
    size_t end = size;
    // Trailing entries (flags 0x2 to 0x8000), each ending with its size,
    // written backwards: 7 bits per byte from the last one, up to the one
    // with its top bit set
    for ( u32 flag = 0x8000; flag > 1; flag >>= 1 ) {
        if ( !(extraFlags & flag) )
            continue;
        u32 n = 0;
        for ( u32 shift = 0, i = end; i > 0 && shift < 28; shift += 7 ) {
            uint8_t b = d[--i];
            n |= (u32)(b & 0x7F) << shift;
            if ( b & 0x80 )
                break;
        }
        end = n > end ? 0 : end - n;
    }
    // Multibyte overlap (flag 0x1): the bytes of a character continued in
    // the next record, then their count (in the low 2 bits of the last byte)
    if ( (extraFlags & 1) && end > 0 ) {
        size_t n = (d[end-1] & 3) + 1;
        end = n > end ? 0 : end - n;
    }
    return end;
}

void palmdocUnpack( const char * src, size_t size, std::string & out ) {
    size_t base = out.size();
    size_t i = 0;
    while ( i < size ) {
        uint8_t c = (uint8_t)src[i++];
        if ( c >= 1 && c <= 8 ) {
            // literal run
            if ( i + c > size )
                break;
            out.append(src + i, c);
            i += c;
        } else if ( c < 0x80 ) {
            out += (char)c;
        } else if ( c >= 0xC0 ) {
            out += ' ';
            out += (char)(c ^ 0x80);
        } else {
            // back reference, within this record
            if ( i >= size )
                break;
            u32 m = ((u32)c << 8) | (uint8_t)src[i++];
            size_t dist = (m >> 3) & 0x7FF;
            size_t len = (m & 7) + 3;
            if ( dist == 0 || dist > out.size() - base ) {
                // to nothing, or to before the start of the record
                out.append(len, '?');
                //CRLog::trace("wrong offset");
                continue;
            }
            size_t from = out.size() - dist;
            for ( size_t k = 0; k < len; k++ ) {
                char b = out[from + k];
                out += b;
            }
        }
    }
}

// HUFF/CDIC: text is a stream of Huffman codes (most significant bit first),
// each standing for a phrase of the dictionary held by the CDIC records.
// The HUFF record holds two tables. The first one is indexed by the top 8
// bits of a code: it gives its length if those bits are enough to tell,
// else a length to start looking from in the second one, which has the
// lowest code of each length. Codes of a given length are numbered down
// from a "limit" value: phrase number = limit - code.
// (Values in the tables are given for codes of their length: we keep them
// left-aligned on 32 bits, as we compare them with 32 bits of input.)

HuffCdic::HuffCdic() : m_expandedSize(0) {
    memset(m_prefixes, 0, sizeof(m_prefixes));
    memset(m_lowest, 0, sizeof(m_lowest));
    memset(m_limit, 0, sizeof(m_limit));
}

static uint64_t leftAlignedLimit( u32 value, u32 length ) {
    return (((uint64_t)value + 1) << (32 - length)) - 1;
}

bool HuffCdic::load( const std::string & huff, const std::vector<std::string> & cdics ) {
    // HUFF: magic, header length (24), offsets of the two tables
    if ( !startsWith(huff, 0, "HUFF") || be32(huff, 4) != 24 )
        return false;
    size_t byPrefix = be32(huff, 8);
    size_t byLength = be32(huff, 12);
    if ( byPrefix + 256 * 4 > huff.size() || byLength + 32 * 8 > huff.size() )
        return false;
    for ( int prefix = 0; prefix < 256; prefix++ ) {
        u32 v = be32(huff, byPrefix + 4 * prefix);
        Prefix & p = m_prefixes[prefix];
        p.length = v & 0x1F;
        p.known = (v & 0x80) != 0;
        if ( p.length == 0 || (p.length <= 8 && !p.known) )
            return false;
        p.limit = leftAlignedLimit(v >> 8, p.length);
    }
    for ( u32 length = 1; length <= 32; length++ ) {
        size_t at = byLength + 8 * (length - 1);
        m_lowest[length] = (uint64_t)be32(huff, at) << (32 - length);
        m_limit[length] = leftAlignedLimit(be32(huff, at + 4), length);
    }
    // CDIC records: magic, header length (16), total number of phrases, and
    // log2 of the number of phrases per record. Then a table of 16-bit offsets
    // (from the end of the header) to each phrase: a 16-bit word, whose top
    // bit is set if the phrase is stored as is, and whose other bits give the
    // length of what follows.
    m_phrases.clear();
    m_expandedSize = 0;
    for ( const std::string & cdic : cdics ) {
        if ( !startsWith(cdic, 0, "CDIC") || be32(cdic, 4) != 16 )
            return false;
        size_t total = be32(cdic, 8);
        u32 perRecordLog2 = be32(cdic, 12);
        if ( perRecordLog2 > 16 || total < m_phrases.size() )
            return false;
        size_t count = std::min((size_t)1 << perRecordLog2, total - m_phrases.size());
        if ( 16 + 2 * count > cdic.size() )
            return false;
        for ( size_t k = 0; k < count; k++ ) {
            size_t at = 16 + be16(cdic, 16 + 2 * k);
            u32 word = be16(cdic, at);
            size_t length = word & 0x7FFF;
            if ( at + 2 + length > cdic.size() )
                return false;
            Phrase phrase;
            phrase.bytes = cdic.substr(at + 2, length);
            phrase.expanded = (word & 0x8000) != 0;
            phrase.expanding = false;
            m_phrases.push_back(phrase);
        }
    }
    return !m_phrases.empty();
}

bool HuffCdic::unpack( const char * src, size_t size, std::string & out ) {
    return decode(std::string(src, size), out, 0);
}

bool HuffCdic::decode( const std::string & data, std::string & out, int nesting ) {
    if ( nesting > MAX_PHRASE_NESTING )
        return false;
    const size_t end = data.size() * 8;
    const size_t start = out.size();
    size_t bit = 0;
    while ( bit < end ) {
        u32 code = bitsAt(data, bit);
        const Prefix & p = m_prefixes[code >> 24];
        u32 length = p.length;
        uint64_t limit = p.limit;
        if ( !p.known ) {
            while ( length < 32 && code < m_lowest[length] )
                length++;
            limit = m_limit[length];
        }
        if ( bit + length > end )
            break; // what is left is padding
        bit += length;
        uint64_t number = (limit - code) >> (32 - length);
        if ( number >= m_phrases.size() )
            return false;
        Phrase & phrase = m_phrases[number];
        if ( !phrase.expanded ) {
            if ( phrase.expanding )
                return false; // made of itself
            phrase.expanding = true;
            std::string expansion;
            if ( !decode(phrase.bytes, expansion, nesting + 1) )
                return false;
            m_expandedSize += expansion.size();
            if ( m_expandedSize > MAX_EXPANDED_PHRASES )
                return false;
            phrase.bytes.swap(expansion);
            phrase.expanded = true;
            phrase.expanding = false;
        }
        out += phrase.bytes;
        if ( out.size() - start > MAX_EXPANSION )
            return false;
    }
    return true;
}

bool readIndex( const RecordReader & readRecord, u32 idx,
                std::vector<IndexEntry> & entries, std::map<u32, std::string> & strings ) {
    std::string hdr;
    if ( !readRecord(idx, hdr) || hdr.size() < 0xC0 || !startsWith(hdr, 0, "INDX") )
        return false;
    u32 count = be32(hdr, 4 + 5 * 4);   // word 5: number of index records
    u32 nstrings = be32(hdr, 4 + 12 * 4); // word 12: number of CTOC/CNCX records
    if ( count < 1 || count > 0xFFFF || nstrings > 0xFFFF )
        return false;

    // TAGX: word 44 gives its offset, but it can be junk: TAGX normally
    // follows the header right away, so try the header length (word 0) too.
    u32 tagx = be32(hdr, 4 + 44 * 4);
    if ( !hasTagx(hdr, tagx) ) {
        u32 alt = be32(hdr, 4);
        if ( alt == tagx || !hasTagx(hdr, alt) )
            return false;
        tagx = alt;
    }
    u32 firstEntryOffset = be32(hdr, tagx + 4);
    u32 controlByteCount = be32(hdr, tagx + 8);
    if ( controlByteCount < 1 || controlByteCount > 32 )
        return false;
    if ( firstEntryOffset <= 12 || (uint64_t)tagx + firstEntryOffset > (uint64_t)hdr.size() )
        return false;
    std::vector<TagxTag> tagxTags;
    for ( u32 i = 12; i + 4 <= firstEntryOffset && tagxTags.size() < 64; i += 4 ) {
        size_t p = (size_t)tagx + i;
        tagxTags.push_back({(uint8_t)hdr[p], (uint8_t)hdr[p+1], (uint8_t)hdr[p+2], (uint8_t)hdr[p+3]});
    }
    if ( 12 + 4 * (uint64_t)tagxTags.size() < firstEntryOffset )
        CRLog::trace("MOBI TOC: TAGX section declares more than %d tag entries (firstEntryOff=%u); extra entries ignored",
                (int)tagxTags.size(), firstEntryOffset);

    // ORDT: a table mapping label bytes to characters, which some indexes with
    // non-latin labels have (its size, and the offset of its 16-bit version)
    std::vector<u32> ordt;
    u32 ordtSize = be32(hdr, 0xA8);
    u32 ordtOffset = be32(hdr, 0xB0);
    if ( ordtSize > 0 && ordtSize <= 0x10000 && startsWith(hdr, ordtOffset, "ORDT") ) {
        for ( u32 k = 0; k < ordtSize; k++ )
            ordt.push_back(be16(hdr, (size_t)ordtOffset + 4 + 2 * k));
    }

    // CTOC/CNCX: pool of <vwi length><string>, referenced by offset (+ 0x10000 per record)
    for ( u32 k = 0; k < nstrings; k++ ) {
        std::string c;
        if ( !readRecord(idx + 1 + count + k, c) )
            break;
        const uint8_t * data = (const uint8_t *)c.data();
        size_t p = 0;
        while ( p < c.size() ) {
            size_t entryStart = p;
            u32 len;
            if ( !readVwi(data, c.size(), p, len) || len > c.size() - p )
                break;
            strings[k * 0x10000 + (u32)entryStart] = c.substr(p, len);
            p += len;
        }
    }

    // Index records: entries listed in the IDXT table at the end
    for ( u32 ri = 0; ri < count; ri++ ) {
        std::string r;
        if ( !readRecord(idx + 1 + ri, r) || r.size() < 12 )
            continue;
        if ( !startsWith(r, 0, "INDX") )
            break;
        u32 idxtOffset = be32(r, 4 + 4 * 4); // word 4
        u32 entryCount = be32(r, 4 + 5 * 4); // word 5
        if ( entryCount > 0xFFFF )
            continue;
        if ( (uint64_t)idxtOffset + 4 + 2 * (uint64_t)entryCount > (uint64_t)r.size() )
            continue;
        if ( !startsWith(r, idxtOffset, "IDXT") )
            continue;
        for ( u32 j = 0; j < entryCount; j++ ) {
            size_t start = be16(r, (size_t)idxtOffset + 4 + 2 * j);
            size_t end = j + 1 < entryCount ? be16(r, (size_t)idxtOffset + 4 + 2 * (j + 1)) : idxtOffset;
            if ( end <= start || end > r.size() )
                continue;
            // <1-byte length><label>
            size_t labelLength = (uint8_t)r[start];
            if ( start + 1 + labelLength + controlByteCount > end )
                continue;
            IndexEntry entry;
            for ( size_t k = 0; k < labelLength; k++ ) {
                uint8_t b = (uint8_t)r[start + 1 + k];
                u32 ch = b < ordt.size() ? ordt[b] : b;
                entry.label += ch < 0x80 ? (char)ch : '?';
            }
            size_t pos = readTagMap(r, tagxTags, controlByteCount, start + 1 + labelLength, end, entry);
            if ( pos < end )
                CRLog::trace("MOBI TOC: index entry %u has %d unconsumed trailing byte(s)", j, (int)(end - pos));
            entries.push_back(entry);
        }
    }
    return true;
}

}
