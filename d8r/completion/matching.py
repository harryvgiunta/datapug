"""Literal identifier matching shared by native SQL and dbt completions."""


def name_match(token: str, name: str, *, min_interior: int = 3) -> tuple[int, int] | None:
    """Rank exact, prefix, segment prefix, then interior matches."""
    if not token:
        return (1, 0)
    needle, folded = token.casefold(), name.casefold()
    first = folded.find(needle)
    if first < 0:
        return None
    if first == 0:
        return (0 if needle == folded else 1, 0)

    # Look past an earlier interior occurrence for a better segment match. Keep
    # original case for camel/acronym boundaries, even when folding expands a character.
    aligned = len(name) == len(folded)
    offset = 0
    for pos in range(1, len(name)):
        prev, char = name[pos - 1], name[pos]
        offset = pos if aligned else offset + len(prev.casefold())
        if offset < first:
            continue
        boundary = (not prev.isalnum() or prev.isdigit() != char.isdigit()
                    or char.isupper() and (prev.islower() or pos + 1 < len(name) and name[pos + 1].islower()))
        if boundary and folded.startswith(needle, offset):
            return (2, 0)
    return (3, first) if len(token) >= min_interior else None
