"""
PDFs multipágina: texto digital por página, render sin Poppler y agrupación por factura.

- Texto digital: pypdf en modo normal y en modo layout. Algunos emisores (p. ej.
  facturadores DIAN) escriben cada letra como un glifo suelto y el modo normal
  devuelve "F A C T U R A"; se elige la variante que más se parece a un documento.
- Render: pypdfium2 (rueda autocontenida, funciona en el instalador) y, si no
  está, pdf2image + Poppler.
- Agrupación: páginas con el mismo número de factura o CUFE son la misma factura;
  páginas sin identificador continúan la factura anterior.
"""

from __future__ import annotations

import logging
import re
from typing import Dict, Iterable, List, Optional

from agents.ocr_quality import document_signal_score, word_count

logger = logging.getLogger(__name__)

PDF_RENDER_DPI = 300
MAX_OCR_PAGES = 10
PAGE_SEPARATOR = "\n\n--- PÁGINA {n} de {total} ---\n"


class PdfRenderError(RuntimeError):
    pass


# ── Texto digital ─────────────────────────────────────────────────────────────

def despace_text(text: str) -> str:
    """Une líneas escritas letra por letra: 'F A C T U R A  N º' → 'FACTURA Nº'."""
    out = []
    for line in (text or "").splitlines():
        tokens = line.split()
        singles = sum(1 for t in tokens if len(t) == 1)
        if len(tokens) >= 4 and singles / len(tokens) >= 0.6:
            chunks = re.split(r"\s{2,}", line.strip())
            line = " ".join(chunk.replace(" ", "") for chunk in chunks)
        out.append(line)
    return "\n".join(out)


def _compact_layout(text: str) -> str:
    lines = [re.sub(r"[ \t]{3,}", "   ", ln).rstrip() for ln in (text or "").splitlines()]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def text_score(text: str) -> int:
    return document_signal_score(text) * 10 + word_count(text)


def best_page_text(candidates: Iterable[str]) -> str:
    best, best_score = "", -1
    for cand in candidates:
        cand = (cand or "").strip()
        if not cand:
            continue
        score = text_score(cand)
        if score > best_score:
            best, best_score = cand, score
    return best


def extract_page_texts(pdf_path: str) -> List[str]:
    """Texto digital de cada página (vacío si la página es una imagen)."""
    from security import inspect_pdf
    import pypdf

    count = inspect_pdf(pdf_path)
    reader = pypdf.PdfReader(str(pdf_path))
    pages: List[str] = []
    for index in range(count):
        page = reader.pages[index]
        variants = []
        for mode in ("plain", "layout"):
            try:
                if mode == "plain":
                    raw = page.extract_text() or ""
                else:
                    raw = page.extract_text(extraction_mode="layout") or ""
            except Exception as exc:
                logger.debug("pypdf %s página %s: %s", mode, index + 1, exc)
                continue
            variants.append(despace_text(raw) if mode == "plain" else _compact_layout(raw))
        pages.append(best_page_text(variants))
    return pages


# ── Render a imagen ───────────────────────────────────────────────────────────

def render_pdf_pages(pdf_path: str, indexes: Iterable[int], dpi: int = PDF_RENDER_DPI) -> Dict:
    """{índice: PIL.Image RGB}. Lanza PdfRenderError si ningún motor funciona."""
    wanted = sorted(set(int(i) for i in indexes))
    if not wanted:
        return {}
    errors: List[str] = []

    try:
        import pypdfium2 as pdfium

        doc = pdfium.PdfDocument(str(pdf_path))
        try:
            images = {}
            for index in wanted:
                if 0 <= index < len(doc):
                    page = doc[index]
                    try:
                        images[index] = page.render(scale=dpi / 72).to_pil().convert("RGB")
                    finally:
                        page.close()
            return images
        finally:
            doc.close()
    except ImportError:
        errors.append("pypdfium2 no está instalado")
    except Exception as exc:
        errors.append(f"pypdfium2: {exc}")

    try:
        from pdf2image import convert_from_path

        images = {}
        for index in wanted:
            pages = convert_from_path(str(pdf_path), dpi=dpi, first_page=index + 1, last_page=index + 1)
            if pages:
                images[index] = pages[0].convert("RGB")
        return images
    except Exception as exc:
        errors.append(f"pdf2image/Poppler: {exc}")

    raise PdfRenderError("; ".join(errors))


# ── Agrupación por factura ────────────────────────────────────────────────────

_NUM = r"(?P<num>[A-Z]{1,6}\d{0,2}[A-Z]{0,2}[ -]?\d{3,12}|\d{3,12})\b"
_INVOICE_RES = (
    re.compile(
        r"(?i:n[uú]mero\s+de\s+factura|factura(?:\s+electr[oó]nica)?(?:\s+de\s+venta)?|folio)"
        r"\s*(?i:n[º°o]\.?|no\.?|nro\.?|#)?\s*[:.]?\s*" + _NUM
    ),
    re.compile(r"\bN[º°]\s*(?P<num>[A-Z]{1,6}\d{0,2}[A-Z]{0,2}[ -]?\d{3,12})\b"),
)
_CUFE_RE = re.compile(r"cufe:?([0-9a-f]{64,})")
_PAGE_ONE_RE = re.compile(r"(?i)p[aá]g(?:ina)?\.?\s*1\s*(?:de|/)\s*\d+")


def _norm_invoice(num: str) -> str:
    return re.sub(r"[\s-]", "", num or "").upper()


def page_identity(text: str) -> Dict:
    flat = re.sub(r"\s+", " ", text or "")
    invoices = []
    for rx in _INVOICE_RES:
        for m in rx.finditer(flat):
            num = _norm_invoice(m.group("num"))
            if num and num not in invoices:
                invoices.append(num)
    cufe_match = _CUFE_RE.search(re.sub(r"\s+", "", text or "").lower())
    return {
        "facturas": invoices,
        "cufe": cufe_match.group(1)[:96] if cufe_match else None,
        "pagina_1": bool(_PAGE_ONE_RE.search(flat)),
    }


def group_invoice_pages(page_texts: List[str]) -> List[Dict]:
    """
    Agrupa páginas en facturas. Una página abre una factura nueva solo si trae un
    número de factura o CUFE que no coincide con la factura en curso.
    """
    groups: List[Dict] = []
    for index, text in enumerate(page_texts):
        ident = page_identity(text)
        ids = set(ident["facturas"])
        current = groups[-1] if groups else None
        if current is None:
            groups.append({"paginas": [index + 1], "facturas": list(ids), "cufe": ident["cufe"]})
            continue
        known = set(current["facturas"])
        same_cufe = ident["cufe"] and ident["cufe"] == current["cufe"]
        shares = bool(ids & known) or same_cufe
        conflict = (
            (ids and known and not (ids & known))
            or (ident["cufe"] and current["cufe"] and not same_cufe)
            or (ident["pagina_1"] and (ids or ident["cufe"]) and not shares)
        )
        if conflict and not shares:
            groups.append({"paginas": [index + 1], "facturas": list(ids), "cufe": ident["cufe"]})
            continue
        current["paginas"].append(index + 1)
        for num in ident["facturas"]:
            if num not in current["facturas"]:
                current["facturas"].append(num)
        current["cufe"] = current["cufe"] or ident["cufe"]
    return groups


def join_pages(page_texts: List[str], page_numbers: Optional[List[int]] = None) -> str:
    total = len(page_texts)
    numbers = page_numbers or list(range(1, total + 1))
    parts = []
    for n in numbers:
        text = (page_texts[n - 1] or "").strip()
        if not text:
            continue
        parts.append(PAGE_SEPARATOR.format(n=n, total=total) + text if total > 1 else text)
    return "\n".join(parts).strip()
