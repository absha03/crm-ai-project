"""Minimal PDF text extraction with the standard library: page-ordered text from simple text PDFs.

Handles uncompressed and FlateDecode content streams, the page tree (/Kids order), and the text operators
Tj, TJ, ', ", T*, Td, TD and Tm. It does not handle custom font encodings, CID fonts, object streams or
scanned images: for real-world PDFs use pypdf or an OCR step and keep this interface (one string per page).
"""
from __future__ import annotations

import re
import zlib
from pathlib import Path

_OBJ = re.compile(rb"(\d+)\s+0\s+obj\b(.*?)\bendobj", re.S)
_REF = re.compile(rb"(\d+)\s+0\s+R")
_STREAM = re.compile(rb"stream\r?\n(.*?)\r?\nendstream", re.S)


def _objects(data: bytes) -> dict[int, bytes]:
    return {int(m.group(1)): m.group(2) for m in _OBJ.finditer(data)}


def _stream(body: bytes) -> bytes:
    m = _STREAM.search(body)
    if not m:
        return b""
    raw = m.group(1)
    return zlib.decompress(raw) if b"/FlateDecode" in body[:m.start()] else raw


def _pages(objs: dict[int, bytes]) -> list[int]:
    root = next(b for b in objs.values() if re.search(rb"/Type\s*/Catalog", b))
    out: list[int] = []

    def walk(oid: int) -> None:
        body = objs[oid]
        if re.search(rb"/Type\s*/Pages\b", body):
            kids = re.search(rb"/Kids\s*\[(.*?)\]", body, re.S).group(1)
            for k in _REF.findall(kids):
                walk(int(k))
        elif re.search(rb"/Type\s*/Page\b", body):
            out.append(oid)

    walk(int(re.search(rb"/Pages\s+(\d+)\s+0\s+R", root).group(1)))
    return out


def _tokens(s: bytes):
    i, n = 0, len(s)
    while i < n:
        c = s[i:i + 1]
        if c in b" \t\r\n":
            i += 1
        elif c == b"(":                                   # literal string, nested parens and escapes
            depth, j, buf = 1, i + 1, bytearray()
            while j < n and depth:
                ch = s[j:j + 1]
                if ch == b"\\":
                    nxt = s[j + 1:j + 2]
                    buf += {b"n": b"\n", b"r": b"\r", b"t": b"\t"}.get(nxt, nxt)
                    j += 2
                    continue
                depth += ch == b"("
                depth -= ch == b")"
                if depth:
                    buf += ch
                j += 1
            yield ("str", bytes(buf).decode("latin-1"))
            i = j
        elif c == b"<" and s[i:i + 2] != b"<<":           # hex string
            j = s.index(b">", i)
            hx = re.sub(rb"\s", b"", s[i + 1:j])
            yield ("str", bytes.fromhex((hx + b"0" * (len(hx) % 2)).decode()).decode("latin-1"))
            i = j + 1
        elif c in b"[]":
            yield (c.decode(), None)
            i += 1
        else:
            m = re.match(rb"[^\s()\[\]<>/]+|/[^\s()\[\]<>/]*|<<|>>", s[i:])
            tok = m.group(0)
            i += len(tok)
            try:
                yield ("num", float(tok))
            except ValueError:
                yield ("op", tok.decode("latin-1"))


def _page_text(content: bytes) -> str:
    lines, cur, operands, in_array, arr = [], [], [], False, []
    newline = lambda: (lines.append("".join(cur)), cur.clear())
    for kind, val in _tokens(content):
        if kind == "[":
            in_array, arr = True, []
        elif kind == "]":
            in_array, operands = False, operands + [("arr", arr)]
        elif in_array:
            arr.append((kind, val))
        elif kind != "op":
            operands.append((kind, val))
        else:
            if val == "Tj" and operands:
                cur.append(operands[-1][1])
            elif val == "TJ" and operands:
                for k, v in operands[-1][1]:
                    cur.append(v if k == "str" else " " if v is not None and v < -200 else "")
            elif val in ("'", '"') and operands:
                newline()
                cur.append(operands[-1][1])
            elif val == "T*":
                newline()
            elif val in ("Td", "TD") and len(operands) >= 2 and operands[-1][1]:
                newline()
            elif val == "Tm" and cur:
                newline()
            elif val == "ET" and cur:
                newline()
            operands = []
    if cur:
        newline()
    return "\n".join(lines)


def extract_pages(path: Path | str) -> list[str]:
    """One text string per page, in page order. Blank lines separate paragraphs."""
    objs = _objects(Path(path).read_bytes())
    pages = []
    for pid in _pages(objs):
        contents = re.search(rb"/Contents\s*(\[.*?\]|\d+\s+0\s+R)", objs[pid], re.S).group(1)
        pages.append("\n".join(_page_text(_stream(objs[int(r)])) for r in _REF.findall(contents)))
    return pages


def paragraphs(page_text: str) -> list[str]:
    """Join wrapped lines; paragraphs are separated by blank lines."""
    return [" ".join(p.split()) for p in re.split(r"\n\s*\n", page_text) if p.strip()]
