"""Optiminastic's letterhead, drawn behind every page of the client MOU and proposal.

The letterhead is a full A4 page image: the logo and CIN at the top, the address, contact and
social links at the bottom. Text must stay inside the blank area between them, so documents on
the letterhead use the margins below instead of the plain-page ones.
"""

from pathlib import Path

from reportlab.lib.pagesizes import A4
from reportlab.lib.units import mm

LETTERHEAD_IMAGE = Path(__file__).resolve().parent.parent / "assets" / "letterhead.png"

# The blank writing area of the letterhead, measured on the A4 image.
TOP_MARGIN = 42 * mm  # below the logo and CIN
BOTTOM_MARGIN = 68 * mm  # above the address, contact and social block
SIDE_MARGIN = 20 * mm  # in line with the logo


def draw_letterhead(canvas, _doc) -> None:
    """Paint the letterhead over the whole page, under the text (reportlab onPage callback)."""
    width, height = A4
    canvas.saveState()
    canvas.drawImage(str(LETTERHEAD_IMAGE), 0, 0, width=width, height=height, mask="auto")
    canvas.restoreState()


def letterhead_page_options() -> dict:
    """Margins for a SimpleDocTemplate printed on the letterhead."""
    return {
        "pagesize": A4,
        "leftMargin": SIDE_MARGIN,
        "rightMargin": SIDE_MARGIN,
        "topMargin": TOP_MARGIN,
        "bottomMargin": BOTTOM_MARGIN,
    }
