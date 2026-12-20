#ifndef MOBIUTIL_H
#define MOBIUTIL_H

// Helpers shared by the Mobipocket (pdbfmt.cpp) and KF8 (kf8fmt.cpp) importers.
// Buffer based (std::string).

#include <cstdint>
#include <cstring>
#include <functional>
#include <map>
#include <string>
#include <vector>

namespace mobi {

typedef uint32_t u32;

const u32 NONE = 0xFFFFFFFF;

inline u32 be16( const std::string & s, size_t off ) {
    if ( off + 2 > s.size() )
        return 0;
    return ((u32)(uint8_t)s[off] << 8) | (u32)(uint8_t)s[off+1];
}

inline u32 be32( const std::string & s, size_t off ) {
    if ( off + 4 > s.size() )
        return 0;
    return ((u32)(uint8_t)s[off] << 24) | ((u32)(uint8_t)s[off+1] << 16)
         | ((u32)(uint8_t)s[off+2] << 8) | (u32)(uint8_t)s[off+3];
}

inline bool startsWith( const std::string & s, size_t off, const char * magic ) {
    size_t n = strlen(magic);
    return off <= s.size() && n <= s.size() - off && s.compare(off, n, magic) == 0;
}

/// Reads a forward-encoded variable width integer (7 bits per byte, big endian,
/// the last byte has its high bit set) at data[pos], advancing pos.
/// Returns false if the data runs out or the value doesn't fit in 32 bits.
bool readVwi( const uint8_t * data, size_t size, size_t & pos, u32 & value );

/// Returns the size of a text record once its trailing entries are removed
/// (extraFlags: the "extra data flags" from the MOBI header).
size_t trimTrailingEntries( const char * data, size_t size, u32 extraFlags );

/// PalmDOC (LZ77 flavor) decompression of a text record, appended to out.
void palmdocUnpack( const char * src, size_t size, std::string & out );

/// HUFF/CDIC decompression (as produced by kindlegen -c2).
class HuffCdic {
public:
    HuffCdic();
    /// huff: the HUFF record, cdics: the CDIC records that follow it.
    bool load( const std::string & huff, const std::vector<std::string> & cdics );
    /// Decompresses a text record, appended to out.
    bool unpack( const char * src, size_t size, std::string & out );
private:
    bool decode( const std::string & data, std::string & out, int nesting );
    // First table: by the top 8 bits of a code
    struct Prefix {
        u32 length;     // the code's length if known, else where to start looking
        bool known;
        uint64_t limit; // see m_limit
    };
    Prefix m_prefixes[256];
    // Second table, by code length (left-aligned on 32 bits): the lowest code,
    // and the limit codes are numbered down from (phrase = limit - code)
    uint64_t m_lowest[33];
    uint64_t m_limit[33];
    struct Phrase {
        std::string bytes;
        bool expanded;  // false while still compressed
        bool expanding; // to catch phrases made of themselves
    };
    std::vector<Phrase> m_phrases;
    size_t m_expandedSize; // all expanded phrases, so far
};

/// An entry of an INDX index: its label, and the values of its tags.
struct IndexEntry {
    std::string label;
    std::map< u32, std::vector<u32> > tags;

    /// Value i of tag t, or def if absent
    u32 tag( u32 t, size_t i = 0, u32 def = NONE ) const {
        std::map< u32, std::vector<u32> >::const_iterator it = tags.find(t);
        if ( it == tags.end() || i >= it->second.size() )
            return def;
        return it->second[i];
    }
};

/// Fetches PDB record index into data. Returns false if there is no such record.
typedef std::function<bool( u32 index, std::string & data )> RecordReader;

/// Reads the INDX index whose header is record idx: its entries, and the strings of
/// its CTOC/CNCX records (raw bytes, keyed by offset, as referenced by the entries' tags).
/// Returns false on structural errors in the header record.
bool readIndex( const RecordReader & readRecord, u32 idx,
                std::vector<IndexEntry> & entries, std::map<u32, std::string> & strings );

}

#endif // MOBIUTIL_H
