"""DataPug's opening portrait. The lettering is SQL, never executed."""

from functools import cache

from rich.style import Style
from rich.text import Text
from textual.timer import Timer
from textual.widgets import Static


# Mirror the coat and eyes, not the SQL or the individually set stones.
_FULL = (
    (".................HHHHHHHHHHHHHHHH", "SELECT 'Luna';"),
    ("............HHHHHHHHLFLLLLLHHHHHH", "SELECT coat FROM portrait;"),
    ("..........HHHHHHLFFFFFFDDLFFFHLLL", "SELECT black, silver FROM palette;"),
    ("........HHHHLLFFFFFLHHFDDLLLHLFDD", "WITH folds AS (SELECT ridge FROM brow)"),
    (".......HHHHFDFFFFDVVDFLHLLLLLLDVK", "SELECT ridge FROM folds ORDER BY ridge DESC;"),
    ("......HLFFDVDDDDFFFFFFLFHLFDDVKBK", "SELECT left_ear, right_ear FROM folded_velvet;"),
    (".....HFLFVKVDDDDDDFFHHLLFDDFFKBKB", "SELECT peak, valley FROM wrinkles ORDER BY depth;"),
    ("....HFFVFLDDDDFLHHHLFDDVVDVDDKBBB", "SELECT gleam FROM brow WHERE light IS NOT NULL;"),
    ("...HFFDHHDVVVFKRRRRRKBBBBKKKBKBKD", "WITH amber AS (SELECT honey, umber FROM pigments)"),
    ("..LDLFDFVDVVDKRACCPARKKKKVVVDFLLL", "SELECT honey, umber FROM amber ORDER BY honey;"),
    ("..LVFFKBVVVVDKRAPPPARKFLLFFNNLHHH", "SELECT iris, pupil, catchlight FROM eyes;"),
    ("..FDDFHHDKKVDKRAAPPARKLFFMFNNBBNL", "SELECT copper, gold, bronze FROM light;"),
    ("....LFD..LKVDDKRAAAARKFFFMMNBBBNL", "WITH pug AS (SELECT 1 AS x)"),
    ("......F..LVDFDDFKRRRKFFLFDHMMNNNS", "SELECT x AS luna FROM pug;"),
    (".........FVVDDFMFKDFLFFFFLFHHMMLS", "SELECT whiskers FROM muzzle;"),
    (".........LDVDDJQQQQQKFFFHKLFMMMLS", "SELECT smile FROM expression;"),
    ("..........LFVDFJGQQQQ22a55ba5775ba5775ba77ba7b7bQGJFDVFL..........", "SELECT chrome FROM silverwork;"),
    ("...........HFVDFGQa:|:s|:es|:e:es|ese:s|e:s|*s|sQGFDVFH...........", "SELECT tooth FROM grille ORDER BY tooth;"),
    ("............HLFVFFG\\{-}{--}{----}{----}{-}//^^^GFFVFLH............", "SELECT shine FROM grille WHERE polished;"),
    ("..............HLFDDJGv*|is|:s|ei:s|ies|isvwvrGJDDFLH..............", "SELECT jewels FROM teeth;"),
    (".................LDDDVVJGrlwrlwmmrlmwrlwvGJVVDDDL.................", "SELECT joy FROM pug;"),
    ("........................LVDDDDDDV", "SELECT 'grin';"),
)
_COMPACT = (
    ("........LLFFFF", "SELECT coat"),
    ("....LLFFDDLLFF", "FROM black_velvet;"),
    ("..LFDVFFDDFLFD", "SELECT folds FROM brow;"),
    (".LFDVKFHLFFDFD", "SELECT silk FROM ear_fold;"),
    ("LFDVDFRRRFDNNN", "SELECT amber FROM pigments;"),
    ("LFVDKFRCPAMNBN", "SELECT glint FROM amber_eye;"),
    (".LF.KFRAAFMNBB", "/*    SELECT amber;     */"),
    ("..L..KFFLHMMMS", "SELECT flat_nose;"),
    (".....KJQQFHMMS", "SELECT broad_nose;"),
    ("......Ja:|sa7ba*b|:5bJ......", "SELECT jewels"),
    (".......G^\\_{-}{-}_/^G.......", "FROM grille;"),
    ("........GlwrlmwrlwrG........", "SELECT 1;"),
)
_MINI = (
    ("...LFFF", "SELECT"),
    (".LDFLFD", "ink FROM"),
    ("LFRCFNN", "folded_velvet;"),
    (".KRAFNB", "SELECT amber"),
    ("..KJQQS", "FROM eyes;"),
    ("...ae|u|*_b...", "SELECT"),
    ("....lwrlwr....", "shine;"),
)

# Partial cells trace the gold settings. Alternate light and dark diamond cuts
# inside them so the pavé reads even in a still frame.
_MOUTH = {
    "Q": (" ", "#a1929c on #20191f"), "J": (" ", "#a1999c on #3b3038"),
    "G": (" ", "#d3b9bd on #704d57"),
    "2": ("\u2582", "#ba904b on #30262d"), "5": ("\u2585", "#b3cad7 on #30262d"),
    "7": ("\u2587", "#e0f0f5 on #30262d"), "|": ("\u258f", "#f1c674 on #798b9a"),
    "a": ("\u25e2", "#efd398 on #30262d"), "b": ("\u25e3", "#c29d59 on #30262d"),
    "s": ("\u25c7", "#6b8296 on #d9e6ee"), "e": ("\u25c8", "#effaff on #7a94a9"),
    ":": ("\u2234", "#f5fdff on #7993a8"), "*": ("\u2726", "bold #ffffff on #56758a"),
    "i": ("\u22c4", "#e5f8ff on #637989"),
    "^": ("\u2594", "#493d46 on #d5af6d"), "u": ("\u2581", "#493d46 on #c1d7e4"),
    "_": ("\u2582", "#493d46 on #c5a366"),
    "{": ("\u2570", "#bd934f on #c3d2df"), "}": ("\u256f", "#b6904f on #b0c2cf"),
    "-": ("\u2500", "#d3ac67 on #879eaf"),
    "\\": ("\u2572", "#493d46 on #d7bd85"), "/": ("\u2571", "#493d46 on #d7bd85"),
    "v": ("\u2586", "#3b2e36 on #cba566"), "w": ("\u2584", "#3b2e36 on #a7c1d2"),
    "m": ("\u2582", "#3b2e36 on #d2e7ef"),
    "l": ("\u25e5", "#dfc18b on #3b2e36"), "r": ("\u25e4", "#bda16e on #3b2e36"),
}
_INK = {key: Style.parse(colors) for key, colors in {
    "K": "#616b77 on #101216", "V": "#67717d on #17191f",
    "D": "#74808c on #20232a", "F": "#85919d on #30363e",
    "L": "#a0aab5 on #47505a", "H": "#b7c1c9 on #545e67",
    "R": "#f2be83 on #76462e", "A": "#ffdfa2 on #ba733a",
    "P": "#87939e on #12161b", "C": "bold #35465b on #dfedfc",
    "N": "#818b97 on #21262e", "B": "#5f6875 on #090b10",
    "M": "#9ba4ab on #3f444a", "S": "#6b7680 on #24292d",
    **{key: colors for key, (_, colors) in _MOUTH.items()},
}.items()}
_FACETS = "se:*i"
_GLINT = Style.parse("bold #ffffff on #426e86")
_GLYPHS = {
    "D": ("DDD ", "D  D", "D  D", "D  D", "DDD "),
    "A": (" AA ", "A  A", "AAAA", "A  A", "A  A"),
    "T": ("TTTT", " TT ", " TT ", " TT ", " TT "),
    "P": ("PPP ", "P  P", "PPP ", "P   ", "P   "),
    "U": ("U  U", "U  U", "U  U", "U  U", " UU "),
    "G": (" GGG", "G   ", "G GG", "G  G", " GGG"),
}
_TITLE_INK = tuple(Style(color=_INK[key].color, bold=True) for key in "DFLH" + "a7e")

type _Plate = tuple[tuple[str, str], ...]


@cache
def _engrave(plate: _Plate, scale: int) -> tuple[Text, list[tuple[int, int]], list[tuple[int, int]]]:
    """Set the fixed lettering; record only the cells the animator can touch."""
    width = len(plate[0][0]) * 2
    catchlight_row = next(y for y, (mask, _) in enumerate(plate) if 'C' in mask)
    face = Text(no_wrap=True, overflow="crop")
    eye = []
    facets = []
    for y, (stencil, sql) in enumerate(plate):
        letters = sql.center(width)
        if len(stencil) == width:
            mask = stencil
            letters = "".join(_MOUTH[key][0] if key in _MOUTH else char
                              for key, char in zip(mask, letters, strict=True))
        else:
            mask = stencil + stencil[::-1]
        start = 0
        for x, key in enumerate(mask):
            if key != mask[start]:
                face.append(letters[start:x], _INK.get(mask[start]))
                start = x
            offset = y * (width + 1) + x
            if x >= width // 2 and key in "RAPC":
                eye.append((offset, y - catchlight_row))
            elif key in _FACETS:
                facets.append((offset, x + (key in "si")))  # The darker cuts catch the light a cell later.
        face.append(letters[start:], _INK.get(mask[start]))
        face.append("\n")
    if plate is not _MINI:
        face.append("\n")
    title_width = 34 * scale if scale else 7
    for row in range(5 * scale + 2 if scale else 1):
        if row:
            face.append("\n")
        face.append(" " * max(0, (width - title_width) // 2))
        for i, (letter, ink) in enumerate(zip("DATAPUG", _TITLE_INK, strict=True)):
            if scale and i:
                face.append(" " * scale)
            glyph = letter
            if scale:
                y = (row - (0, 1, 1, 2)[abs(i - 3)]) // scale
                pixels = _GLYPHS[letter][y] if 0 <= y < 5 else "    "
                glyph = pixels if scale == 1 else "".join(pixel * scale for pixel in pixels)
            face.append(glyph, style=ink)
    return face, eye, facets


def _portrait(width: int, height: int, frame: int = 0) -> Text:
    scale = 2 if width >= 68 and height >= 19 else int(width >= 34 and height >= 14)
    title_height = 5 * scale + 2 if scale else 1
    plate = _FULL if width >= 66 and height > len(_FULL) + title_height else (
        _COMPACT if width >= 28 and height > len(_COMPACT) + title_height else _MINI
    )
    face, eye, facets = _engrave(plate, scale)
    image = face.copy()
    # Close one lid from the brow down, hold, then reopen. The dark lash
    # stays visible between the two planes of fur when the eye is shut.
    if 10 <= frame <= 15:
        closed = frame not in (10, 15)
        for offset, dy in eye:
            if closed or dy <= 0:
                key = "K" if dy == 0 else "L" if dy < 0 else "F"
                image.stylize(_INK[key], offset, offset + 1)
    width = len(plate[0][0]) * 2
    glint = width // 4 + frame * width // 50
    for offset, x in facets:
        if x == glint:
            image.stylize(_GLINT, offset, offset + 1)
    return image


class PugSplash(Static, can_focus=False):
    DURATION = 2.0
    DEFAULT_CSS = """
    PugSplash {
        layer: opening;
        position: absolute;
        width: 100%;
        height: 100%;
        content-align: center middle;
        background: $background;
        color: $text;
    }
    """
    _frame = 0
    _animation: Timer | None = None

    def on_mount(self) -> None:
        self._paint()
        if self.app.animation_level != "none":
            self._animation = self.set_interval(1 / 14, self._advance)

    def on_resize(self) -> None:
        self._paint()

    def on_unmount(self) -> None:
        if self._animation is not None:
            self._animation.stop()

    def _advance(self) -> None:
        self._frame += 1
        self._paint()

    def _paint(self) -> None:
        self.update(_portrait(self.size.width, self.size.height, self._frame), layout=False)
