"""Application palettes shared by preference validation and the theme picker."""

from textual.theme import BUILTIN_THEMES, Theme

DATAPUG_DARK = Theme(
    name="datapug-dark",
    primary="#9EE1F0",
    secondary="#B5DCE5",
    accent="#9EE1F0",
    foreground="#F3F4F6",
    background="#07080A",
    surface="#101114",
    panel="#1A1B1E",
    success="#A2CFB3",
    warning="#EDBE8C",
    error="#F3A29F",
    dark=True,
    luminosity_spread=0.09,
    variables={
        "text": "#F3F4F6",
        "text-muted": "#ADB1BC",
        "text-disabled": "#858A93",
        "border": "#383B41",
        "border-blurred": "#2D3035",
        "block-cursor-background": "#9EE1F0",
        "block-cursor-foreground": "#101114",
        "block-cursor-text-style": "bold",
        "input-selection-background": "#33484F",
        "button-color-foreground": "#101114",
    },
)

DEFAULT_THEME = DATAPUG_DARK.name

COZY_PASTEL = Theme(
    name="cozy-pastel",
    primary="#90709E",
    secondary="#79B9A5",
    accent="#A77790",
    foreground="#49364F",
    background="#FAE7EE",
    surface="#FFF4F5",
    panel="#E8D5ED",
    success="#4F8975",
    warning="#B07546",
    error="#B74769",
    dark=False,
    luminosity_spread=0.08,
    variables={
        "text": "#49364F",
        "text-muted": "#78647E",
        "text-disabled": "#A493AA",
        "border": "#C4A8CC",
        "border-blurred": "#DDC5DF",
        "block-cursor-background": "#D9C0E5",
        "block-cursor-foreground": "#49364F",
        "block-cursor-text-style": "bold",
        "input-selection-background": "#D9C0E5 65%",
        "button-color-foreground": "#49364F",
    },
)

CUSTOM_THEMES = (DATAPUG_DARK, COZY_PASTEL)
THEMES = {theme.name: theme for theme in CUSTOM_THEMES} | BUILTIN_THEMES


def theme_label(name: str) -> str:
    """Readable picker labels without changing Textual's stable theme names."""
    return "DataPug Dark" if name == DATAPUG_DARK.name else name.replace("-", " ").title()
