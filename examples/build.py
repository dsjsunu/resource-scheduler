#!/usr/bin/env python3
"""Example stage 1: turn an input file into an intermediate file."""
import pathlib
import sys
import time

source, target = pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[2])
target.parent.mkdir(parents=True, exist_ok=True)
text = source.read_text(encoding="utf-8") if source.is_file() else "hello"
time.sleep(1)
target.write_text(f"prepared({len(text)} bytes)\n", encoding="utf-8")
print(f"built {target}")
