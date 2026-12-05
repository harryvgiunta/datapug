"""Luna's desk at the Biscuit Bureau. The passport belongs to this widget only."""

from typing import NamedTuple

from rich.text import Text
from textual.timer import Timer
from textual.widgets import Static


class _Act(NamedTuple):
    name: str
    button: str
    seal: str
    waiting: str
    result: str
    encore: str


_ACTS = (
    _Act("Crumb customs", "Sniff the cargo", "NOSE", "One crumb to declare.",
         "Crumb impounded.", "Ate the evidence."),
    _Act("Office of tiny land", "Unroll the deed", "DEED", "A desk awaits survey.",
         "Six inches of duchy.", "Annexed a pencil."),
    _Act("Department of Bundt", "Bake the DAG", "CAKE", "One unbaked layer.",
         "A three-tier DAG!", "Topological icing."),
    _Act("Municipal tuba", "Pump the tuba", "TOOT", "Bellows at the ready.",
         "One regulation parp.", "Parp in triplicate."),
    _Act("Office of foresight", "Tip the teacup", "LEAF", "Tea leaves deliberating.",
         'Oracle says: "Gravy."', "Verdict: more gravy."),
    _Act("The crumb coronation", "Crown Luna", "REIGN", "The crown is on loan.",
         "All hail Queen Luna!", "Long may she nap."),
)

_PUG = ('    .-""-.', '   /|o  o|\\', '   U|(@@)|U', '    (_ww_)')
_BEATS = 6
_CONFETTI = (". ", " '", "* ", "  ", "+ ", " .", "  ")


def _tableau(step: int, beat: int, played: bool, royal: bool) -> tuple[tuple[str, ...], str]:
    """Four painted rows and a pocket-sized prop for a two-line booth."""
    match step:
        case 0:  # Present the biscuit on a customs conveyor, then seize it.
            cargo = " " * (2 * (_BEATS - beat)) + "(%)"
            if played and beat == _BEATS:
                cargo = ".. crumbs .."
            return (("  ___ CUSTOMS ___", cargo, "(o=============o)", "  |_/       \\_|"),
                    ("(%)>>", "(%)> ", ">(%) ")[beat % 3] if not played or beat < _BEATS else "( .. )")
        case 1:  # A surveyor's spool unrolls an increasingly dubious duchy.
            tape = "|:" * (1 + beat)
            return (("    __", "   /@ )", f"  (@__){tape}", "   /_/  1:1 DUCHY"),
                    "(@)" + "=" * (1 + beat // 2))
        case 2:  # A wedding cake rises one dependent layer at a time.
            tiers = beat // 2 if played or beat < _BEATS else 1
            return ((("       i i" if tiers >= 3 else ""), ("     .[===]." if tiers >= 2 else ""),
                     ("   .[=======]." if tiers >= 1 else ""), " ==[_________]=="),
                    ("[_]", "[=]", "[==]", "i[===]i")[tiers])
        case 3:  # The piston pumps air up a very large, entirely silent brass bell.
            puff = (".", "o", "O", "o", ".", "o", "PARP" if played else "o")[beat]
            return ((f"  \\   /   {puff}", "   \\_/    __", "    | |   /==\\",
                     "    \\_===/_" + ("/\\" * (1 + beat % 3))), f"\\_/{puff}")
        case 4:  # Tip the cup; its steam condenses into the official forecast.
            steam = ("   (  )", "    ) (", "   (  ?", "    ? )", "   ?  ?", "    ? ?",
                     "   GRAVY" if played else "   (  )")[beat]
            return ((steam, "  \\~~~~~/)", "   \\___/", "  '-------'"),
                    "(?)~~" if beat % 2 else ("(G)~" if played else "(?)~"))
        case _:
            bunting = (("* . * . * . *", ". * . * . * .") if royal or played else
                       (" v   v   v", "  v   v   v"))[beat % 2]
            cushion = beat == _BEATS and played
            # Slide the crown off the cushion towards Luna's throne.
            indent = (_BEATS - beat if played else beat) + 2
            crown = "   ~~~~~~~" if cushion else " " * indent + "\\^W^/"
            mini_crown = ("*W*" if royal else "\\W/") if cushion else ("^W^", "-W-")[beat % 2]
            return ((bunting, crown, "  /~VELVET~\\", " (_/_______\\_)"), mini_crown)


class ParadeStage(Static, can_focus=False):
    COMPONENT_CLASSES = {"parade--pug", "parade--prop", "parade--seal"}
    DEFAULT_CSS = """
    ParadeStage { height: 5; overflow: hidden hidden; }
    ParadeStage .parade--pug { color: $text; text-style: bold; }
    ParadeStage .parade--prop { color: $secondary; }
    ParadeStage .parade--seal { color: $accent; text-style: bold; }
    """

    def __init__(self, *, id: str | None = None) -> None:
        super().__init__(id=id)
        self._step = 0
        self._presented = False
        self._fanfare = True
        self._virtuoso = False
        self._plays = [0] * len(_ACTS)
        self._beat = _BEATS
        self._animation: Timer | None = None

    @property
    def encore_label(self) -> str:
        return _ACTS[self._step].button

    @property
    def stamp_count(self) -> int:
        return sum(bool(plays) for plays in self._plays)

    def present(self, step: int, *, fanfare: bool, virtuoso: bool) -> None:
        if not 0 <= step < len(_ACTS):
            raise ValueError(f"Unknown parade stop: {step}")
        entrance = not self._presented or step != self._step
        earned_baton = virtuoso and not self._virtuoso
        if not entrance and (fanfare, virtuoso) == (self._fanfare, self._virtuoso):
            return
        self._step, self._fanfare, self._virtuoso = step, fanfare, virtuoso
        self._presented = True
        if entrance or earned_baton:
            self._perform()
        elif not fanfare:
            self.rest()
        self.refresh()

    def encore(self) -> None:
        self._plays[self._step] = min(2, self._plays[self._step] + 1)
        self._perform()
        self.refresh()

    def rest(self) -> None:
        if self._animation is not None:
            self._animation.stop()
            self._animation = None
        if self._beat != _BEATS:
            self._beat = _BEATS
            self.refresh()

    def _can_animate(self) -> bool:
        return (self._fanfare and self.is_attached and self.display
                and self.screen is self.app.screen and self.app.animation_level != "none")

    def _perform(self) -> None:
        self.rest()
        if self._can_animate():
            self._beat = 0
            self._animation = self.set_interval(0.12, self._advance, repeat=_BEATS)

    def _advance(self) -> None:
        if self._animation is None:
            return
        if self._beat + 1 >= _BEATS or not self._can_animate():
            self.rest()
        else:
            self._beat += 1
            self.refresh()

    def on_unmount(self) -> None:
        self.rest()

    def render(self) -> Text:
        step = self._step
        act = _ACTS[step]
        plays = self._plays[step]
        count = self.stamp_count
        caption = (act.waiting, act.result, act.encore)[plays]
        royal = step == 5 and (self._virtuoso or count == len(_ACTS))
        solo = step == 3 and self._virtuoso
        prop, miniature = _tableau(step, self._beat, bool(plays), royal)
        pug_ink = self.get_component_rich_style("parade--pug", partial=True)
        brass = self.get_component_rich_style("parade--prop", partial=True)
        seal = self.get_component_rich_style("parade--seal", partial=True)
        page = Text(no_wrap=True, overflow="crop")
        pocket = self.size.height < 5 or self.size.width < 70
        if pocket:
            # Keep the tally ahead of the individual seals at every width.
            crowned = step == 5 and plays and self._beat == _BEATS
            page.append("U^W^U " if crowned else "U@w@U ", pug_ink)
            page.append(miniature + " ", brass)
            if solo and not plays:
                caption = "Golden Baton!"
            elif royal:
                caption = ("Queen of all six!" if count == len(_ACTS) else
                           "Queen with golden baton!" if plays else "Golden baton raised!")
            page.append(caption, seal if plays or royal else "")
            page.append(f"\nPassport {count}/6 ")
            for index, stamp in enumerate(_ACTS):
                page.append(f"[{stamp.seal[0] if self._plays[index] else '.'}]",
                            seal if self._plays[index] else "dim")
            return page

        title = f"{step + 1:02} / {act.name.upper()}"
        if royal:
            title = "ROYAL JUBILEE / SIX SEALS" if count == len(_ACTS) else "GOLDEN BATON CORONATION"
        ribbon = "Golden baton raised!" if self._virtuoso and step in (3, 5) else "Office of Luna, Pug-in-Chief"
        seal_line = f"Wax impression: {act.seal}" if plays else "Wax impression: blank"
        pug = _PUG
        if step == 5:
            crown = '   * \\^W^/ *' if plays and self._beat == _BEATS else '    .-""-.'
            pug = (crown, ' {|/|o  o|\\|}', ' {|U|(@@)|U|}', '  |==(_ww_)==|')
        burst = self._beat < _BEATS and (plays or solo or step == 5)
        for row, (face, machine, line, ink) in enumerate(zip(
            pug, prop, (title, ribbon, caption, seal_line), (seal, brass, "bold", seal if plays else "dim"), strict=True,
        )):
            page.append(f"{face:<14}", pug_ink)
            fleck = _CONFETTI[(self._beat - row) % len(_CONFETTI)] if burst else ""
            page.append(f"{fleck:2}", seal)
            page.append(f"{machine:<24}", brass)
            page.append(line, ink)
            page.append("\n")
        page.append(f"Biscuit passport  {count}/6  ", "bold")
        for index, stamp in enumerate(_ACTS):
            page.append(f"[{stamp.seal:^5}] " if self._plays[index] else "[  .  ] ",
                        seal if self._plays[index] else "dim")
        return page
