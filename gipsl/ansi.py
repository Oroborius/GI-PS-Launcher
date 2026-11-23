"""Decode terminal log lines into text runs without executing terminal commands."""
import re

# A dark-console palette: even black and bright black need to be legible as text.
_COLORS = ("#778291", "#f07178", "#a6d189", "#e5c07b", "#7aafff", "#c792ea", "#75d5e7", "#d4dae3",
           "#a0adbf", "#ff9ba2", "#c1eca8", "#ffe19b", "#a0c7ff", "#e3b3ff", "#a4effc", "#ffffff")
_ESCAPE = re.compile(
    r"(?:\x1b\[|\x9b)([0-?]*)([ -/]*)([@-~])"  # CSI (including SGR)
    r"|(?:\x1b\]|\x9d)[^\x07\x1b\x9c]*(?:\x07|\x1b\\|\x9c)"  # OSC
    r"|\x1b[P^_X][^\x1b\x9c]*(?:\x1b\\|\x9c)"  # control strings
    r"|\x1b[ -/]*[0-~]|[\x1b\x9b\x9c\x9d]"
)


def _indexed_color(n):
    if n < 16:
        return _COLORS[n]
    if n >= 232:
        return "#" + f"{8 + (n - 232) * 10:02x}" * 3
    n -= 16
    ramp = (0, 95, 135, 175, 215, 255)
    return "#%02x%02x%02x" % (ramp[n // 36], ramp[n // 6 % 6], ramp[n % 6])


class AnsiLog:
    """Stateful SGR reader; style can continue across newlines and polling batches."""
    def __init__(self):
        self.fg = self.bg = None
        self.bold = False

    def line(self, line):
        runs = []
        start = 0
        for m in _ESCAPE.finditer(line):
            if m.start() > start:
                runs.append((line[start:m.start()], self.fg, self.bg, self.bold))
            start = m.end()
            if m[2] == "" and m[3] == "m":
                self._sgr(m[1])
        if start < len(line):
            runs.append((line[start:], self.fg, self.bg, self.bold))
        return runs

    def _sgr(self, params):
        # Extended SGR colors may use semicolons or colon subparameters.
        def number(value):
            value = value.lstrip("0")
            return (int(value or "0") if len(value) <= 3 and (not value or value.isdecimal())
                    else -1)

        def color(mode, values):
            if mode == 5 and len(values) == 1 and 0 <= values[0] <= 255:
                return _indexed_color(values[0])
            if mode == 2 and len(values) == 3 and all(0 <= v <= 255 for v in values):
                return "#%02x%02x%02x" % tuple(values)
            return None

        codes = iter(params.split(";"))
        for code in codes:
            fields = code.split(":")
            n = number(fields[0])
            if n in (38, 48, 58):
                if len(fields) > 1:
                    mode = number(fields[1])
                    values = fields[3:] if mode == 2 and len(fields) == 6 else fields[2:]
                else:
                    mode = number(next(codes, "?"))
                    values = [next(codes, "?") for _ in range({5: 1, 2: 3}.get(mode, 0))]
                c = color(mode, [number(v) for v in values])
                if c is not None:
                    if n == 38:
                        self.fg = c
                    elif n == 48:
                        self.bg = c
            elif len(fields) > 1:
                continue
            elif n == 0:
                self.fg = self.bg = None
                self.bold = False
            elif n in (1, 22):
                self.bold = n == 1
            elif 30 <= n <= 37 or 90 <= n <= 97:
                self.fg = _COLORS[n - 30 if n < 90 else n - 82]
            elif 40 <= n <= 47 or 100 <= n <= 107:
                self.bg = _COLORS[n - 40 if n < 100 else n - 92]
            elif n == 39:
                self.fg = None
            elif n == 49:
                self.bg = None
