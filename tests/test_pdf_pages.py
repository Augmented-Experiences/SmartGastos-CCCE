"""PDFs multipágina: texto espaciado, agrupación por factura y datos DIAN."""

import os
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "server"))

from agents.pdf_pages import despace_text, group_invoice_pages, join_pages  # noqa: E402


INVOICE_A_P1 = """FACTURA ELECTRÓNICA DE VENTA
Número de Factura: SETP-1001
Razón Social: PANADERIA EJEMPLO SAS
Nit del Emisor: 901234567
Datos del Adquiriente / Comprador
Nit: 900111222
CUFE: """ + "a" * 96

INVOICE_A_P2 = """Datos Totales
Subtotal
100.000,00
IVA
19.000,00
Total factura (=)
119.000,00"""

INVOICE_B = """FACTURA ELECTRÓNICA DE VENTA
Número de Factura: SETP-2002
Razón Social: OTRA EMPRESA LTDA
Total factura (=) 50.000,00"""


class TestDespace(unittest.TestCase):
    def test_letter_spaced_line_is_joined(self):
        self.assertEqual(despace_text("F A C T U R A  N º"), "FACTURA Nº")
        self.assertEqual(
            despace_text("N I T  /  C C  /  D I E  9 0 0 1 1 1 2 2 2"),
            "NIT / CC / DIE 900111222",
        )

    def test_normal_text_is_untouched(self):
        line = "Total factura 119.000,00 a pagar"
        self.assertEqual(despace_text(line), line)


class TestInvoiceGrouping(unittest.TestCase):
    def test_continuation_page_joins_previous_invoice(self):
        groups = group_invoice_pages([INVOICE_A_P1, INVOICE_A_P2])
        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0]["paginas"], [1, 2])
        self.assertIn("SETP1001", groups[0]["facturas"])

    def test_different_invoice_numbers_split(self):
        groups = group_invoice_pages([INVOICE_A_P1, INVOICE_A_P2, INVOICE_B])
        self.assertEqual([g["paginas"] for g in groups], [[1, 2], [3]])
        self.assertIn("SETP2002", groups[1]["facturas"])

    def test_same_number_with_spaces_matches(self):
        p2 = "Detalle de cargos facturados\nFACTURA ELECTRÓNICA DE VENTA\nNº SETP 1001"
        self.assertEqual(len(group_invoice_pages([INVOICE_A_P1, p2])), 1)

    def test_join_pages_marks_pages(self):
        text = join_pages(["uno", "", "tres"])
        self.assertIn("PÁGINA 1 de 3", text)
        self.assertNotIn("PÁGINA 2 de 3", text)
        self.assertIn("PÁGINA 3 de 3", text)


class TestColombiaExtraction(unittest.TestCase):
    def test_multipage_dian_fields(self):
        from pipeline_agent import _extract_by_regex

        fields = _extract_by_regex(join_pages([INVOICE_A_P1, INVOICE_A_P2]))
        self.assertEqual(fields["rut_proveedor"], "901234567")
        self.assertEqual(fields["proveedor"], "PANADERIA EJEMPLO SAS")
        self.assertEqual(fields["folio"], "SETP-1001")
        self.assertEqual(fields["monto_total"], 119000.0)
        self.assertEqual(fields["monto_neto"], 100000.0)
        self.assertEqual(fields["iva"], 19000.0)
        self.assertEqual(fields["moneda"], "COP")

    def test_cop_column_wins_over_usd(self):
        from pipeline_agent import _extract_by_regex

        text = (
            "PROVEEDOR LOGISTICO S.A.S\nNIT 800 123 456 - 7\n"
            "DATOS DEL CLIENTE\nNIT/CC/DIE 900111222-3\n"
            "Concepto   Valor USD   Valor COP\n"
            "Subtotal   45,66   143.739\nIVA (0%)\nTotal   45,66   143.739\nMoneda: COP"
        )
        fields = _extract_by_regex(text)
        self.assertEqual(fields["rut_proveedor"], "800123456-7")
        self.assertEqual(fields["proveedor"], "PROVEEDOR LOGISTICO S.A.S")
        self.assertEqual(fields["monto_total"], 143739.0)
        self.assertEqual(fields["iva"], 0.0)
        self.assertEqual(fields["moneda"], "COP")


    def test_cash_tendered_is_not_the_total(self):
        from pipeline_agent import _extract_colombia_invoice

        text = "FACTURA ELECTRÓNICA DE VENTA\nTOTAL 23.800\nEFECTIVO 50.000\nCAMBIO 26.200"
        self.assertEqual(_extract_colombia_invoice(text)["monto_total"], 23800.0)


class TestOcrPdfFallback(unittest.TestCase):
    def test_scanned_pdf_uses_renderer_and_reports_render_failure(self):
        from agents import ocr_agent
        from agents.pdf_pages import PdfRenderError

        agent = ocr_agent.OCRAgent()
        agent._vision_model_checked = True
        with patch("agents.pdf_pages.extract_page_texts", return_value=["", ""]), patch(
            "agents.pdf_pages.render_pdf_pages", side_effect=PdfRenderError("sin motor")
        ):
            result = agent._process_pdf("scan.pdf")
        self.assertEqual(result["text"], "")
        self.assertEqual(result["method"], "pdf_sin_texto")
        self.assertIn("sin motor", result["error"])

    def test_weak_pages_get_ocr_and_strong_pages_keep_digital_text(self):
        from agents import ocr_agent

        agent = ocr_agent.OCRAgent()
        agent._vision_model_checked = True
        with patch("agents.pdf_pages.extract_page_texts", return_value=[INVOICE_A_P1, ""]), patch(
            "agents.pdf_pages.render_pdf_pages", return_value={1: object()}
        ) as render, patch.object(
            ocr_agent, "ocr_pil_image", return_value={"text": INVOICE_A_P2, "method": "rapidocr"}
        ):
            result = agent._process_pdf("mixto.pdf")
        render.assert_called_once()
        self.assertEqual(render.call_args[0][1], [1])
        self.assertEqual(result["method"], "pdf_digital+rapidocr")
        self.assertEqual(len(result["invoice_groups"]), 1)
        self.assertIn("119.000,00", result["text"])


if __name__ == "__main__":
    unittest.main()
