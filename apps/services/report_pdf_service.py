"""Compatibility for retired PDF imports. NextRIS no longer generates report PDFs."""


class ReportPdfNotAvailable(Exception):
    """Report PDFs are no longer generated or served by NextRIS."""


def render_report_pdf(exam_id, *, filename=None):
    """Retired: use the Clínica Parque report reader."""
    raise ReportPdfNotAvailable('PDF_GENERATION_RETIRED')
