#!/usr/bin/env python3
"""Example stage 2: emit a result file and report page progress.

Progress lines are what the scheduler samples to estimate a running job, so the
pattern `page (\\d+)/\\d+` in types.example.json matches this output.
"""
import pathlib
import sys
import time

source, target = pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[2])
target.parent.mkdir(parents=True, exist_ok=True)
total = 5

for page in range(1, total + 1):
    time.sleep(0.3)
    print(f"page {page}/{total}", flush=True)

if target.suffix.lower() == ".pdf":
    # Minimal one-page PDF stub, just enough for the structural check.
    body = (
        b"%PDF-1.4\n"
        b"1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj\n"
        b"2 0 obj<</Type/Pages/Kids[3 0 R]/Count 1>>endobj\n"
        b"3 0 obj<</Type/Page/Parent 2 0 R/MediaBox[0 0 200 200]>>endobj\n"
        b"trailer<</Root 1 0 R/Size 4>>\n"
        b"startxref 0\n"
        b"%%EOF\n"
    )
    target.write_bytes(body)
else:
    target.write_text(f"rendered from {source.name}\n", encoding="utf-8")
print(f"wrote {target}")
