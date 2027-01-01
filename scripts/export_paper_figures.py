# /// script
# requires-python = ">=3.10"
# dependencies = ["PyMuPDF==1.26.5"]
# ///
"""Export seven standalone figures from an already rendered, layout-pinned proof."""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path

import pymupdf as pdf

PROOF = "83ddd815417f23239bf47bcf25bf00355e97db11c163b1ff0c2391ee07800bdf"
# One-based proof pages, then top-left coordinates in PDF points including captions.
REGIONS = (
    (1, (314, 162, 563, 315), "Two forms of agent inconsistency"),
    (3, (50, 79, 563, 311), "Publication, push and pull"),
    (3, (314, 315, 563, 469), "Metadata stores and dependency lookups"),
    (4, (314, 169, 564, 318), "Copilot integration"),
    (5, (314, 545, 564, 709), "Editor costs and scans"),
    (6, (50, 163, 299, 355), "Concurrent work and contention"),
    (6, (50, 472, 299, 563), "Proposed cloud service"),
)


def packed(document: pdf.Document) -> bytes:
    return document.tobytes(garbage=4, deflate=True, no_new_id=True, use_objstms=1)


def extract(source: pdf.Document, number: int) -> bytes:
    page_no, bounds, title = REGIONS[number - 1]
    original, rect = source[page_no - 1], pdf.Rect(bounds)
    expected = original.get_text(clip=rect)
    stripped = pdf.open()
    stripped.insert_pdf(source, from_page=page_no - 1, to_page=page_no - 1,
                        links=False, annots=False, widgets=False)
    page = stripped[0]
    # A crop box alone leaves the entire manuscript page in the file.
    page.clip_to_rect(rect)
    page.clean_contents()
    if (f"Figure {number}:" not in expected or page.get_text() != expected
            or page.get_xobjects() or page.get_images()
            or any(not rect.contains(d["rect"]) for d in page.get_drawings())):
        raise ValueError(f"unexpected content in Figure {number}")

    clean = pdf.open(stream=packed(stripped), filetype="pdf")
    scale = 1.5 if rect.width > 300 else 3
    area = pdf.Rect(12, 12, 12 + rect.width * scale, 12 + rect.height * scale)
    single = pdf.open()
    single.set_metadata({"title": f"rtxn | Figure {number}: {title}"})
    target = single.new_page(width=area.x1 + 12, height=area.y1 + 12)
    target.show_pdf_page(area, clean, 0, clip=rect)
    data = packed(single)
    with pdf.open(stream=data, filetype="pdf") as saved:
        result = saved[0]
        before = original.get_pixmap(matrix=pdf.Matrix(3, 3), clip=rect).samples
        after = result.get_pixmap(matrix=pdf.Matrix(3 / scale, 3 / scale), clip=area).samples
        if (result.get_text() != expected or result.get_links() or len(before) != len(after)
                or sum(abs(a - b) for a, b in zip(before, after)) > 0.05 * len(before)):
            raise ValueError(f"render or text mismatch in Figure {number}")
    return data


def export(proof: Path, output: Path) -> None:
    data = proof.read_bytes()
    if hashlib.sha256(data).hexdigest() != PROOF:
        raise ValueError("different proof: review the figure boundaries before exporting")
    files = {}
    book = pdf.open()
    toc = []
    with pdf.open(stream=data, filetype="pdf") as source:
        for number, (_, _, title) in enumerate(REGIONS, 1):
            name = f"figure-{number}.pdf"
            files[name] = extract(source, number)
            with pdf.open(stream=files[name], filetype="pdf") as single:
                book.insert_pdf(single)
            toc.append([1, f"Figure {number}: {title}", number])
    book.set_toc(toc)
    book.set_metadata({"title": "rtxn | Figures 1-7"})
    files["figures-1-7.pdf"] = packed(book)
    manifest = {"proof_sha256": PROOF, "pymupdf": pdf.VersionBind,
                "sha256": {name: hashlib.sha256(raw).hexdigest() for name, raw in files.items()}}
    output.mkdir(parents=True, exist_ok=True)
    for name, raw in files.items():
        (output / name).write_bytes(raw)
    (output / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("proof", type=Path)
    parser.add_argument("--out", type=Path, default=Path("figures/paper"))
    args = parser.parse_args()
    export(args.proof, args.out)
