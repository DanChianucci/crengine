#!/usr/bin/env python3
"""Check the books made by make_mobi_samples.py with independent readers.

Each book is opened with calibre (ebook-convert), KindleUnpack and libmobi
(mobitool -e). The check fails if any of them reports an error or a warning,
or if they don't all find the same text, the same table of contents, and the
same stylesheets, SVG images, images and fonts. calibre rewrites stylesheets,
so its stylesheets aren't compared. calibre leaves out the images and fonts
that the book doesn't use, and KindleUnpack the thumbnail, so theirs need only
be among the others'.

Usage: check_mobi_samples.py [--keep DIR] [--compare DIR] [BOOK...]

  --keep DIR     write the books, the readers' output, and the text, TOC and
                 resources each reader found (<reader>/<book>.txt and .toc,
                 and the files in <reader>/<book>.res/) to DIR
  --compare DIR  also compare with what another reader found, given in DIR
                 in the same format (<book>.txt, <book>.toc, <book>.res/)
  BOOK           only check these books (by default, all of them)

The readers are found on PATH (ebook-convert, mobitool, and kindleunpack, or
kindleunpack.py run with python3).
"""
import argparse
import glob
import hashlib
import html
import os
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
BOOKS = ['mobi-control.mobi', 'mobi-trailing-entry.mobi', 'mobi-indx-bytelength.mobi',
         'mobi-huffcdic.mobi', 'kf8-textlength.azw3', 'kf8-structure.azw3',
         'kf8-insertpos.azw3']
# kf8-insertpos is kf8-structure with its fragment insert positions inside a
# tag: re-anchored, its contents are those of kf8-structure. KindleUnpack and
# libmobi don't re-anchor them (they leave the end of the tag in the text), so
# only calibre's reading of it is checked.
SAME_AS = {'kf8-insertpos.azw3': 'kf8-structure.azw3'}
NO_REANCHOR = {'kindleunpack', 'mobitool'}


def words(markup):
    """The words of an HTML body, without tags."""
    body = re.search(r'<body[^>]*>(.*)</body>', markup, re.S | re.I)
    text = re.sub(r'<[^>]+>', ' ', body.group(1) if body else markup)
    return html.unescape(text).split()


def ncx_toc(ncx):
    """(depth, title) of each navPoint of an NCX."""
    toc, depth = [], 0
    for m in re.finditer(r'<(/?)navPoint\b|<text>([^<]*)</text>', ncx):
        if m.group(1) == '/':
            depth -= 1
        elif m.group(2) is None:
            depth += 1
        elif depth:
            toc.append((depth, html.unescape(m.group(2)).strip()))
    return toc


RESOURCE_KINDS = {'.css': 'stylesheet', '.svg': 'SVG image', '.png': 'image', '.jpg': 'image',
                  '.jpeg': 'image', '.gif': 'image', '.bmp': 'image', '.webp': 'image',
                  '.ttf': 'font', '.otf': 'font', '.woff': 'font', '.woff2': 'font'}


def normalized(kind, data):
    """What is compared of a resource: the bytes of images and fonts; for
    stylesheets and SVG images, their text, with the references to other
    files (named differently by each reader) and the formatting left out."""
    if kind not in ('stylesheet', 'SVG image'):
        return data
    text = data.decode('utf-8', 'replace')
    text = re.sub(r'<\?xml[^>]*\?>|<!\[CDATA\[|\]\]>', '', text)
    text = re.sub(r'url\([^)]*\)', 'url()', text)
    text = re.sub(r'((?:xlink:)?href)="[^"]*"', r'\1=""', text)
    text = re.sub(r'>\s+<', '><', text)
    return ' '.join(text.split()).encode()


def resource_set(files):
    """{kind: sorted list of the distinct normalized resources} of (name, data) pairs."""
    res = {}
    for name, data in files:
        kind = RESOURCE_KINDS.get(os.path.splitext(name)[1].lower())
        if kind:
            res.setdefault(kind, set()).add(normalized(kind, data))
    return {kind: sorted(v) for kind, v in res.items()}


def deobfuscated(data, algorithm, opf):
    """A font obfuscated as the EPUB's META-INF/encryption.xml says (calibre and
    KindleUnpack do it): with the book's unique identifier (IDPF), or with its
    urn:uuid identifier (Adobe)."""
    if algorithm == 'http://www.idpf.org/2008/embedding':
        uid_id = re.search(r'unique-identifier="([^"]+)"', opf).group(1)
        uid = re.search(r'<dc:identifier[^>]*id="%s"[^>]*>([^<]*)<' % re.escape(uid_id), opf).group(1)
        key, length = hashlib.sha1(''.join(html.unescape(uid).split()).encode()).digest(), 1040
    elif algorithm == 'http://ns.adobe.com/pdf/enc#RC':
        uuid = re.search(r'<dc:identifier[^>]*>\s*urn:uuid:([0-9a-fA-F-]+)\s*<', opf).group(1)
        key, length = bytes.fromhex(uuid.replace('-', '')), 1024
    else:
        return data
    head = bytes(b ^ key[i % len(key)] for i, b in enumerate(data[:length]))
    return head + data[length:]


def epub_contents(path):
    """Words of the spine documents, in order, the TOC, and the resources
    (as (name, data) pairs) of an EPUB."""
    z = zipfile.ZipFile(path)
    container = z.read('META-INF/container.xml').decode()
    opf_path = re.search(r'full-path="([^"]+)"', container).group(1)
    opf = z.read(opf_path).decode()
    base = os.path.dirname(opf_path)
    items = {}
    for m in re.finditer(r'<item\b[^>]*>', opf):
        attrs = dict(re.findall(r'([\w-]+)="([^"]*)"', m.group(0)))
        items[attrs.get('id')] = attrs
    text = []
    for idref in re.findall(r'<itemref\b[^>]*idref="([^"]+)"', opf):
        href = html.unescape(items[idref]['href'])
        doc = z.read(os.path.normpath(os.path.join(base, href))).decode('utf-8')
        if re.search(r'<meta name="calibre:cover" content="true"', doc):
            continue  # the cover page calibre adds
        text += words(doc)
    ncx = [n for n in z.namelist() if n.endswith('.ncx')]
    toc = ncx_toc(z.read(ncx[0]).decode('utf-8')) if ncx else []
    obfuscated = {}
    if 'META-INF/encryption.xml' in z.namelist():
        enc = z.read('META-INF/encryption.xml').decode()
        for m in re.finditer(r'Algorithm="([^"]+)".*?URI="([^"]+)"', enc, re.S):
            obfuscated[html.unescape(m.group(2))] = m.group(1)
    files = []
    for attrs in items.values():
        href = html.unescape(attrs.get('href', ''))
        if os.path.splitext(href)[1].lower() in RESOURCE_KINDS:
            path = os.path.normpath(os.path.join(base, href))
            data = z.read(path)
            if path in obfuscated:
                data = deobfuscated(data, obfuscated[path], opf)
            files.append((os.path.basename(href), data))
    return text, toc, files


def run(cmd, log):
    with open(log, 'w') as f:
        p = subprocess.run(cmd, stdout=f, stderr=subprocess.STDOUT)
    with open(log, errors='replace') as f:
        out = f.read()
    return p.returncode, out


def kindleunpack_cmd():
    if shutil.which('kindleunpack'):
        return ['kindleunpack']
    if shutil.which('kindleunpack.py'):
        return [sys.executable, '-I', shutil.which('kindleunpack.py')]
    sys.exit('kindleunpack not found on PATH')


def read_calibre(book, out):
    epub = os.path.join(out, 'book.epub')
    code, log = run(['ebook-convert', book, epub, '--no-default-epub-cover'],
                    os.path.join(out, 'log'))
    problems = [l for l in log.splitlines() if re.search(r'\b(error|warning|traceback)\b', l, re.I)]
    if code:
        problems.append(f'exit status {code}')
    if problems:
        return None, problems
    text, toc, files = epub_contents(epub)
    # calibre makes up a one-entry TOC for books without one
    if toc == [(1, 'Start')]:
        toc = []
    return (text, toc, files), []


def read_kindleunpack(book, out):
    code, log = run(kindleunpack_cmd() + [book, out], os.path.join(out, 'log'))
    problems = [l for l in log.splitlines()
                if re.search(r'^(warning|error)|traceback', l, re.I)]
    if code:
        problems.append(f'exit status {code}')
    if problems:
        return None, problems
    epubs = glob.glob(os.path.join(out, 'mobi8', '*.epub'))
    if epubs:
        return epub_contents(epubs[0]), []
    with open(os.path.join(out, 'mobi7', 'book.html'), encoding='utf-8', errors='replace') as f:
        text = words(f.read())
    with open(os.path.join(out, 'mobi7', 'toc.ncx'), encoding='utf-8') as f:
        toc = ncx_toc(f.read())
    return (text, toc, []), []


def read_mobitool(book, out):
    code, log = run(['mobitool', '-e', '-o', out, book], os.path.join(out, 'log'))
    problems = [l for l in log.splitlines() if re.search(r'fail|error|warning', l, re.I)]
    if code:
        problems.append(f'exit status {code}')
    if problems:
        return None, problems
    return epub_contents(glob.glob(os.path.join(out, '*.epub'))[0]), []


READERS = {'calibre': read_calibre, 'kindleunpack': read_kindleunpack, 'mobitool': read_mobitool}


def save(path, contents):
    text, toc, files = contents
    with open(path + '.txt', 'w') as f:
        f.write(' '.join(text) + '\n')
    with open(path + '.toc', 'w') as f:
        f.writelines(f'{d}\t{t}\n' for d, t in toc)
    shutil.rmtree(path + '.res', ignore_errors=True)
    os.makedirs(path + '.res')
    for name, data in files:
        with open(os.path.join(path + '.res', name), 'wb') as f:
            f.write(data)


def load(path):
    with open(path + '.txt') as f:
        text = f.read().split()
    with open(path + '.toc') as f:
        toc = [(int(d), t) for d, t in (l.rstrip('\n').split('\t', 1) for l in f if l.strip())]
    files = []
    if os.path.isdir(path + '.res'):
        for name in sorted(os.listdir(path + '.res')):
            with open(os.path.join(path + '.res', name), 'rb') as f:
                files.append((name, f.read()))
    return text, toc, files


def first_difference(a, b):
    for i, (x, y) in enumerate(zip(a, b)):
        if x != y:
            return i
    return min(len(a), len(b))


def compare(book, results):
    names = list(results)
    ref = names[0]
    ok = True
    for other in names[1:]:
        for what, i in (('text', 0), ('TOC', 1)):
            a, b = results[ref][i], results[other][i]
            if a != b:
                ok = False
                n = first_difference(a, b)
                print(f'  {what} differs between {ref} and {other} at item {n}:\n'
                      f'    {ref}: {a[max(0, n - 3):n + 5]}\n'
                      f'    {other}: {b[max(0, n - 3):n + 5]}')
    resources = {name: resource_set(r[2]) for name, r in results.items()}
    for kind in sorted({k for r in resources.values() for k in r}):
        # calibre rewrites stylesheets. It leaves out the images and fonts
        # that the book doesn't use, and KindleUnpack the thumbnail: only
        # check that they have no others.
        partial = {'calibre'} if kind == 'stylesheet' else {'calibre', 'kindleunpack'}
        exact = [n for n in names if n not in partial] or [names[0]]
        ref = resources[exact[0]].get(kind, [])
        for other in exact[1:]:
            b = resources[other].get(kind, [])
            if ref != b:
                ok = False
                print(f'  {kind}s differ between {exact[0]} and {other}: '
                      f'{len(ref)} and {len(b)}, {len(set(ref) & set(b))} the same')
        for other in [n for n in names if n in partial and n not in exact]:
            if kind == 'stylesheet':
                continue
            extra = set(resources[other].get(kind, [])) - set(ref)
            if extra:
                ok = False
                print(f'  {other} has {len(extra)} {kind}(s) that {exact[0]} doesn\'t')
    return ok


def reference(results):
    """The result to keep of those that agree: one with all the resources."""
    return next((r for n, r in results.items() if n not in ('calibre', 'kindleunpack')),
                next(iter(results.values())))


def summary(results):
    """What the readers agreed on."""
    text, toc, files = reference(results)
    counts = {k: len(v) for k, v in resource_set(files).items()}
    res = ', '.join(f'{n} {k}{"s" if n > 1 else ""}' for k, n in sorted(counts.items()))
    return (f'same text ({len(text)} words), TOC ({len(toc)} entries)'
            + (f' and resources ({res})' if res else '') + ' in: ' + ', '.join(results))


def main():
    ap = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    ap.add_argument('--keep', metavar='DIR')
    ap.add_argument('--compare', metavar='DIR')
    ap.add_argument('books', nargs='*', metavar='BOOK')
    args = ap.parse_args()

    work = args.keep or tempfile.mkdtemp(prefix='mobi-samples-')
    os.makedirs(work, exist_ok=True)
    books = os.path.join(work, 'books')
    subprocess.run([sys.executable, '-I', os.path.join(HERE, 'make_mobi_samples.py'), books],
                   check=True, stdout=subprocess.DEVNULL)

    failed = False
    agreed = {}
    for name in args.books or BOOKS:
        results = {}
        print(name)
        if name in SAME_AS and SAME_AS[name] in agreed:
            results[SAME_AS[name]] = agreed[SAME_AS[name]]
        for reader, read in READERS.items():
            out = os.path.join(work, reader, name)
            shutil.rmtree(out, ignore_errors=True)
            os.makedirs(out)
            contents, problems = read(os.path.join(books, name), out)
            if problems:
                failed = True
                print(f'  {reader}: ' + '\n    '.join(['FAILED'] + problems[:5]))
                continue
            save(os.path.join(work, reader, name), contents)
            if name in SAME_AS and reader in NO_REANCHOR:
                continue
            results[reader] = contents
        if args.compare:
            results['compared'] = load(os.path.join(args.compare, name))
        if len(results) > 1 and not compare(name, results):
            failed = True
        elif len(results) > 1:
            agreed[name] = reference(results)
            print('  ' + summary(results))

    if not args.keep:
        shutil.rmtree(work)
    print('FAILED' if failed else 'OK')
    return 1 if failed else 0


if __name__ == '__main__':
    sys.exit(main())
