#!/usr/bin/env python3
"""Check the books made by make_mobi_samples.py with independent readers.

Each book is opened with calibre (ebook-convert), KindleUnpack and libmobi
(mobitool -e). The check fails if any of them reports an error or a warning,
or if they don't all find the same text and the same table of contents.

Usage: check_mobi_samples.py [--keep DIR] [--compare DIR]

  --keep DIR     write the books, the readers' output, and the text and TOC
                 each reader found (<reader>/<book>.txt and .toc) to DIR
  --compare DIR  also compare with the text and TOC another reader found,
                 given as <book>.txt and <book>.toc files in DIR (same format)

The readers are found on PATH (ebook-convert, mobitool, and kindleunpack, or
kindleunpack.py run with python3).
"""
import argparse
import glob
import html
import os
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
BOOKS = ['mobi-control.mobi', 'mobi-huffcdic.mobi', 'kf8-textlength.azw3',
         'kf8-structure.azw3', 'kf8-insertpos.azw3']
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


def epub_contents(path):
    """Words of the spine documents, in order, and the TOC of an EPUB."""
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
    return text, toc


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
    text, toc = epub_contents(epub)
    # calibre makes up a one-entry TOC for books without one
    if toc == [(1, 'Start')]:
        toc = []
    return (text, toc), []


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
    return (text, toc), []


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
    text, toc = contents
    with open(path + '.txt', 'w') as f:
        f.write(' '.join(text) + '\n')
    with open(path + '.toc', 'w') as f:
        f.writelines(f'{d}\t{t}\n' for d, t in toc)


def load(path):
    with open(path + '.txt') as f:
        text = f.read().split()
    with open(path + '.toc') as f:
        toc = [(int(d), t) for d, t in (l.rstrip('\n').split('\t', 1) for l in f if l.strip())]
    return text, toc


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
    return ok


def main():
    ap = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    ap.add_argument('--keep', metavar='DIR')
    ap.add_argument('--compare', metavar='DIR')
    args = ap.parse_args()

    work = args.keep or tempfile.mkdtemp(prefix='mobi-samples-')
    os.makedirs(work, exist_ok=True)
    books = os.path.join(work, 'books')
    subprocess.run([sys.executable, '-I', os.path.join(HERE, 'make_mobi_samples.py'), books],
                   check=True, stdout=subprocess.DEVNULL)

    failed = False
    agreed = {}
    for name in BOOKS:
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
            text, toc = next(iter(results.values()))
            agreed[name] = (text, toc)
            print(f'  same text ({len(text)} words) and TOC ({len(toc)} entries) in: '
                  + ', '.join(results))

    if not args.keep:
        shutil.rmtree(work)
    print('FAILED' if failed else 'OK')
    return 1 if failed else 0


if __name__ == '__main__':
    sys.exit(main())
