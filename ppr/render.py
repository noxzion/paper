import curses
import os
import sys
import unicodedata

from PIL import Image

VIDEO_PANEL_GAP = 2


def supports_truecolor():
    return (
        os.environ.get("COLORTERM", "").lower() in ("truecolor", "24bit")
        or "truecolor" in os.environ.get("TERM", "").lower()
    )


BLANK_CELL = (" ", None, None, 0)


def char_width(ch):
    if not ch:
        return 1
    if unicodedata.combining(ch):
        return 0
    return 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1


class TerminalImageRenderer:
    def __init__(self, truecolor=None, color=None):
        self.color = curses.has_colors() if color is None else color
        if self.color:
            curses.start_color()
            curses.use_default_colors()
        self.rich = self.color and curses.COLORS >= 256
        self.truecolor = self.color and (
            supports_truecolor() if truecolor is None else truecolor
        )
        self.rows = 0
        self.cols = 0
        self.grid = []
        self.previous = None
        self.image_cache = {}

    def resize(self, rows, cols):
        rows, cols = max(0, rows), max(0, cols)
        if (rows, cols) == (self.rows, self.cols):
            return
        self.rows, self.cols = rows, cols
        self.previous = None
        blank = [BLANK_CELL] * cols
        self.grid = [blank[:] for _ in range(rows)]

    def getmaxyx(self):
        return self.rows, self.cols

    def invalidate(self):
        self.previous = None

    def erase(self):
        blank = [BLANK_CELL] * self.cols
        self.grid = [blank[:] for _ in range(self.rows)]

    def addstr(self, row, col, text, attr=0):
        if not 0 <= row < self.rows:
            return
        x = col
        for ch in str(text):
            width = char_width(ch)
            if width == 0:
                continue
            if x < 0:
                x += width
                continue
            if x >= self.cols:
                break
            if width == 2 and x + 1 >= self.cols:
                self.grid[row][x] = BLANK_CELL
                x += 1
                continue
            self.grid[row][x] = (ch, None, None, attr)
            if width == 2:
                self.grid[row][x + 1] = (None, None, None, 0)
            x += width

    @staticmethod
    def video_panel_geometry(terminal_width):
        panel_width = (terminal_width - VIDEO_PANEL_GAP) // 2
        return panel_width, panel_width + VIDEO_PANEL_GAP

    def color_index(self, rgb):
        r, g, b = (min(5, max(0, round(v / 51))) for v in rgb)
        return 16 + 36 * r + 6 * g + b

    def _image_cells(self, image, width, height, colors, cache):
        key = width, height, colors
        cached = self.image_cache.get(cache) if cache else None
        if cached and cached[0] is image and cached[1] == key:
            return cached[2]
        pixels = image.convert("RGB").resize(
            (width, height * 2), Image.Resampling.LANCZOS
        )
        if colors:
            pixels = pixels.quantize(colors=colors).convert("RGB")
        raw = pixels.tobytes()
        stride = width * 3
        cells = []
        for row in range(height):
            upper = row * 2 * stride
            lower = upper + stride
            line = []
            for col in range(width):
                upper_offset = upper + 3 * col
                lower_offset = lower + 3 * col
                if self.color:
                    cell = (
                        "▀",
                        (
                            raw[upper_offset],
                            raw[upper_offset + 1],
                            raw[upper_offset + 2],
                        ),
                        (
                            raw[lower_offset],
                            raw[lower_offset + 1],
                            raw[lower_offset + 2],
                        ),
                        0,
                    )
                else:
                    value = (
                        raw[upper_offset]
                        + raw[upper_offset + 1]
                        + raw[upper_offset + 2]
                        + raw[lower_offset]
                        + raw[lower_offset + 1]
                        + raw[lower_offset + 2]
                    ) // 6
                    cell = (" ░▒▓█"[value * 4 // 255], None, None, 0)
                line.append(cell)
            cells.append(line)
        if cache:
            self.image_cache[cache] = image, key, cells
        return cells

    @staticmethod
    def image_geometry(image, width, rows, column=0, *, max_width=100):
        if width < 1 or rows < 1:
            return column, 0, 0
        image_width = min(
            width, max_width, max(1, int(rows * 2 * image.width / image.height))
        )
        height = max(1, min(rows, round(image_width * image.height / image.width / 2)))
        return column + (width - image_width) // 2, image_width, height

    def draw(
        self,
        image,
        row,
        width,
        rows,
        color_count=None,
        column=0,
        cache=False,
        *,
        max_width=100,
    ):
        x_offset, width, height = self.image_geometry(
            image, width, rows, column, max_width=max_width
        )
        if not height:
            return 0
        colors = color_count or 64 if self.color and not self.truecolor else None
        cells = self._image_cells(image, width, height, colors, cache)
        left, right = max(0, x_offset), min(self.cols, x_offset + width)
        if left < right:
            for target_row in range(max(0, row), min(self.rows, row + height)):
                self.grid[target_row][left:right] = cells[target_row - row][
                    left - x_offset : right - x_offset
                ]
        return height

    def _color(self, rgb, background):
        if rgb is None:
            return "49" if background else "39"
        if self.truecolor:
            return "{};2;{};{};{}".format("48" if background else "38", *rgb)
        if self.rich:
            return "{};5;{}".format("48" if background else "38", self.color_index(rgb))
        index = (
            (1 if rgb[0] >= 128 else 0)
            | (2 if rgb[1] >= 128 else 0)
            | (4 if rgb[2] >= 128 else 0)
        )
        return str((40 if background else 30) + index)

    def _style(self, fg, bg, attr):
        parts = []
        if attr & curses.A_BOLD:
            parts.append("1")
        if attr & curses.A_DIM:
            parts.append("2")
        parts.append(self._color(fg, False))
        parts.append(self._color(bg, True))
        return ("\x1b[0;" + ";".join(parts) + "m").encode()

    def flush(self):
        if not self.rows or not self.cols:
            return
        full = self.previous is None
        out = bytearray(b"\x1b[?2026h")
        if full:
            out += b"\x1b[H\x1b[2J"
            blank = [BLANK_CELL] * self.cols
            self.previous = [blank[:] for _ in range(self.rows)]
        cursor_row = cursor_col = -1
        last_style = None
        for row in range(self.rows):
            current = self.grid[row]
            previous = self.previous[row]
            col = 0
            while col < self.cols:
                cell = current[col]
                if cell == previous[col]:
                    col += 1
                    continue
                ch = cell[0]
                if ch is None:
                    col += 1
                    continue
                if cursor_row != row or cursor_col != col:
                    out += f"\x1b[{row + 1};{col + 1}H".encode()
                    cursor_row, cursor_col = row, col
                style = (cell[1], cell[2], cell[3])
                if style != last_style:
                    out += self._style(*style)
                    last_style = style
                out += ch.encode("utf-8")
                width = char_width(ch)
                cursor_col += width
                col += width
        if not full and cursor_row == -1:
            return
        out += b"\x1b[0m\x1b[H"
        out += b"\x1b[?2026l"
        stream = sys.stdout.buffer
        stream.write(out)
        stream.flush()
        self.previous = [row[:] for row in self.grid]
