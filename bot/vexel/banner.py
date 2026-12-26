"""Terminal intro and build monitor. Runs before pip, including on Windows."""

import math
import os
import shutil
import sys
import time
from contextlib import contextmanager

# Left half of each feather layer. The other wing mirrors it about the beak.
WING = (
    "^!**&&%%$$##@@@@@##%%&*!:.",
    "  ^!&%$#@@@@@@@@@@##$$%%&*",
    "     ^*%#$$%%%&&**!!^^....",
    "   .!&&%$$##@@@@@@@@@##$%&",
    "      ^*%$$#@@@@##$$%%&&*!",
    "         ^^!!***!!^^:..   ",
    "       .!*&%$#@@@@@##$%&!^",
    "           ^!%$#@@@#%&*:  ",
    "          .!*&%%$$#%*:    ",
    "              ^!&%!:      ",
)
HEAD = (
    "!.        ",
    " %$*:     ",
    " !@@@#%&!*",
    "  #$#@@@@@",
    " @%(*$$*)%",
    " #($*@@*$)",
    " !%(*$$*)!",
    "  %&#%%#! ",
    "   ^&@@&! ",
    "     *#@@#",
    "    ^&%$#%",
    "    (*! *%",
    "     ^  ^ ",
)
SPINE = "  &@%#VV *#%!"
LOGO = (
    "@@   @@ @@@@@@ @@   @@ @@@@@@ @@",
    "@@   @@ @@      @@ @@  @@     @@",
    " @@ @@  @@@@@    @@@   @@@@@  @@",
    " @@ @@  @@      @@ @@  @@     @@",
    "  @@@   @@@@@@ @@   @@ @@@@@@ @@@@@@",
)
MIRROR = str.maketrans("()", ")(")
RESET = "\033[0m"


def frame(t, width=80, height=28, status="", color=False):
    """Time is in seconds. All frames have a fixed footprint for a given viewport."""
    width = max(1, width - 1)
    if height < 12 or width < 24:
        return [
            s[:width]
            for s in ["Playerok Vexel  " + "|/-\\"[int(t * 9) % 4], status][
                : max(1, height - 1)
            ]
        ]
    radius = min(36, (width - 1) // 2)
    spread = min(1, max(0, (t - 0.12) / 1.08))
    spread = 1 - (1 - spread) ** 3
    reach = round((radius - 10) * spread)
    blink = min(abs(t - 1.42), abs((t + 3.2) % 4.4 - 2.2))
    glance = round(math.sin(t * 2.7)) if t > 2.6 else 0
    cells = {}

    def put(x, y, c, shade):
        if c != " " and 0 <= y < 14 and abs(x) <= radius:
            cells[x, y] = (c, shade)

    for i, row in enumerate(WING):
        for j in range(reach):
            c = row[25 - j]
            lift = (1 - spread) * 7 + (1 + math.sin(t * 3)) * 0.7
            y = i + 1 + int(lift * j / 26)
            for d in (-1, 1):
                put(
                    d * (11 + j),
                    y,
                    c,
                    [54, 55, 56, 63, 69, 75, 81, 117][
                        max(0, min(7, 7 - i // 2 - j // 7))
                    ],
                )
    for y, row in enumerate(HEAD):
        if y == 5:
            eye = list(row)
            if blink < 0.085 or t < 0.24:
                eye = list("  &------!")
            elif blink < 0.16:
                eye = list("  &(****)!")
            row = "".join(eye)
        for d in (-1, 1):
            for j, c in enumerate(row):
                x = d * (10 - j)
                eye = 4 <= y <= 6 and 3 <= j <= 8 and blink >= 0.16 and t >= 0.24
                if eye and y == 5 and 4 <= j <= 7:
                    c = "@" if x in (d * 5 + glance, d * 4 + glance) else "*"
                shade = (
                    (231 if c == "@" else 220 if c == "$" else 208)
                    if eye
                    else (159 if c in "@$" else 45 if y < 8 else 69)
                )
                put(x, y, c if d < 0 else c.translate(MIRROR), shade)
        put(0, y, SPINE[y], 220 if 5 <= y <= 8 else 81)

    def paint(row):
        out = ""
        last = None
        for c, shade in row:
            if color and c != " " and last != shade:
                out += f"\033[38;5;{shade}m"
                last = shade
            out += c
        return out.rstrip() + (RESET if color else "")

    lines = []
    for y in range(13):
        row = []
        for x in range(-radius, radius + 1):
            c, shade = cells.get((x, y), (" ", 0))
            if abs(abs(x) - t * 33) < 2 and c != " ":
                shade = 231
            row.append((c, shade))
        lines.append(paint(row))
    if height < 17:
        lines = lines[2:9]

    def label(s, shade):
        return paint([(c, shade) for c in s[:width].center(radius * 2 + 1)])

    if height >= 23 and width >= 38:
        for i, s in enumerate(LOGO):
            reveal = int((t - 0.58) * 49) - i
            row = []
            for j, c in enumerate(s.ljust(36).center(radius * 2 + 1)):
                pos = j - radius + 18
                if c != " " and pos > reveal:
                    c = (
                        "!%$#&*^@"[(int(t * 28) + i + j) % 8]
                        if pos < reveal + 6
                        else " "
                    )
                row.append(
                    (c, 231 if abs(pos - reveal) < 2 else (159, 117, 81, 75, 69)[i])
                )
            lines.append(paint(row))
    lines.append(
        label(
            "P L A Y E R O K   /   V E X E L" if width >= 32 else "Playerok Vexel", 215
        )
    )
    if status:
        lines.append(label(status, 117))
    return lines


def interactive():
    if not sys.stdout.isatty() or os.getenv("TERM") == "dumb":
        return False
    if os.name == "nt":
        import ctypes

        kernel = ctypes.windll.kernel32
        handle = kernel.GetStdHandle(-11)
        mode = ctypes.c_ulong()
        return bool(
            kernel.GetConsoleMode(handle, ctypes.byref(mode))
            and kernel.SetConsoleMode(handle, mode.value | 4)
        )
    return True


@contextmanager
def display():
    terminal = interactive()
    active = terminal and not os.getenv("VEXEL_STATIC")
    printed = False
    previous = []
    start = time.monotonic()
    size = None

    def draw(status="", final=False):
        nonlocal printed, previous, size
        if not active:
            if not printed:
                print("\n".join(frame(1.95)), flush=True)
                printed = True
            if status:
                print(status, flush=True)
            return
        # Prefer the live PTY dimensions over stale LINES/COLUMNS after reattaching.
        try:
            current = os.get_terminal_size(sys.stdout.fileno())
        except OSError:
            current = shutil.get_terminal_size()
        if not current.columns or not current.lines:
            current = shutil.get_terminal_size()
        parts = []
        if current != size:
            if size is not None:
                parts.append("\033[2J\033[H")
            size = current
            previous = []
        t = time.monotonic() - start
        content = frame(
            1.95 if final else t,
            size.columns,
            size.lines,
            status,
            "NO_COLOR" not in os.environ,
        )
        # Redraw in place even if screen or SSH moved the cursor between frames.
        for row, line in enumerate(content, 1):
            if row > len(previous) or line != previous[row - 1]:
                parts.append(f"\033[{row};1H\033[2K{line}")
        for row in range(len(content) + 1, len(previous) + 1):
            parts.append(f"\033[{row};1H\033[2K")
        parts.append(f"\033[{min(len(content) + 1, size.lines)};1H")
        sys.stdout.write("".join(parts))
        previous = content
        sys.stdout.flush()

    try:
        if terminal:
            sys.stdout.write("\033[2J\033[H")
        if active:
            sys.stdout.write("\033[?25l")
            while time.monotonic() - start < 1.85:
                draw()
                time.sleep(0.045)
        draw(final=True)
        yield draw, active
    finally:
        if active:
            sys.stdout.write(RESET + "\033[?25h")
            sys.stdout.flush()


def intro():
    with display():
        pass


if __name__ == "__main__":
    intro()
