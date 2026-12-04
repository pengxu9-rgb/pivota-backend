"""Print a Python file as a short `python -c` program, for scripts/ops/run_oneoff_job.sh.

    scripts/ops/run_oneoff_job.sh -c "$(python3 scripts/ops/pack_inline_program.py scripts/ops/<file>.py)" <args>

Linux refuses one argument over 128 KiB, and a long program passed as `-c "$(cat file)"` is one argument. The
output is the file's own bytes, compressed and base64 coded, run as __main__. Nothing is added or removed:
what runs is the file in THIS CHECKOUT, local edits included, so its sha256 is printed to stderr: compare it
with the reviewed commit's (`git show <sha>:<path> | shasum -a 256`). Stdlib only; reads one file.
"""

from __future__ import annotations

import base64
import hashlib
import sys
import zlib
from pathlib import Path

#: Linux MAX_ARG_STRLEN, less room for the interpreter's own arguments.
MAX_BYTES = 120_000


def pack(source: bytes, name: str) -> str:
    compile(source, name, "exec")  # a file that does not compile fails here, not inside the job
    packed = base64.b64encode(zlib.compress(source, 9)).decode("ascii")
    program = (
        "import base64, zlib; "
        f"exec(compile(zlib.decompress(base64.b64decode('{packed}')), {name!r}, 'exec'))"
    )
    if len(program) > MAX_BYTES:
        raise SystemExit(f"pack_inline_program: {len(program)} bytes is too long for one argument")
    return program


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit("usage: pack_inline_program.py <file.py>")
    path = Path(sys.argv[1])
    data = path.read_bytes()
    print(f"pack_inline_program: {path.name} sha256 {hashlib.sha256(data).hexdigest()}", file=sys.stderr)
    print(pack(data, path.name))
