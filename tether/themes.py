"""
Colour themes. The choice lives in the `theme` cookie (set by theme/static/js/tether.js from
Preferences) and is rendered into <html data-theme> server-side, so pages never flash the
wrong colours. The colours themselves are CSS variables in theme/static_src/src/styles.css.
"""

from dataclasses import dataclass

THEME_COOKIE = "theme"


@dataclass(frozen=True)
class Theme:
    key: str
    name: str
    scheme: str  # "dark" or "light": drives Tailwind's `dark:` variant and native controls.
    # Preview swatches for the Preferences modal: frame, sidebar, main pane, accent.
    swatches: tuple[str, str, str, str]


THEMES = [
    Theme("dark", "Aubergine dark", "dark", ("#2c1830", "#1f1424", "#1a1d21", "#1d9bd1")),
    Theme("midnight", "Midnight", "dark", ("#0b0c0e", "#131417", "#1a1d21", "#1164a3")),
    Theme("light", "Aubergine light", "light", ("#350d36", "#3f0e40", "#ffffff", "#1164a3")),
]
BY_KEY = {t.key: t for t in THEMES}
DEFAULT = "dark"
# Follows the OS: aubergine dark or light. Resolved by an inline script in base.html.
SYSTEM = "system"


def theme(request) -> dict:
    """Context processor: `theme` (the stored choice) and the theme and scheme to render."""
    choice = request.COOKIES.get(THEME_COOKIE, DEFAULT)
    if choice != SYSTEM and choice not in BY_KEY:
        choice = DEFAULT
    active = BY_KEY[DEFAULT if choice == SYSTEM else choice]
    return {"theme": choice, "theme_active": active.key, "theme_scheme": active.scheme, "themes": THEMES}
