"""PUGTUI's opening portrait. The lettering is SQL, never executed."""

from functools import cache

from rich.style import Style
from rich.text import Text
from textual.timer import Timer
from textual.widgets import Static


# The full mask samples the outline and coat tones of Luna's photo. Mirror the
# pigments, not the SQL, so each inscription reads across the face.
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
    (".........LDVDDQVMQQQKFFFHKLFMMMLS", "SELECT smile FROM expression;"),
    ("..........LFVDFQQTTQQQQQQQQFVHMLS", "SELECT chrome FROM silverwork;"),
    ("...........HFVDFQttQTTTQTTTQQQQQQ", "SELECT tooth FROM grille ORDER BY tooth;"),
    ("............HLFVFJJJtttQtttQTTQTT", "SELECT shine FROM chrome WHERE polished;"),
    ("..............HLFDDDJJJJJJJQttQtt", "SELECT silver FROM teeth;"),
    (".................LDDDVVDFFFJJJJJJ", "SELECT joy FROM pug;"),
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
    (".....KFQFHMHMS", "SELECT broad_nose;"),
    ("......KtQTTQTQ", "SELECT silver"),
    (".......KFttQtQ", "FROM grille;"),
    (".........LFFJJ", "SELECT 1;"),
)
_MINI = (
    ("...LFFF", "SELECT"),
    (".LDFLFD", "ink FROM"),
    ("LFRCFNN", "folded_velvet;"),
    (".KRAFNB", "SELECT amber"),
    ("..KQMMS", "FROM eyes;"),
    ("...TQtQ", "SELECT"),
    ("....FJJ", "shine;"),
)

# Letter ink on underpaint. Cold reflected light picks out the folds of the
# black coat; the only warm pigments belong to the eyes and the inner lip.
_INK = {key: Style.parse(colors) for key, colors in {
    "K": "#616b77 on #101216", "V": "#67717d on #17191f",
    "D": "#74808c on #20232a", "F": "#85919d on #30363e",
    "L": "#a0aab5 on #47505a", "H": "#b7c1c9 on #545e67",
    "R": "#f2be83 on #76462e", "A": "#ffdfa2 on #ba733a",
    "P": "#87939e on #12161b", "C": "bold #35465b on #dfedfc",
    "N": "#818b97 on #21262e", "B": "#5f6875 on #090b10",
    "M": "#9ba4ab on #3f444a", "S": "#6b7680 on #24292d",
    "Q": "#957f86 on #241c22", "J": "#9a9294 on #383236",
    "T": "bold #304353 on #c4d1d8", "t": "#dfebf0 on #566979",
    "*": "bold #435766 on #ffffff", "+": "#475a69 on #e1eff4",
}.items()}

type _Plate = tuple[tuple[str, str], ...]


@cache
def _engrave(plate: _Plate) -> tuple[Text, list[tuple[int, int]], list[tuple[int, int, str]]]:
    """Set the fixed lettering; record only the cells the animator can touch."""
    width = len(plate[0][0]) * 2
    catchlight_row = next(y for y, (mask, _) in enumerate(plate) if 'C' in mask)
    face = Text(no_wrap=True, overflow="crop")
    eye = []
    teeth = []
    for y, (half, sql) in enumerate(plate):
        mask = half + half[::-1]
        letters = sql.center(width)
        start = 0
        for x, key in enumerate(mask):
            if key != mask[start]:
                face.append(letters[start:x], _INK.get(mask[start]))
                start = x
            offset = y * (width + 1) + x
            if x >= width // 2 and key in "RAPC":
                eye.append((offset, y - catchlight_row))
            elif key in "Tt":
                teeth.append((offset, x, key))
        face.append(letters[start:], _INK.get(mask[start]))
        face.append("\n")
    if plate is not _MINI:
        face.append("\n")
    face.append("PUGTUI".center(width), style="bold")
    return face, eye, teeth


def _portrait(width: int, height: int, frame: int = 0) -> Text:
    plate = _FULL if width >= 66 and height >= 24 else (
        _COMPACT if width >= 28 and height >= 14 else _MINI
    )
    face, eye, teeth = _engrave(plate)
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
    for offset, x, metal in teeth:
        # The bevel catches the moving reflection one column after the crown.
        distance = abs(x + (metal == "t") - glint)
        if distance <= 1:
            image.stylize(_INK["*" if distance == 0 else "+"], offset, offset + 1)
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
