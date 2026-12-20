/*******************************************************

   CoolReader Engine

   mobiutil.cpp: helpers for the Mobipocket importer

   Text record decompression (PalmDOC), trailing entries,
   and INDX index parsing, moved out of pdbfmt.cpp.

   This file is distributed under the GNU GPL license.

*******************************************************/

#include "../include/mobiutil.h"
#include "../include/lvstring.h"

#include <algorithm>

namespace mobi {

namespace {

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
size_t readTagMap( const std::string & d, const std::vector<TagxTag> & tagxTags, u32 controlByteCount,
                 size_t start, size_t end, IndexEntry & entry ) {
    const uint8_t * data = (const uint8_t *)d.data();
    size_t pos = start + controlByteCount;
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
        std::vector<u32> & values = entry.tags[tg.tag];
        u32 v;
        if ( bits == tg.bitmask && (tg.bitmask & (tg.bitmask - 1)) != 0 ) {
            // All the bits of a multi-bit mask: the values' size in bytes comes first
            u32 bytes;
            if ( !readVwi(data, end, pos, bytes) )
                break;
            size_t stop = std::min(end, pos + bytes);
            while ( pos < stop && readVwi(data, stop, pos, v) )
                values.push_back(v);
        } else {
            // Otherwise the bits give how many sets of values there are
            u32 sets = bits;
            for ( u32 m = tg.bitmask; !(m & 1); m >>= 1 )
                sets >>= 1;
            for ( u32 i = 0; i < sets * tg.numOfValues && readVwi(data, end, pos, v); i++ )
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
    for ( u32 flag = 0x8000; flag; flag >>= 1 ) {
        if ( !(extraFlags & flag) )
            continue;
        if ( end == 0 )
            break;
        u32 n = d[end-1];
        if ( flag == 1 ) {
            // Multibyte overlap: drop the count byte, then the bytes of the
            // character continued in the next record
            n &= 3;
            end--;
            //CRLog::trace("block %d: removing %d bytes of multibyte character", index, n);
            for ( u32 i = n; i > 0 && end > 0; i-- ) {
                uint8_t b = d[end-1];
                if ( !(b & 0x80) )
                    break;
                end--;
                if ( (b & 0xC0) != 0x80 )
                    break;
            }
        } else {
            // Trailing entry, ending with its size
            if ( !(n & 0x80) ) {
                u32 n2 = end >= 2 ? d[end-2] : 0;
                n = (n & 0x7F) | ((n2 & 0x7F) << 16);
            } else {
                n &= 0x7F;
            }
            if ( n > 0 && end >= n ) {
                //CRLog::trace("block %d: removing %d bytes of extra data type %d", index, n, flag);
                end -= n;
            }
        }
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
            if ( dist > out.size() - base ) {
                // before the start of the record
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
            // <1-byte length><label> (skipped)
            size_t labelLength = (uint8_t)r[start];
            if ( start + 1 + labelLength + controlByteCount > end )
                continue;
            IndexEntry entry;
            size_t pos = readTagMap(r, tagxTags, controlByteCount, start + 1 + labelLength, end, entry);
            if ( pos < end )
                CRLog::trace("MOBI TOC: index entry %u has %d unconsumed trailing byte(s)", j, (int)(end - pos));
            entries.push_back(entry);
        }
    }
    return true;
}

}
