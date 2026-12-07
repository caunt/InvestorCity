from investorcity.screen import Box, Line, Screen


def screen_of(*rows: tuple[float, float, str], width: int = 800, height: int = 600) -> Screen:
    """A screen from (x, y, text) lines; each word 10 px per character, 16 px tall."""
    lines = []
    for x, y, text in rows:
        words, cx = [], x
        for token in text.split():
            words.append(Box(cx, y, 10 * len(token), 16, token))
            cx += 10 * len(token) + 6
        lines.append(Line(words))
    return Screen(lines, 0, 0, width, height)
