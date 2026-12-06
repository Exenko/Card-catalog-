#!/usr/bin/env bash
# Prove the whole image pipeline needs no network: run auto-crop, the staging
# store behind the manual crop editor, and OCR inside a network namespace that
# has no interfaces at all. If any part of it phoned home, this would fail.
#
#   sudo ./tools/check_offline.sh path/to/a-card-photo.jpg
set -euo pipefail
cd "$(dirname "$0")/.."
IMG="${1:-}"
if [ -z "$IMG" ] || [ ! -f "$IMG" ]; then
  echo "usage: $0 <card-photo>" >&2; exit 2
fi
PY=".venv/bin/python"; [ -x "$PY" ] || PY="python3"
unshare -n -- "$PY" -c "
import socket, sys
try:
    socket.create_connection(('1.1.1.1', 443), timeout=3)
    print('FAIL: namespace still has network; test is invalid'); sys.exit(1)
except OSError:
    pass

import os, tempfile
os.environ.setdefault('CARDCATALOG_DATA', tempfile.mkdtemp())
from app import images, ocr, staging
raw = open('$IMG','rb').read()
img, cropped = images.prepare(raw, auto_crop=True)
if img is None:
    print('FAIL: could not read that image'); sys.exit(1)
r = ocr.read_card(images.encode_jpeg(img))
print('PASS: auto-crop and OCR both completed with no network.')
print('  auto-cropped :', 'yes, to %dx%d' % img.size if cropped else 'no card outline found, kept whole')
print('  name         :', r['name'] or '(none found)')
print('  handle       :', r['handle'] or '(none found)')
print('  links        :', ', '.join(l['url'] for l in r['links']) or '(none found)')

# The manual crop editor's round trip: stage the original, re-cut it at
# corners a person could have dragged, rotate it, then throw it away.
st = staging.stage(raw, auto_crop=True)
if st is None:
    print('FAIL: staging rejected the image'); sys.exit(1)
staging.set_crop(st['token'], [[.10,.12],[.88,.10],[.90,.86],[.12,.88]], 90)
out, was_cropped = staging.render(st['token'])
if out is None or not was_cropped:
    print('FAIL: re-cut at hand-placed corners produced nothing'); sys.exit(1)
staging.discard(st['token'])
print('  manual crop  : %dx%d, re-cut from the original offline' % out.size)
"
