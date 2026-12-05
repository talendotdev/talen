"""
Resizable panes: the sidebar and the thread pane in chat/shell.html. Dragging the handle between
two panes (theme/static/js/tether.js, "Resizable panes") stores the width in a cookie, and this
context processor renders it as a CSS variable on the first paint, like the theme
(tether.themes), so pages don't jump to the saved width after loading.

Cookie values come from the browser, so only whole pixel widths within LIMITS get through:
anything else falls back to the default width in the template.
"""

# Cookie name and (min, max) width in CSS pixels. tether.js clamps to the same limits.
LIMITS = {
    "sidebar": ("pane_sidebar", 180, 520),
    "thread": ("pane_thread", 300, 900),
}


def panes(request) -> dict:
    """Context processor: `pane_style`, the CSS variables for the saved widths ("" if none)."""
    style = []
    for name, (cookie, low, high) in LIMITS.items():
        value = request.COOKIES.get(cookie, "")
        if value.isdigit() and low <= int(value) <= high:
            style.append(f"--{name}-w: {int(value)}px")
    return {"pane_style": "; ".join(style)}
