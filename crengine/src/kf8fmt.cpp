/*******************************************************

   CoolReader Engine

   kf8fmt.cpp: KF8 (AZW3) support

   KF8 is Amazon's EPUB-like format: XHTML, CSS, images and fonts, packed in a
   Mobipocket (PDB) container. Rather than teaching the DOM builder about it,
   we rebuild the original EPUB-like structure in memory, and hand that over to
   the EPUB importer (so we get the exact same rendering, TOC, cover and
   metadata handling as with EPUB).

   The rebuilt book is laid out as: content.opf and toc.ncx, the XHTML files
   in text/, the other flows (CSS, SVG) in flows/, images and fonts in
   resources/.

   This file is distributed under the GNU GPL license.

*******************************************************/

#include "../include/kf8fmt.h"
#include "../include/mobiutil.h"

#include <algorithm>
#include <cctype>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <deque>
#include <map>
#include <set>
#include <vector>
#include <zlib.h>

#include "../include/lvstring.h"

namespace kf8 {

namespace {

using mobi::u32;
using mobi::NONE;
using mobi::be16;
using mobi::be32;
using mobi::startsWith;

// Compression types (PalmDOC header)
const u32 COMPRESSION_NONE = 1;
const u32 COMPRESSION_PALMDOC = 2;
const u32 COMPRESSION_HUFFCDIC = 17480;

// ASCII case insensitive comparison of n bytes
bool equalsIgnoreCase( const char * a, const char * b, size_t n ) {
    for ( size_t i = 0; i < n; i++ ) {
        if ( tolower((unsigned char)a[i]) != tolower((unsigned char)b[i]) )
            return false;
    }
    return true;
}

std::string strFormat( const char * fmt, unsigned n ) {
    char buf[64];
    snprintf(buf, sizeof(buf), fmt, n);
    return buf;
}

std::string xmlEscape( const std::string & s ) {
    std::string out;
    out.reserve(s.size());
    for ( char c : s ) {
        switch ( c ) {
            case '&': out += "&amp;"; break;
            case '<': out += "&lt;"; break;
            case '>': out += "&gt;"; break;
            case '"': out += "&quot;"; break;
            default:
                // Drop control characters that are invalid in XML 1.0
                if ( (uint8_t)c >= 0x20 || c == '\t' || c == '\n' || c == '\r' )
                    out += c;
        }
    }
    return out;
}

// Kindle's base 32 (0-9, A-V), used in kindle:embed/kindle:flow/kindle:pos links
inline int base32Digit( char c ) {
    if ( c >= '0' && c <= '9' )
        return c - '0';
    if ( c >= 'A' && c <= 'V' )
        return c - 'A' + 10;
    if ( c >= 'a' && c <= 'v' )
        return c - 'a' + 10;
    return -1;
}

// Parses base 32 digits at s[pos], advancing pos. Returns false if there were none.
bool parseBase32( const std::string & s, size_t & pos, u32 & value ) {
    size_t start = pos;
    value = 0;
    while ( pos < s.size() && base32Digit(s[pos]) >= 0 ) {
        value = value * 32 + (u32)base32Digit(s[pos]);
        pos++;
    }
    return pos > start;
}

// A kindle:embed:XXXX[?query], kindle:flow:XXXX[?query] or kindle:pos:fid:XXXX:off:YYYY reference
struct Ref {
    bool ok;   // whether its number(s) could be parsed
    u32 a, b;  // embed/flow: a is the number; pos: a is the fid, b the offset
    size_t end; // where it ends in the text
};

Ref parseRef( const std::string & s, size_t pos, bool posFid ) {
    Ref r = { false, 0, 0, pos };
    r.ok = parseBase32(s, pos, r.a);
    if ( posFid ) {
        if ( r.ok && s.compare(pos, 5, ":off:") == 0 ) {
            pos += 5;
            r.ok = parseBase32(s, pos, r.b);
        } else {
            r.ok = false;
        }
        while ( pos < s.size() && !strchr("'\"> \t\r\n", s[pos]) )
            pos++;
    } else if ( pos < s.size() && s[pos] == '?' ) {
        while ( pos < s.size() && !strchr("'\")> \t\r\n", s[pos]) )
            pos++;
    }
    r.end = pos;
    return r;
}

// Calls replace for each reference starting with token in s, which either appends the
// replacement to out and returns true, or returns false to keep the reference as is.
template <typename F>
std::string replaceRefs( const std::string & s, const char * token, F replace ) {
    const size_t tokenLength = strlen(token);
    const bool posFid = strcmp(token, "kindle:pos:fid:") == 0;
    std::string out;
    size_t pos = 0;
    for ( size_t p; (p = s.find(token, pos)) != std::string::npos; ) {
        Ref r = parseRef(s, p + tokenLength, posFid);
        out.append(s, pos, p - pos);
        if ( !r.ok || !replace(r, out) )
            out.append(s, p, r.end - p);
        pos = r.end;
    }
    out.append(s, pos, std::string::npos);
    return out;
}

// ---------------------------------------------------------------------------
// PDB container

class Pdb {
public:
    bool parse( const std::string & data ) {
        m_data = &data;
        if ( data.size() < 78 || !startsWith(data, 60, "BOOKMOBI") )
            return false;
        u32 n = be16(data, 76);
        if ( n == 0 || 78 + 8 * (size_t)n > data.size() )
            return false;
        std::vector<size_t> offsets;
        for ( u32 i = 0; i < n; i++ )
            offsets.push_back(be32(data, 78 + 8 * i));
        for ( u32 i = 0; i < n; i++ ) {
            size_t start = offsets[i];
            size_t end = i + 1 < n ? offsets[i+1] : data.size();
            if ( start > data.size() || end > data.size() || end < start )
                start = end = 0; // treat broken records as empty
            m_records.push_back(std::make_pair(start, end - start));
        }
        return true;
    }
    size_t count() const { return m_records.size(); }
    const char * ptr( size_t i ) const {
        return i < m_records.size() ? m_data->data() + m_records[i].first : NULL;
    }
    size_t size( size_t i ) const {
        return i < m_records.size() ? m_records[i].second : 0;
    }
    std::string record( size_t i ) const {
        if ( i >= m_records.size() )
            return std::string();
        return m_data->substr(m_records[i].first, m_records[i].second);
    }
private:
    const std::string * m_data = NULL;
    std::vector< std::pair<size_t, size_t> > m_records;
};

// ---------------------------------------------------------------------------
// Record 0: PalmDOC + MOBI + EXTH headers
// (offsets are relative to the start of record 0)

struct Header {
    u32 compression = 0;
    u32 textLength = 0;
    u32 textRecordCount = 0;
    u32 encryption = 0;
    u32 mobiHeaderLength = 0;
    u32 encoding = 0;
    u32 uniqueId = 0;
    u32 version = 0;
    u32 firstResource = NONE;
    u32 huffOffset = NONE;
    u32 huffCount = 0;
    u32 exthFlags = 0;
    u32 fdst = NONE;
    u32 extraFlags = 0;
    u32 ncx = NONE;
    u32 frag = NONE;
    u32 skel = NONE;
    std::string fullName;
    std::multimap<u32, std::string> exth;

    std::string exthString( u32 type ) const {
        std::multimap<u32, std::string>::const_iterator it = exth.find(type);
        return it == exth.end() ? std::string() : it->second;
    }
};

bool parseHeader( const std::string & r0, Header & h, bool withExth ) {
    if ( r0.size() < 0x108 || !startsWith(r0, 16, "MOBI") )
        return false;
    h.compression = be16(r0, 0);
    h.textLength = be32(r0, 4);
    h.textRecordCount = be16(r0, 8);
    h.encryption = be16(r0, 12);
    h.mobiHeaderLength = be32(r0, 20);
    h.encoding = be32(r0, 28);
    h.uniqueId = be32(r0, 32);
    h.version = be32(r0, 36);
    h.firstResource = be32(r0, 0x6C);
    h.huffOffset = be32(r0, 0x70);
    h.huffCount = be32(r0, 0x74);
    h.exthFlags = be32(r0, 0x80);
    h.fdst = be32(r0, 0xC0);
    h.extraFlags = be16(r0, 0xF2);
    h.ncx = be32(r0, 0xF4);
    h.frag = be32(r0, 0xF8);
    h.skel = be32(r0, 0xFC);
    if ( !withExth )
        return true;
    u32 nameOffset = be32(r0, 0x54);
    u32 nameLength = be32(r0, 0x58);
    if ( (size_t)nameOffset + nameLength <= r0.size() )
        h.fullName = r0.substr(nameOffset, nameLength);
    if ( h.exthFlags & 0x40 ) {
        size_t p = 16 + (size_t)h.mobiHeaderLength;
        if ( startsWith(r0, p, "EXTH") ) {
            u32 count = be32(r0, p + 8);
            size_t q = p + 12;
            for ( u32 i = 0; i < count; i++ ) {
                u32 type = be32(r0, q);
                u32 len = be32(r0, q + 4);
                if ( len < 8 || q + len > r0.size() )
                    break;
                h.exth.insert(std::make_pair(type, r0.substr(q + 8, len - 8)));
                q += len;
            }
        }
    }
    return true;
}

// ---------------------------------------------------------------------------
// Text decompression

bool extractText( const Pdb & pdb, const Header & h, std::string & raw, std::string & error ) {
    mobi::HuffCdic huff;
    if ( h.compression == COMPRESSION_HUFFCDIC ) {
        std::vector<std::string> cdics;
        for ( u32 r = h.huffOffset + 1; r < h.huffOffset + h.huffCount && r < pdb.count(); r++ )
            cdics.push_back(pdb.record(r));
        if ( !huff.load(pdb.record(h.huffOffset), cdics) ) {
            error = "invalid HUFF/CDIC records";
            return false;
        }
    }
    raw.reserve(h.textLength);
    for ( u32 i = 1; i <= h.textRecordCount && i < pdb.count(); i++ ) {
        const char * data = pdb.ptr(i);
        size_t size = mobi::trimTrailingEntries(data, pdb.size(i), h.extraFlags);
        switch ( h.compression ) {
            case COMPRESSION_NONE:
                raw.append(data, size);
                break;
            case COMPRESSION_PALMDOC:
                mobi::palmdocUnpack(data, size, raw);
                break;
            case COMPRESSION_HUFFCDIC:
                if ( !huff.unpack(data, size, raw) ) {
                    error = "HUFF/CDIC decompression failed";
                    return false;
                }
                break;
            default:
                error = "unsupported compression";
                return false;
        }
    }
    // NOTE: Don't truncate to textLength: on some files, it only covers the
    // XHTML flow, while the FDST table (and the CSS & SVG flows) go further.
    return !raw.empty();
}

// ---------------------------------------------------------------------------
// INDX records

using mobi::IndexEntry;

bool readPdbIndex( const Pdb & pdb, u32 idx, std::vector<IndexEntry> & entries, std::map<u32, std::string> & strings ) {
    mobi::RecordReader reader = [&pdb]( u32 index, std::string & data ) {
        if ( index >= pdb.count() )
            return false;
        data = pdb.record(index);
        return true;
    };
    return mobi::readIndex(reader, idx, entries, strings);
}

// ---------------------------------------------------------------------------
// Tag & attribute helpers

// Finds the value of attribute name (case insensitive) in a tag. Returns false if absent.
bool getAttr( const std::string & tag, const char * name, std::string & value ) {
    size_t nl = strlen(name);
    for ( size_t i = 1; i + nl < tag.size(); i++ ) {
        if ( !isspace((unsigned char)tag[i-1]) || !equalsIgnoreCase(tag.c_str() + i, name, nl) )
            continue;
        size_t j = i + nl;
        while ( j < tag.size() && isspace((unsigned char)tag[j]) )
            j++;
        if ( j >= tag.size() || tag[j] != '=' )
            continue;
        j++;
        while ( j < tag.size() && isspace((unsigned char)tag[j]) )
            j++;
        if ( j >= tag.size() || (tag[j] != '"' && tag[j] != '\'') )
            continue;
        size_t k = tag.find_first_of("\"'", j + 1);
        if ( k == std::string::npos )
            continue;
        value = tag.substr(j + 1, k - j - 1);
        return true;
    }
    return false;
}

// ---------------------------------------------------------------------------
// In-memory container (like an opened EPUB zip) over the files of a converted book

class KF8Container : public LVNamedContainer {
public:
    /// The KF8 file: images are served from it, so it must not change once the book is loaded
    std::string & source() { return m_source; }
    /// Adds a generated file (its data is moved in)
    void add( const std::string & path, std::string & data ) {
        m_blobs.push_back(std::string());
        m_blobs.back().swap(data);
        add(path, m_blobs.back().data(), m_blobs.back().size());
    }
    /// Adds a file whose data lives in source()
    void add( const std::string & path, const char * data, size_t size ) {
        LVCommonContainerItemInfo * item = new LVCommonContainerItemInfo();
        item->SetItemInfo(Utf8ToUnicode(path.c_str()), (lvsize_t)size, 0);
        item->SetSrc((lvpos_t)m_files.size(), (lvsize_t)size, 0);
        Add(item);
        m_files.push_back(std::make_pair(data, size));
    }
    virtual LVContainer * GetParentContainer() { return NULL; }
    virtual lverror_t GetSize( lvsize_t * pSize ) {
        if ( !pSize )
            return LVERR_FAIL;
        *pSize = (lvsize_t)GetObjectCount();
        return LVERR_OK;
    }
    virtual LVStreamRef OpenStream( const lChar32 * fname, lvopen_mode_t /*mode*/ ) {
        if ( fname[0] == '/' )
            fname++;
        const LVContainerItemInfo * info = GetObjectInfo(lString32(fname));
        if ( !info )
            return LVStreamRef(); // not found
        const std::pair<const char *, size_t> & f =
            m_files[(size_t)static_cast<const LVCommonContainerItemInfo *>(info)->GetSrcPos()];
        // A copy, so the stream stays valid whatever the container's fate
        LVStreamRef stream = LVCreateMemoryStream((void *)f.first, (int)f.second, true);
        stream->SetName(info->GetName());
        return stream;
    }
private:
    std::string m_source;
    std::deque<std::string> m_blobs; // a deque, so adding one never moves the others
    std::vector< std::pair<const char *, size_t> > m_files;
};

// ---------------------------------------------------------------------------
// The book itself
//
// Flow 0 holds the XHTML files, each stored as a skeleton (the file with
// parts of its content taken out) followed by those parts ("fragments").
// The fragment index says where each one goes back in its skeleton, which
// element it belongs to (as a selector: P-//*[@aid='...']), and where its
// text is (as an offset from the end of the skeleton). Links and TOC entries
// point at positions in flow 0 (as a fragment and an offset in it), so while
// rebuilding the files we keep track of where each run of flow 0 ends up.

struct Skeleton {
    u32 fragmentCount, start, length;
};

struct Fragment {
    u32 insertAt;      // where it goes, as a position in flow 0
    std::string aid;   // the aid of the element it belongs to
    u32 sequence;      // its number, as kindle:pos links give it
    u32 offset, length;
    u32 from = NONE;   // where its text actually is in flow 0
};

// A run of flow 0, as placed in a rebuilt file
struct Run {
    u32 from, length;
};

// An id we give (or found on) the element starting at some position of a file
struct Anchor {
    std::string id;
    bool add; // false if the element already had it
};

struct Part {
    std::string name;            // in text/
    std::string text;
    std::vector<Run> runs;       // what text is made of, in order
    std::map<size_t, Anchor> anchors; // link targets, by position of their '<'
};

struct Flow {
    std::string text;
    bool inlined = false; // an SVG that embeds images: goes in place of the tag referencing it
    std::string path;     // otherwise, its file
    std::string mime;
};

struct Resource {
    std::string path; // empty if not something we export
    std::string mime;
    const char * data = NULL; // points into the file, unless owned is set
    size_t size = 0;
    std::string owned; // decoded data (fonts)
};

struct TocEntry {
    std::string label;
    int parent = -1;
    std::string href; // relative to text/
};

// Adds run r at position at of a file made of runs, splitting the run it falls in
void placeRun( std::vector<Run> & runs, size_t at, const Run & r ) {
    size_t start = 0;
    for ( size_t i = 0; i < runs.size(); i++ ) {
        if ( at <= start ) {
            runs.insert(runs.begin() + i, r);
            return;
        }
        if ( at < start + runs[i].length ) {
            u32 head = (u32)(at - start);
            Run rest = { runs[i].from + head, runs[i].length - head };
            runs[i].length = head;
            runs.insert(runs.begin() + i + 1, r);
            runs.insert(runs.begin() + i + 2, rest);
            return;
        }
        start += runs[i].length;
    }
    runs.push_back(r);
}

// Whether s[lt] starts a start tag (not an end tag, comment, declaration...)
inline bool isStartTag( const std::string & s, size_t lt ) {
    return lt + 1 < s.size() && s[lt] == '<' && isalpha((unsigned char)s[lt + 1]);
}

// Whether position at of s is within a tag: looking back, we meet a '<' before any '>'
bool withinTag( const std::string & s, size_t at ) {
    for ( size_t i = std::min(at, s.size()); i > 0; i-- ) {
        if ( s[i-1] == '>' )
            return false;
        if ( s[i-1] == '<' )
            return true;
    }
    return false;
}

// The aid in a fragment selector, such as 0 in P-//*[@aid='0']
std::string selectorAid( const std::string & selector ) {
    size_t k = selector.find("@aid=");
    if ( k == std::string::npos || k + 5 >= selector.size() )
        return std::string();
    char quote = selector[k + 5];
    if ( quote != '\'' && quote != '"' )
        return std::string();
    size_t end = selector.find(quote, k + 6);
    return end == std::string::npos ? std::string() : selector.substr(k + 6, end - k - 6);
}

// Position right after the start tag with this aid in s, or npos
size_t afterStartTag( const std::string & s, const std::string & aid ) {
    if ( aid.empty() )
        return std::string::npos;
    std::string value;
    for ( size_t lt = s.find('<'); lt != std::string::npos; lt = s.find('<', lt + 1) ) {
        if ( !isStartTag(s, lt) )
            continue;
        size_t gt = s.find('>', lt);
        if ( gt == std::string::npos )
            break;
        if ( getAttr(s.substr(lt, gt - lt + 1), "aid", value) && value == aid )
            return gt + 1;
    }
    return std::string::npos;
}

// Length of the element name of the tag at s[lt]
size_t tagNameLength( const std::string & s, size_t lt ) {
    size_t n = 1;
    while ( lt + n < s.size() && !isspace((unsigned char)s[lt + n]) && s[lt + n] != '>' && s[lt + n] != '/' )
        n++;
    return n - 1;
}

class Book {
public:
    bool load( const std::string & file, std::string & error );
    void exportFiles( KF8Container & container );

private:
    void readIndexes();
    bool rebuildFiles( std::string & error );
    void readFlows();
    void readResources();
    void readToc();
    void resolveLinks();

    bool find( u32 pos, size_t & part, size_t & at ) const;
    u32 fragmentPosition( u32 sequence, u32 offset ) const;
    std::string linkTo( u32 pos );
    std::string idFor( Part & part, size_t lt );
    std::string replaceEmbeds( const std::string & s ) const;
    std::string replaceFlows( const std::string & s, bool wholeTag ) const;

    std::string opf() const;
    std::string ncx() const;
    void writeNavPoints( std::string & out, int parent, int depth, int & playOrder ) const;

    Pdb m_pdb;
    Header m_header;
    std::string m_raw;
    std::vector<u32> m_fdst;
    std::vector<Skeleton> m_skeletons;
    std::vector<Fragment> m_fragments;
    std::map<u32, size_t> m_bySequence;
    std::vector<Part> m_parts;
    std::vector<Flow> m_flows;
    std::vector<Resource> m_resources;
    std::vector<TocEntry> m_toc;
    std::map< std::pair<u32, u32>, std::string > m_posLinks; // kindle:pos fid & off -> href
    unsigned m_idCount = 0;
};

bool Book::load( const std::string & file, std::string & error ) {
    if ( !m_pdb.parse(file) ) {
        error = "not a Mobipocket file";
        return false;
    }
    if ( !parseHeader(m_pdb.record(0), m_header, true) ) {
        error = "invalid MOBI header";
        return false;
    }
    if ( m_header.version != 8 ) {
        error = "not a KF8 file";
        return false;
    }
    if ( m_header.encryption != 0 ) {
        error = "DRM-protected";
        return false;
    }
    if ( !extractText(m_pdb, m_header, m_raw, error) )
        return false;

    // FDST: where each flow starts (flow 0 is the XHTML, the others CSS & SVG).
    // Without a usable one, everything is flow 0.
    if ( m_header.fdst != NONE ) {
        std::string fdst = m_pdb.record(m_header.fdst);
        if ( startsWith(fdst, 0, "FDST") ) {
            u32 n = be32(fdst, 8);
            for ( u32 k = 0; k < n && 12 + 8 * (size_t)k + 8 <= fdst.size(); k++ )
                m_fdst.push_back(be32(fdst, 12 + 8 * k));
        }
    }
    m_fdst.push_back((u32)m_raw.size());
    bool usable = m_fdst[0] == 0;
    for ( size_t k = 1; usable && k < m_fdst.size(); k++ )
        usable = m_fdst[k] >= m_fdst[k-1] && m_fdst[k] <= m_raw.size();
    if ( !usable ) {
        m_fdst.clear();
        m_fdst.push_back(0);
        m_fdst.push_back((u32)m_raw.size());
    }

    readIndexes();
    if ( !rebuildFiles(error) )
        return false;
    readFlows();
    readResources();
    readToc();
    resolveLinks();
    std::string().swap(m_raw);
    return true;
}

void Book::readIndexes() {
    std::vector<IndexEntry> entries;
    std::map<u32, std::string> strings;
    // Skeletons: tag 1 is their number of fragments, tag 6 their start & length
    if ( m_header.skel != NONE && readPdbIndex(m_pdb, m_header.skel, entries, strings) ) {
        for ( const IndexEntry & e : entries )
            m_skeletons.push_back({ e.tag(1, 0, 0), e.tag(6, 0, 0), e.tag(6, 1, 0) });
    }
    entries.clear();
    strings.clear();
    // Fragments: labelled with their insert position; tag 2 is their selector
    // (in the strings), tag 4 their number, tag 6 their offset & length
    if ( m_header.frag != NONE && readPdbIndex(m_pdb, m_header.frag, entries, strings) ) {
        for ( const IndexEntry & e : entries ) {
            Fragment f;
            f.insertAt = (u32)strtoul(e.label.c_str(), NULL, 10);
            std::map<u32, std::string>::const_iterator it = strings.find(e.tag(2));
            if ( it != strings.end() )
                f.aid = selectorAid(it->second);
            f.sequence = e.tag(4, 0, (u32)m_fragments.size());
            f.offset = e.tag(6, 0, 0);
            f.length = e.tag(6, 1, 0);
            m_bySequence.insert(std::make_pair(f.sequence, m_fragments.size()));
            m_fragments.push_back(f);
        }
    }
}

bool Book::rebuildFiles( std::string & error ) {
    const u32 flow0End = m_fdst[1];
    if ( m_skeletons.empty() ) {
        // No skeletons: flow 0 is a single file
        Part p;
        p.name = "0000.xhtml";
        p.text = m_raw.substr(0, flow0End);
        p.runs.push_back({ 0, flow0End });
        m_parts.push_back(p);
        return true;
    }
    size_t f = 0;
    for ( size_t k = 0; k < m_skeletons.size(); k++ ) {
        const Skeleton & s = m_skeletons[k];
        if ( (uint64_t)s.start + s.length > flow0End ) {
            error = "skeleton out of bounds";
            return false;
        }
        m_parts.push_back(Part());
        Part & p = m_parts.back();
        p.name = strFormat("%04u.xhtml", (unsigned)k);
        p.text = m_raw.substr(s.start, s.length);
        p.runs.push_back({ s.start, s.length });
        const u32 data = s.start + s.length; // the fragments' text follows the skeleton
        u32 next = data;
        std::map<std::string, size_t> placedIn; // bytes placed so far in an element, by aid
        for ( u32 n = 0; n < s.fragmentCount && f < m_fragments.size(); n++, f++ ) {
            Fragment & fr = m_fragments[f];
            // Its stored offset if it makes sense, else right after the previous one
            fr.from = (uint64_t)data + fr.offset + fr.length <= flow0End ? data + fr.offset : next;
            if ( (uint64_t)fr.from + fr.length > flow0End ) {
                error = "fragment out of bounds";
                return false;
            }
            next = fr.from + fr.length;
            size_t at = fr.insertAt >= s.start ? fr.insertAt - s.start : std::string::npos;
            if ( at > p.text.size() || withinTag(p.text, at) ) {
                // Some files give positions within a tag: then go by the element
                // the fragment belongs to, after what was placed in it already.
                size_t start = afterStartTag(p.text, fr.aid);
                if ( start != std::string::npos ) {
                    at = start + placedIn[fr.aid];
                    placedIn[fr.aid] += fr.length;
                } else if ( at > p.text.size() ) {
                    at = p.text.size();
                }
            }
            p.text.insert(at, m_raw, fr.from, fr.length);
            placeRun(p.runs, at, { fr.from, fr.length });
        }
    }
    return true;
}

void Book::readFlows() {
    m_flows.resize(m_fdst.size() - 1); // flow 0 has been turned into m_parts
    for ( size_t j = 1; j < m_flows.size(); j++ ) {
        Flow & f = m_flows[j];
        f.text = m_raw.substr(m_fdst[j], m_fdst[j+1] - m_fdst[j]);
        size_t svg = f.text.find("<svg");
        if ( svg != std::string::npos ) {
            f.text.erase(0, svg); // drop any XML declaration or doctype
            if ( f.text.find("<image") != std::string::npos ) {
                f.inlined = true; // its images could not be loaded from a separate file
            } else {
                f.path = strFormat("flows/%04u.svg", (unsigned)j);
                f.mime = "image/svg+xml";
            }
        } else {
            // A stylesheet, possibly wrapped in a CDATA section
            size_t open = f.text.find("<![CDATA[");
            if ( open != std::string::npos ) {
                size_t close = f.text.rfind("]]>");
                f.text = f.text.substr(open + 9, close != std::string::npos && close > open ? close - open - 9 : std::string::npos);
            }
            f.path = strFormat("flows/%04u.css", (unsigned)j);
            f.mime = "text/css";
        }
    }
}

void Book::readResources() {
    if ( m_header.firstResource == NONE )
        return;
    // kindle:embed:XXXX numbers them from 1, from the first resource record
    for ( size_t i = m_header.firstResource; i < m_pdb.count(); i++ ) {
        Resource r;
        r.data = m_pdb.ptr(i);
        r.size = m_pdb.size(i);
        const unsigned n = (unsigned)m_resources.size() + 1;
        const uint8_t * d = (const uint8_t *)r.data;
        const char * ext = NULL;
        if ( r.size >= 4 && memcmp(d, "FONT", 4) == 0 ) {
            // FONT record: uncompressed size, flags (1: zlib, 2: obfuscated),
            // data offset, obfuscation key length & offset
            std::string rec(r.data, r.size);
            u32 fullSize = be32(rec, 4);
            u32 flags = be32(rec, 8);
            u32 dataStart = be32(rec, 12);
            u32 keyLength = be32(rec, 16);
            u32 keyStart = be32(rec, 20);
            if ( dataStart < rec.size() ) {
                std::string font = rec.substr(dataStart);
                if ( (flags & 2) && keyLength > 0 && (uint64_t)keyStart + keyLength <= rec.size() ) {
                    // Its start is XORed with the key
                    for ( size_t k = 0; k < font.size() && k < 1040; k++ )
                        font[k] ^= rec[keyStart + k % keyLength];
                }
                bool ok = true;
                if ( flags & 1 ) {
                    std::string inflated(fullSize, '\0');
                    uLongf length = fullSize;
                    ok = fullSize > 0 && uncompress((Bytef *)&inflated[0], &length, (const Bytef *)font.data(), font.size()) == Z_OK;
                    inflated.resize(length);
                    font.swap(inflated);
                }
                if ( ok && font.size() >= 4 ) {
                    if ( font.compare(0, 4, std::string("\0\1\0\0", 4)) == 0 || font.compare(0, 4, "true") == 0 || font.compare(0, 4, "ttcf") == 0 ) {
                        ext = "ttf"; r.mime = "font/ttf";
                    } else if ( font.compare(0, 4, "OTTO") == 0 ) {
                        ext = "otf"; r.mime = "font/otf";
                    } else if ( font.compare(0, 4, "wOFF") == 0 ) {
                        ext = "woff"; r.mime = "font/woff";
                    }
                    if ( ext )
                        r.owned.swap(font);
                }
            }
        } else if ( r.size >= 3 && d[0] == 0xFF && d[1] == 0xD8 && d[2] == 0xFF ) {
            ext = "jpg"; r.mime = "image/jpeg";
        } else if ( r.size >= 4 && memcmp(d, "\x89PNG", 4) == 0 ) {
            ext = "png"; r.mime = "image/png";
        } else if ( r.size >= 4 && memcmp(d, "GIF8", 4) == 0 ) {
            ext = "gif"; r.mime = "image/gif";
        } else if ( r.size >= 2 && memcmp(d, "BM", 2) == 0 ) {
            ext = "bmp"; r.mime = "image/bmp";
        }
        if ( ext )
            r.path = strFormat("resources/%05u.", n) + ext;
        m_resources.push_back(r);
    }
}

// Finds which file flow 0 position pos ended up in, and where
bool Book::find( u32 pos, size_t & part, size_t & at ) const {
    for ( size_t k = 0; k < m_parts.size(); k++ ) {
        size_t start = 0;
        for ( const Run & r : m_parts[k].runs ) {
            if ( pos >= r.from && pos - r.from < r.length ) {
                part = k;
                at = start + (pos - r.from);
                return true;
            }
            start += r.length;
        }
    }
    return false;
}

// The flow 0 position of offset bytes into fragment number sequence, or NONE
u32 Book::fragmentPosition( u32 sequence, u32 offset ) const {
    std::map<u32, size_t>::const_iterator it = m_bySequence.find(sequence);
    if ( it == m_bySequence.end() )
        return NONE;
    const Fragment & f = m_fragments[it->second];
    if ( f.from == NONE )
        return NONE;
    return offset < f.length ? f.from + offset : f.from;
}

// The id of the element whose start tag is at part.text[lt], giving it one if needed
std::string Book::idFor( Part & part, size_t lt ) {
    std::map<size_t, Anchor>::const_iterator it = part.anchors.find(lt);
    if ( it != part.anchors.end() )
        return it->second.id;
    size_t gt = part.text.find('>', lt);
    if ( gt == std::string::npos )
        return std::string();
    std::string tag = part.text.substr(lt, gt - lt + 1);
    std::string name = tag.substr(1, tagNameLength(part.text, lt));
    if ( equalsIgnoreCase(name.c_str(), "body", 5) || equalsIgnoreCase(name.c_str(), "html", 5) )
        return std::string(); // the top of the file
    Anchor a;
    a.add = !getAttr(tag, "id", a.id);
    if ( a.add )
        a.id = strFormat("kf8-%u", ++m_idCount);
    part.anchors[lt] = a;
    return a.id;
}

// A link (relative to text/) to the element at flow 0 position pos: the
// first one starting there or after it, in the file it ended up in.
std::string Book::linkTo( u32 pos ) {
    size_t k, at;
    if ( pos == NONE || !find(pos, k, at) )
        return m_parts.empty() ? std::string() : m_parts[0].name;
    Part & p = m_parts[k];
    size_t lt = p.text.find('<', at);
    while ( lt != std::string::npos && !isStartTag(p.text, lt) )
        lt = p.text.find('<', lt + 1);
    std::string id = lt != std::string::npos ? idFor(p, lt) : std::string();
    return id.empty() ? p.name : p.name + "#" + id;
}

void Book::readToc() {
    if ( m_header.ncx == NONE )
        return;
    std::vector<IndexEntry> entries;
    std::map<u32, std::string> strings;
    if ( !readPdbIndex(m_pdb, m_header.ncx, entries, strings) )
        return;
    // Tag 3: label (in the strings), tag 21: parent, tag 6: target as a
    // fragment & offset, or else tag 1: target as a flow 0 position
    for ( size_t i = 0; i < entries.size(); i++ ) {
        const IndexEntry & e = entries[i];
        TocEntry t;
        std::map<u32, std::string>::const_iterator it = strings.find(e.tag(3));
        if ( it != strings.end() )
            t.label = it->second;
        u32 parent = e.tag(21);
        t.parent = parent != NONE && parent < i ? (int)parent : -1; // backward only: no loops
        u32 pos = NONE;
        if ( e.tag(6, 0) != NONE && e.tag(6, 1) != NONE )
            pos = fragmentPosition(e.tag(6, 0), e.tag(6, 1));
        if ( pos == NONE )
            pos = e.tag(1);
        t.href = linkTo(pos);
        m_toc.push_back(t);
    }
}

// kindle:embed:XXXX -> ../resources/NNNNN.ext
std::string Book::replaceEmbeds( const std::string & s ) const {
    return replaceRefs(s, "kindle:embed:", [this]( const Ref & r, std::string & out ) {
        if ( r.a < 1 || r.a > m_resources.size() || m_resources[r.a - 1].path.empty() )
            return false;
        out += "../" + m_resources[r.a - 1].path;
        return true;
    });
}

// kindle:flow:XXXX -> ../flows/NNNN.ext. With wholeTag, s is a tag, which an
// inlined flow replaces altogether.
std::string Book::replaceFlows( const std::string & s, bool wholeTag ) const {
    const Flow * replacement = NULL;
    std::string out = replaceRefs(s, "kindle:flow:", [&]( const Ref & r, std::string & res ) {
        if ( r.a < 1 || r.a >= m_flows.size() )
            return false;
        const Flow & f = m_flows[r.a];
        if ( f.inlined ) {
            if ( wholeTag )
                replacement = &f;
            return false;
        }
        res += "../" + f.path;
        return true;
    });
    return replacement ? replacement->text : out;
}

void Book::resolveLinks() {
    // 1. Every kindle:pos link target, while the files are still as rebuilt
    //    (positions in them are what find() gives)
    for ( size_t k = 0; k < m_parts.size(); k++ ) {
        replaceRefs(m_parts[k].text, "kindle:pos:fid:", [this]( const Ref & r, std::string & ) {
            std::pair<u32, u32> key(r.a, r.b);
            if ( m_posLinks.find(key) == m_posLinks.end() )
                m_posLinks[key] = linkTo(fragmentPosition(r.a, r.b));
            return false;
        });
    }
    // 2. Give their ids to the targets that need one, from the end of each file
    for ( Part & p : m_parts ) {
        for ( std::map<size_t, Anchor>::reverse_iterator it = p.anchors.rbegin(); it != p.anchors.rend(); ++it ) {
            if ( it->second.add )
                p.text.insert(it->first + 1 + tagNameLength(p.text, it->first), " id=\"" + it->second.id + "\"");
        }
    }
    // 3. Rewrite the references
    for ( size_t j = 1; j < m_flows.size(); j++ )
        m_flows[j].text = replaceFlows(replaceEmbeds(m_flows[j].text), false);
    for ( Part & p : m_parts ) {
        p.text = replaceRefs(p.text, "kindle:pos:fid:", [this]( const Ref & r, std::string & out ) {
            out += m_posLinks[std::make_pair(r.a, r.b)];
            return true;
        });
        p.text = replaceEmbeds(p.text);
        // Flows are referenced from tags (<link href>, <img src>), one at a time
        if ( p.text.find("kindle:flow:") != std::string::npos ) {
            std::string out;
            size_t done = 0;
            for ( size_t lt = p.text.find('<'); lt != std::string::npos; lt = p.text.find('<', done) ) {
                size_t gt = p.text.find('>', lt);
                if ( gt == std::string::npos )
                    break;
                out.append(p.text, done, lt - done);
                out += replaceFlows(p.text.substr(lt, gt - lt + 1), true);
                done = gt + 1;
            }
            out.append(p.text, done, std::string::npos);
            p.text.swap(out);
        }
    }
}

std::string Book::opf() const {
    const Header & h = m_header;
    std::string title = h.exthString(503);
    if ( title.empty() )
        title = h.fullName;
    std::string identifier = h.exthString(104);
    if ( identifier.empty() )
        identifier = h.exthString(113);
    if ( identifier.empty() )
        identifier = strFormat("urn:kf8:%u", h.uniqueId);
    std::string language = h.exthString(524);
    if ( language.empty() )
        language = "und";
    // EXTH 201: the cover, as a resource number (from 0)
    std::string coverId;
    std::string cover = h.exthString(201);
    if ( cover.size() == 4 ) {
        u32 idx = be32(cover, 0);
        if ( idx < m_resources.size() && m_resources[idx].mime.compare(0, 6, "image/") == 0 )
            coverId = strFormat("r%05u", idx + 1);
    }

    std::string o;
    o += "<?xml version=\"1.0\" encoding=\"UTF-8\"?>\n";
    o += "<package xmlns=\"http://www.idpf.org/2007/opf\" version=\"2.0\" unique-identifier=\"uid\">\n";
    o += "<metadata xmlns:dc=\"http://purl.org/dc/elements/1.1/\" xmlns:opf=\"http://www.idpf.org/2007/opf\">\n";
    o += "<dc:title>" + xmlEscape(title) + "</dc:title>\n";
    o += "<dc:identifier id=\"uid\">" + xmlEscape(identifier) + "</dc:identifier>\n";
    o += "<dc:language>" + xmlEscape(language) + "</dc:language>\n";
    std::multimap<u32, std::string>::const_iterator it;
    for ( it = h.exth.lower_bound(100); it != h.exth.upper_bound(100); ++it )
        o += "<dc:creator>" + xmlEscape(it->second) + "</dc:creator>\n";
    for ( it = h.exth.lower_bound(105); it != h.exth.upper_bound(105); ++it )
        o += "<dc:subject>" + xmlEscape(it->second) + "</dc:subject>\n";
    if ( !h.exthString(101).empty() )
        o += "<dc:publisher>" + xmlEscape(h.exthString(101)) + "</dc:publisher>\n";
    if ( !h.exthString(103).empty() )
        o += "<dc:description>" + xmlEscape(h.exthString(103)) + "</dc:description>\n";
    if ( !h.exthString(106).empty() )
        o += "<dc:date>" + xmlEscape(h.exthString(106)) + "</dc:date>\n";
    if ( !coverId.empty() )
        o += "<meta name=\"cover\" content=\"" + coverId + "\"/>\n";
    o += "</metadata>\n<manifest>\n";
    for ( size_t k = 0; k < m_parts.size(); k++ )
        o += "<item id=\"" + strFormat("t%04u", (unsigned)k) + "\" href=\"text/" + m_parts[k].name + "\" media-type=\"application/xhtml+xml\"/>\n";
    for ( size_t j = 1; j < m_flows.size(); j++ ) {
        if ( !m_flows[j].path.empty() )
            o += "<item id=\"" + strFormat("f%04u", (unsigned)j) + "\" href=\"" + m_flows[j].path + "\" media-type=\"" + m_flows[j].mime + "\"/>\n";
    }
    for ( size_t i = 0; i < m_resources.size(); i++ ) {
        if ( !m_resources[i].path.empty() )
            o += "<item id=\"" + strFormat("r%05u", (unsigned)i + 1) + "\" href=\"" + m_resources[i].path + "\" media-type=\"" + m_resources[i].mime + "\"/>\n";
    }
    if ( !m_toc.empty() )
        o += "<item id=\"ncx\" href=\"toc.ncx\" media-type=\"application/x-dtbncx+xml\"/>\n";
    o += "</manifest>\n";
    o += m_toc.empty() ? "<spine>\n" : "<spine toc=\"ncx\">\n";
    for ( size_t k = 0; k < m_parts.size(); k++ )
        o += "<itemref idref=\"" + strFormat("t%04u", (unsigned)k) + "\"/>\n";
    o += "</spine>\n</package>\n";
    return o;
}

void Book::writeNavPoints( std::string & out, int parent, int depth, int & playOrder ) const {
    if ( depth > 16 )
        return;
    for ( size_t i = 0; i < m_toc.size(); i++ ) {
        if ( m_toc[i].parent != parent )
            continue;
        playOrder++;
        out += strFormat("<navPoint id=\"n%u\"", (unsigned)playOrder) + strFormat(" playOrder=\"%u\">", (unsigned)playOrder);
        out += "<navLabel><text>" + xmlEscape(m_toc[i].label) + "</text></navLabel>";
        out += "<content src=\"text/" + xmlEscape(m_toc[i].href) + "\"/>\n";
        writeNavPoints(out, (int)i, depth + 1, playOrder);
        out += "</navPoint>\n";
    }
}

std::string Book::ncx() const {
    std::string o;
    o += "<?xml version=\"1.0\" encoding=\"UTF-8\"?>\n";
    o += "<ncx xmlns=\"http://www.daisy.org/z3986/2005/ncx/\" version=\"2005-1\">\n";
    o += "<head></head>\n<docTitle><text>" + xmlEscape(m_header.fullName) + "</text></docTitle>\n<navMap>\n";
    int playOrder = 0;
    writeNavPoints(o, -1, 0, playOrder);
    o += "</navMap>\n</ncx>\n";
    return o;
}

// ---------------------------------------------------------------------------
// Hands over everything the EPUB importer needs, as the files of an EPUB

void Book::exportFiles( KF8Container & container ) {
    std::string tmp( "<?xml version=\"1.0\" encoding=\"UTF-8\"?>\n"
        "<container version=\"1.0\" xmlns=\"urn:oasis:names:tc:opendocument:xmlns:container\">\n"
        "<rootfiles><rootfile full-path=\"content.opf\" media-type=\"application/oebps-package+xml\"/></rootfiles>\n"
        "</container>\n" );
    container.add("META-INF/container.xml", tmp);
    tmp = opf();
    container.add("content.opf", tmp);
    if ( !m_toc.empty() ) {
        tmp = ncx();
        container.add("toc.ncx", tmp);
    }
    for ( Part & p : m_parts )
        container.add("text/" + p.name, p.text);
    for ( Flow & f : m_flows ) {
        if ( !f.path.empty() )
            container.add(f.path, f.text);
    }
    for ( Resource & r : m_resources ) {
        if ( r.path.empty() )
            continue;
        if ( !r.owned.empty() )
            container.add(r.path, r.owned);
        else
            container.add(r.path, r.data, r.size);
    }
}

} // anonymous namespace

} // namespace kf8

bool DetectKF8Format( LVStreamRef stream ) {
    if ( stream.isNull() )
        return false;
    bool res = false;
    // PDB header, and the offset of record 0 (the first entry of the record list)
    std::string head(86, '\0');
    lvsize_t bytesRead = 0;
    stream->SetPos(0);
    if ( stream->Read(&head[0], head.size(), &bytesRead) == LVERR_OK && bytesRead == head.size()
            && mobi::startsWith(head, 60, "BOOKMOBI") ) {
        // Record 0's PalmDOC & MOBI headers
        lvpos_t offset = mobi::be32(head, 78);
        std::string r0(0x110, '\0');
        if ( offset >= head.size() && stream->SetPos(offset) == offset
                && stream->Read(&r0[0], r0.size(), &bytesRead) == LVERR_OK ) {
            r0.resize((size_t)bytesRead);
            kf8::Header h;
            res = kf8::parseHeader(r0, h, false) && h.version == 8 && h.encryption == 0
                && (h.compression == kf8::COMPRESSION_NONE || h.compression == kf8::COMPRESSION_PALMDOC
                    || h.compression == kf8::COMPRESSION_HUFFCDIC);
        }
    }
    stream->SetPos(0);
    return res;
}

LVContainerRef ConvertKF8ToContainer( LVStreamRef stream ) {
    kf8::KF8Container * container = new kf8::KF8Container();
    LVContainerRef res( container );
    res->SetName(stream->GetName());
    std::string & source = container->source();
    lvsize_t size = stream->GetSize();
    source.resize((size_t)size);
    lvsize_t total = 0;
    stream->SetPos(0);
    while ( total < size ) {
        lvsize_t bytesRead = 0;
        if ( stream->Read(&source[(size_t)total], size - total, &bytesRead) != LVERR_OK || bytesRead == 0 )
            break;
        total += bytesRead;
    }
    stream->SetPos(0);
    if ( total != size ) {
        CRLog::error("KF8: could not read the file");
        return LVContainerRef();
    }
    std::string error;
    kf8::Book book;
    if ( !book.load(source, error) ) {
        CRLog::error("KF8: conversion failed: %s", error.c_str());
        return LVContainerRef();
    }
    book.exportFiles(*container);
    CRLog::info("KF8: converted to %d files", container->GetObjectCount());
    return res;
}
