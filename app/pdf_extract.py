"""Untrusted PDF parser entrypoint. Runs only in a disposable subprocess."""
import json
from pathlib import Path
import sys


def main() -> None:
    # Production runs Linux. The parent also enforces a wall-clock timeout.
    if sys.platform != "win32":
        import resource
        resource.setrlimit(resource.RLIMIT_AS, (256 * 1024 * 1024,) * 2)
        resource.setrlimit(resource.RLIMIT_CPU, (3, 3))
        resource.setrlimit(resource.RLIMIT_FSIZE, (0, 0))
    from pypdf import PdfReader

    path, number = sys.argv[1:]
    with Path(path).open("rb") as source:
        output = leer_pagina(PdfReader(source, strict=False), int(number))
    sys.stdout.buffer.write(json.dumps(output, ensure_ascii=False).encode("utf-8"))


def leer_pagina(reader, page: int) -> dict:
    total = len(reader.pages)
    if page < 1 or page > total:
        output = {"paginas": total, "pagina": page, "fuera_de_rango": True}
    else:
        output = {"paginas": total, "pagina": page, "texto": reader.pages[page - 1].extract_text() or ""}
    return output


if __name__ == "__main__":
    main()
