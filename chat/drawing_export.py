"""
Server-side drawing export: SVG from Excalidraw's own `exportToSvg` (run by Node under jsdom,
frontend/excalidraw/export.mjs), and PNG from that SVG (resvg, no browser). See
docs/agent-api.md, "Drawing export".

`preview_svg` is otherwise made by the browser when a human saves, so a drawing that agents
edit through the API gets its preview from here (`refresh_preview`).
"""

import asyncio
import json
import logging
import re

from django.conf import settings

from chat.services.documents import save_drawing
from chat.services.errors import Invalid, ServiceError
from workspaces.models import Member

logger = logging.getLogger("tether.export")

TIMEOUT_SECONDS = 30
MAX_SVG_BYTES = 8_000_000
MAX_PNG_PIXELS = 40_000_000
SVG_SIZE_RE = re.compile(r'<svg[^>]*?\swidth="([\d.]+)"[^>]*?\sheight="([\d.]+)"')
# Node plus jsdom plus Excalidraw is heavy (about 1 second and 200 MB). Don't run many at once.
_slots = asyncio.Semaphore(2)

EXPORT_UNAVAILABLE = "export_unavailable"


class ExportUnavailable(ServiceError):
    """The exporter isn't built, Node is missing, or it failed: 503."""

    status = 503
    default_code = EXPORT_UNAVAILABLE


async def render_svg(elements: list, *, dark: bool = False, background: str = "#ffffff") -> str:
    """The drawing's SVG, rendered by Excalidraw with its fonts embedded. Raises ExportUnavailable."""
    script = settings.DRAWING_EXPORT_SCRIPT
    if not script.exists():
        raise ExportUnavailable("The drawing exporter isn't built (npm run build in frontend/excalidraw).")
    payload = json.dumps({"elements": [e for e in elements if not e.get("isDeleted")], "dark": dark, "background": background}).encode()
    async with _slots:
        try:
            process = await asyncio.create_subprocess_exec(
                settings.NODE_BINARY,
                str(script),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=script.parent,
            )
        except OSError as error:
            raise ExportUnavailable("Node.js isn't available to render drawings.") from error
        try:
            stdout, stderr = await asyncio.wait_for(process.communicate(payload), TIMEOUT_SECONDS)
        except TimeoutError:
            process.kill()
            await process.wait()
            raise ExportUnavailable("Rendering the drawing took too long.") from None
    svg = stdout.decode("utf-8", errors="replace")
    if process.returncode != 0 or not svg.startswith("<svg") or len(svg) > MAX_SVG_BYTES:
        logger.error("Drawing export failed (exit %s): %s", process.returncode, stderr.decode("utf-8", errors="replace")[-2000:])
        raise ExportUnavailable("Rendering the drawing failed.")
    return svg


def svg_to_png(svg: str, *, scale: float = 1.0) -> bytes:
    """A PNG of the SVG on its own white background. The hand-drawn fonts are woff2, which resvg can't load, so text uses a sans-serif system font."""
    import resvg_py

    if size := SVG_SIZE_RE.match(svg):
        if float(size[1]) * float(size[2]) * scale * scale > MAX_PNG_PIXELS:
            raise Invalid("This drawing is too large for a PNG at that scale. Export SVG, or use a smaller scale.", code="export_too_large")
    try:
        return bytes(resvg_py.svg_to_bytes(svg_string=svg, background="#ffffff", font_family="sans-serif", zoom=scale))
    except ValueError as error:
        raise ExportUnavailable("Converting the drawing to PNG failed.") from error


async def render_png(svg: str, *, scale: float = 1.0) -> bytes:
    return await asyncio.to_thread(svg_to_png, svg, scale=scale)


async def refresh_preview(*, actor: Member, doc, origin: str | None = None) -> bool:
    """
    Re-render the drawing's `preview_svg` from its stored elements, after an API edit (the
    browser does it on its own saves). Best effort: a failure is logged and the old preview
    stays. `doc` is a freshly loaded drawing. Returns whether a preview was saved.
    """
    if not settings.DRAWING_PREVIEW_REFRESH or not doc.elements:
        return False
    try:
        svg = await render_svg(doc.elements)
    except ServiceError as error:
        logger.warning("Couldn't refresh the preview of drawing %s: %s", doc.public_id, error.message)
        return False
    # Elements already merged: this only stores the preview, so the version doesn't change.
    await save_drawing(actor=actor, doc=doc, elements=[], preview=svg, origin=origin)
    doc.preview_svg = svg
    return True
