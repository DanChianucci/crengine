#ifndef KF8FMT_H
#define KF8FMT_H

#include "lvstream.h"

/// Returns true for a DRM-free, KF8-only Mobipocket file (as produced by calibre's AZW3 output).
/// Hybrid MOBI 6 + KF8 files are left to the PDB importer, which renders their MOBI 6 part.
bool DetectKF8Format( LVStreamRef stream );

/// Converts a KF8 book into an in-memory EPUB container (the files an EPUB zip would
/// hold, without zipping them), to be handed to ImportEpubContainer().
/// Returns a null ref on failure.
LVContainerRef ConvertKF8ToContainer( LVStreamRef stream );

#endif // KF8FMT_H
