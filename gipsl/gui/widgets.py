"""Reusable widgets: log pane, scrollable tab body, wrapping label, read-only path field,
tooltip, empty-state hint, scrolled tree, labelled row helper, and the confirmation dialog
(shows build commands verbatim in a read-only scrollable text)."""
import sys
import tkinter as tk
from tkinter import font as tkfont, ttk

MAX_LOG_LINES = 5000
PAD = 10                                   # outer padding of every tab
HINT = "#666"                              # secondary-text colour
WIN_MONO_FAMILIES = ("Cascadia Mono", "Consolas")


def mono_font(root=None, size=None):
    """Monospace font spec: ClearType Cascadia Mono / Consolas on Windows when installed,
    falling back to Tk's symbolic TkFixedFont everywhere."""
    if sys.platform.startswith("win"):
        try:
            by_low = {f.lower(): f for f in tkfont.families(root) if isinstance(f, str)}
            for want in WIN_MONO_FAMILIES:
                fam = by_low.get(want.lower())
                if fam:
                    return (fam, size or 10)
        except (tk.TclError, AttributeError, TypeError, RuntimeError):
            pass
    else:
        fam = _linux_mono_family(root)
        if fam:                           # the system "monospace" draws Latin text double-width
            return (fam, size or _fixed_size(root))
    if size is not None:
        try:
            fam = tkfont.nametofont("TkFixedFont", root=root).actual("family")
            if isinstance(fam, str) and fam:
                return (fam, size)
        except (tk.TclError, AttributeError, TypeError, RuntimeError):
            pass
    return "TkFixedFont"


# Tried in order when the system's "monospace" font is unusable for Latin text.
LINUX_MONO_FAMILIES = ("DejaVu Sans Mono", "Liberation Mono", "Noto Sans Mono", "Hack", "Ubuntu Mono",
                       "Source Code Pro", "Fira Mono", "JetBrains Mono", "Cascadia Mono",
                       "Nimbus Mono PS", "Courier New", "FreeMono")
_mono_pick = {}


def _fixed_size(root):
    try:
        s = int(tkfont.nametofont("TkFixedFont", root=root).actual("size"))
        return s if s else 10
    except (tk.TclError, AttributeError, TypeError, ValueError, RuntimeError):
        return 10


def _latin_mono_ok(font):
    """A usable Latin monospace font: 'i' and 'M' are the same width, and that width is a normal
    half-cell, not the full-width cell some CJK fonts use (which spreads every letter apart)."""
    try:
        wi, wm = font.measure("i"), font.measure("M")
        ls = font.metrics("linespace")
        return wi == wm and 0 < wm <= ls * 0.75
    except (tk.TclError, AttributeError, TypeError, RuntimeError):
        return True                       # can't tell: keep the default


def _linux_mono_family(root):
    """None while TkFixedFont renders fine; otherwise the first installed, usable family from
    LINUX_MONO_FAMILIES (None if there is none). Decided once per process."""
    if "fam" in _mono_pick:
        return _mono_pick["fam"]
    pick = None
    try:
        if not _latin_mono_ok(tkfont.nametofont("TkFixedFont", root=root)):
            have = {f.lower(): f for f in tkfont.families(root) if isinstance(f, str)}
            for want in LINUX_MONO_FAMILIES:
                fam = have.get(want.lower())
                if fam and _latin_mono_ok(tkfont.Font(root=root, family=fam, size=10)):
                    pick = fam
                    break
    except (tk.TclError, AttributeError, TypeError, RuntimeError):
        pick = None
    _mono_pick["fam"] = pick
    return pick


class LogPane(ttk.Frame):
    """Read-only, auto-scrolling (only while the view is at the bottom) text log.
    wrap="word" wraps long lines instead of offering a horizontal scrollbar."""
    def __init__(self, parent, height=10, wrap="none"):
        super().__init__(parent)
        self._font = mono_font(self)
        self.text = tk.Text(self, height=height, wrap=wrap, state="disabled",
                            font=self._font, width=40)
        ys = ttk.Scrollbar(self, orient="vertical", command=self.text.yview)
        self.text.configure(yscrollcommand=ys.set)
        self.text.grid(row=0, column=0, sticky="nsew")
        ys.grid(row=0, column=1, sticky="ns")
        if wrap == "none":
            xs = ttk.Scrollbar(self, orient="horizontal", command=self.text.xview)
            self.text.configure(xscrollcommand=xs.set)
            xs.grid(row=1, column=0, sticky="ew")
        self.rowconfigure(0, weight=1)
        self.columnconfigure(0, weight=1)
        self.count = 0
        self._ansi_tags = {}
        self._bold_font = None

    def _at_end(self):
        try:
            return self.text.yview()[1] >= 0.999
        except (tk.TclError, TypeError, IndexError):
            return True

    def append(self, lines):
        if isinstance(lines, str):
            lines = [lines]
        if not lines:
            return
        follow = self._at_end()
        self.text.configure(state="normal")
        if isinstance(lines[0], str):
            self.text.insert("end", "".join(l + "\n" for l in lines))
        else:
            # Tk accepts multiple text/tag pairs in one insert; the text stays copyable.
            batch = []
            for line in lines:
                for text, fg, bg, bold in line:
                    batch.extend((text, self._ansi_tag((fg, bg, bold))))
                batch.extend(("\n", ()))
            self.text.insert("end", *batch)
        self.count += len(lines)
        if self.count > MAX_LOG_LINES:
            cut = self.count - MAX_LOG_LINES
            self.text.delete("1.0", f"{cut + 1}.0")
            self.count = MAX_LOG_LINES
        self.text.configure(state="disabled")
        if follow:
            self.text.see("end")

    def _ansi_tag(self, style):
        fg, bg, bold = style
        if not (fg or bg or bold):
            return ()
        if style not in self._ansi_tags:
            # Keep arbitrary RGB output from creating an unbounded number of Tk tags.
            if len(self._ansi_tags) >= 1024:
                return ()
            opts = {}
            if fg:
                opts["foreground"] = fg
            if bg:
                opts["background"] = bg
            if bold:
                if self._bold_font is None:
                    self._bold_font = (tkfont.nametofont(self._font, root=self).copy()
                                       if isinstance(self._font, str)
                                       else tkfont.Font(root=self, font=self._font))
                    self._bold_font.configure(weight="bold")
                opts["font"] = self._bold_font
            tag = f"ansi{len(self._ansi_tags)}"
            self.text.tag_configure(tag, **opts)
            self.text.tag_lower(tag, "sel")
            self._ansi_tags[style] = (tag,)
        return self._ansi_tags[style]

    def set_lines(self, lines):
        self.clear()
        self.append(list(lines)[-MAX_LOG_LINES:])

    def clear(self):
        self.text.configure(state="normal")
        self.text.delete("1.0", "end")
        if self._ansi_tags:
            self.text.tag_delete(*(tags[0] for tags in self._ansi_tags.values()))
            self._ansi_tags.clear()
        self.text.configure(state="disabled")
        self.count = 0


def confirm_dialog(root, title, details, labels=None):
    """Modal Yes/No dialog; `details` (e.g. the build plan) is shown verbatim. labels: (yes
    text, no text) for the buttons."""
    yes_text, no_text = labels or ("Yes, continue", "No")
    top = tk.Toplevel(root)
    top.title(title or "Confirm")
    top.transient(root)
    result = {"yes": False}
    ttk.Label(top, text=title or "Confirm", font=("TkDefaultFont", 10, "bold")).pack(
        anchor="w", padx=10, pady=(10, 4))
    frm = ttk.Frame(top)
    frm.pack(fill="both", expand=True, padx=10)
    txt = tk.Text(frm, width=110, height=min(30, max(6, str(details or "").count("\n") + 2)),
                  wrap="none", font=mono_font(top))
    ys = ttk.Scrollbar(frm, orient="vertical", command=txt.yview)
    xs = ttk.Scrollbar(frm, orient="horizontal", command=txt.xview)
    txt.configure(yscrollcommand=ys.set, xscrollcommand=xs.set)
    txt.insert("1.0", details or "")
    txt.configure(state="disabled")
    txt.grid(row=0, column=0, sticky="nsew")
    ys.grid(row=0, column=1, sticky="ns")
    xs.grid(row=1, column=0, sticky="ew")
    frm.rowconfigure(0, weight=1)
    frm.columnconfigure(0, weight=1)
    btns = ttk.Frame(top)
    btns.pack(fill="x", padx=10, pady=10)

    def done(v):
        result["yes"] = v
        top.destroy()
    ttk.Button(btns, text=yes_text, command=lambda: done(True)).pack(side="right")
    ttk.Button(btns, text=no_text, command=lambda: done(False)).pack(side="right", padx=6)
    top.protocol("WM_DELETE_WINDOW", lambda: done(False))
    try:
        top.grab_set()
    except tk.TclError:
        pass
    root.wait_window(top)
    return result["yes"]


def row(parent, r, label, widget, **grid):
    grid = dict({"sticky": "ew", "pady": 3}, **grid)
    ttk.Label(parent, text=label).grid(row=r, column=0, sticky="w", padx=(0, 8), pady=grid["pady"])
    widget.grid(row=r, column=1, **grid)
    return widget


_SELF_SCROLLING = ("Text", "Treeview", "Listbox", "TCombobox", "Canvas")


class ScrollFrame(ttk.Frame):
    """A tab body that stretches to fill the tab when there is room and gets a vertical
    scrollbar (and mouse-wheel scrolling) when its content is taller than the window.
    Put the content into `.body`."""
    def __init__(self, parent, padding=PAD):
        super().__init__(parent)
        self.canvas = tk.Canvas(self, highlightthickness=0, borderwidth=0)
        self.vs = ttk.Scrollbar(self, orient="vertical", command=self.canvas.yview)
        self.canvas.configure(yscrollcommand=self.vs.set)
        self.canvas.grid(row=0, column=0, sticky="nsew")
        self.rowconfigure(0, weight=1)
        self.columnconfigure(0, weight=1)
        self.body = ttk.Frame(self.canvas, padding=padding)
        self._win = self.canvas.create_window(0, 0, window=self.body, anchor="nw")
        self._shown = False
        self.canvas.bind("<Configure>", lambda e: self.fit())
        self.body.bind("<Configure>", lambda e: self._region())
        self.bind("<Enter>", lambda e: self._wheel(True))
        self.bind("<Leave>", lambda e: self._wheel(False))
        try:                                   # match the theme's background
            bg = ttk.Style().lookup("TFrame", "background")
            if bg:
                self.canvas.configure(background=bg)
        except (tk.TclError, TypeError, AttributeError):
            pass

    def fit(self):
        """Body width = view width; body height = max(its natural height, view height)."""
        try:
            cw, ch = int(self.canvas.winfo_width()), int(self.canvas.winfo_height())
            need = int(self.body.winfo_reqheight())
            if cw <= 1:
                return
            self.canvas.itemconfigure(self._win, width=cw, height=max(need, ch))
            self._region()
            show = need > ch + 1
            if show != self._shown:
                self._shown = show
                if show:
                    self.vs.grid(row=0, column=1, sticky="ns")
                else:
                    self.vs.grid_remove()
                    self.canvas.yview_moveto(0)
        except (tk.TclError, TypeError, ValueError):
            pass

    def _region(self):
        try:
            self.canvas.configure(scrollregion=self.canvas.bbox("all"))
        except (tk.TclError, TypeError):
            pass

    def _wheel(self, on):
        try:
            if on:
                self.bind_all("<MouseWheel>", self._on_wheel)
                self.bind_all("<Button-4>", self._on_wheel)
                self.bind_all("<Button-5>", self._on_wheel)
            else:
                for ev in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
                    self.unbind_all(ev)
        except tk.TclError:
            pass

    def _on_wheel(self, e):
        if not self._shown:
            return
        try:
            if e.widget.winfo_class() in _SELF_SCROLLING:
                return                         # that widget scrolls itself
        except (tk.TclError, AttributeError):
            pass
        if getattr(e, "num", None) == 4 or getattr(e, "delta", 0) > 0:
            self.canvas.yview_scroll(-2, "units")
        else:
            self.canvas.yview_scroll(2, "units")


class WrapLabel(ttk.Label):
    """Label whose wraplength follows its width (grid it with sticky="ew" in a stretching
    column). `minwrap` keeps it from collapsing to one word per line before the first layout."""
    def __init__(self, parent, minwrap=300, **kw):
        kw.setdefault("justify", "left")
        super().__init__(parent, wraplength=minwrap, **kw)
        self._minwrap = minwrap
        self.bind("<Configure>", self._rewrap)

    def _rewrap(self, e):
        try:
            w = max(int(e.width) - 4, 120)
            if abs(w - int(float(str(self.cget("wraplength")) or 0))) > 2:
                self.configure(wraplength=w)
        except (tk.TclError, TypeError, ValueError):
            pass


def path_field(parent, var, width=40):
    """Read-only entry for a long path: scrolls with the cursor/keys, can be selected and
    copied, never clips the layout."""
    e = ttk.Entry(parent, textvariable=var, state="readonly", width=width)
    Tooltip(e, var.get)
    return e


class Tooltip:
    """Small hover tooltip; `text` may be a callable (evaluated on show)."""
    def __init__(self, widget, text, delay=500):
        self.w, self.text, self.delay = widget, text, delay
        self.tip = self.job = None
        widget.bind("<Enter>", self._schedule, add="+")
        widget.bind("<Leave>", self._hide, add="+")
        widget.bind("<ButtonPress>", self._hide, add="+")
        if callable(text):                     # per-item text (e.g. tree rows): follow the pointer
            widget.bind("<Motion>", self._schedule, add="+")

    def _schedule(self, e=None):
        self._hide()
        self.job = self.w.after(self.delay, self._show)

    def _show(self):
        text = self.text() if callable(self.text) else self.text
        if not text:
            return
        x = self.w.winfo_pointerx() + 12
        y = self.w.winfo_pointery() + 16
        self.tip = tk.Toplevel(self.w)
        self.tip.wm_overrideredirect(True)
        self.tip.wm_geometry(f"+{x}+{y}")
        tk.Label(self.tip, text=text, justify="left", background="#ffffe0", foreground="#000",
                 relief="solid", borderwidth=1, wraplength=600, padx=4, pady=2).pack()

    def _hide(self, e=None):
        if self.job:
            try:
                self.w.after_cancel(self.job)
            except tk.TclError:
                pass
            self.job = None
        if self.tip is not None:
            try:
                self.tip.destroy()
            except tk.TclError:
                pass
            self.tip = None


class Hint(ttk.Frame):
    """Empty-state hint: grey text + a button that leads to the tab where it can be fixed.
    show(True/False) grids/ungrids it at the place it was first gridded."""
    def __init__(self, parent, text, button, command, wrap=420):
        super().__init__(parent)
        self.columnconfigure(0, weight=1)
        self.label = WrapLabel(self, text=text, style="Hint.TLabel", minwrap=wrap)
        self.label.grid(row=0, column=0, sticky="ew")
        ttk.Button(self, text=button, command=command).grid(row=0, column=1, padx=(8, 0))
        self.visible = True

    def show(self, on):
        self.visible = bool(on)
        try:
            if on:
                self.grid()
            else:
                self.grid_remove()
        except tk.TclError:
            pass


def scrolled_tree(parent, columns, widths, height=6, stretch=None, **kw):
    """Treeview (headings only — no empty #0 column) in a frame with both scrollbars. Columns
    start at `widths` (pixels); `stretch` (default: the last column) takes the spare width."""
    fr = ttk.Frame(parent)
    fr.rowconfigure(0, weight=1)
    fr.columnconfigure(0, weight=1)
    tree = ttk.Treeview(fr, columns=columns, show="headings", height=height, **kw)
    stretch = stretch or columns[-1]
    for col, w in zip(columns, widths):
        tree.heading(col, text=col.replace("_", " ").capitalize(), anchor="w")
        tree.column(col, width=w, minwidth=40, stretch=col == stretch, anchor="w")
    ys = ttk.Scrollbar(fr, orient="vertical", command=tree.yview)
    xs = ttk.Scrollbar(fr, orient="horizontal", command=tree.xview)
    tree.configure(yscrollcommand=ys.set, xscrollcommand=xs.set)
    tree.grid(row=0, column=0, sticky="nsew")
    ys.grid(row=0, column=1, sticky="ns")
    xs.grid(row=1, column=0, sticky="ew")

    def row_text():                            # full row on hover (columns may be truncated)
        try:
            iid = tree.identify_row(tree.winfo_pointery() - tree.winfo_rooty())
            if not iid:
                return ""
            vals = tree.item(iid, "values")
            return "\n".join(f"{c.capitalize()}: {v}" for c, v in zip(columns, vals) if str(v))
        except tk.TclError:
            return ""
    Tooltip(tree, row_text)
    return fr, tree


def choice_dialog(root, title, prompt, options):
    """Modal pick-one dialog (readonly combobox). Returns the chosen option or None."""
    if not options:
        return None
    top = tk.Toplevel(root)
    top.title(title)
    top.transient(root)
    result = {"v": None}
    ttk.Label(top, text=prompt).pack(anchor="w", padx=10, pady=(10, 4))
    var = tk.StringVar(value=options[0])
    ttk.Combobox(top, textvariable=var, values=list(options), state="readonly",
                 width=max(30, min(80, max(len(o) for o in options) + 2))).pack(
        fill="x", padx=10)
    btns = ttk.Frame(top)
    btns.pack(fill="x", padx=10, pady=10)

    def done(ok):
        result["v"] = var.get() if ok else None
        top.destroy()
    ttk.Button(btns, text="OK", command=lambda: done(True)).pack(side="right")
    ttk.Button(btns, text="Cancel", command=lambda: done(False)).pack(side="right", padx=6)
    top.protocol("WM_DELETE_WINDOW", lambda: done(False))
    try:
        top.grab_set()
    except tk.TclError:
        pass
    root.wait_window(top)
    return result["v"]


def pick_items(root, title, options, preselected=None, multi=True):
    """Modal searchable picker over options = [(id, name), ...]. Type to filter by name or id,
    click to (de)select; selection persists across searches. Returns the list of chosen ids, or
    None if cancelled. multi=False keeps at most one."""
    if not options:
        return None
    chosen = set(preselected or [])
    top = tk.Toplevel(root)
    top.title(title)
    top.transient(root)
    top.columnconfigure(0, weight=1)
    top.rowconfigure(1, weight=1)
    sv = tk.StringVar()
    se = ttk.Entry(top, textvariable=sv)
    se.grid(row=0, column=0, sticky="ew", padx=10, pady=(10, 4))
    fr = ttk.Frame(top)
    fr.grid(row=1, column=0, sticky="nsew", padx=10)
    fr.rowconfigure(0, weight=1)
    fr.columnconfigure(0, weight=1)
    lb = tk.Listbox(fr, selectmode=("extended" if multi else "browse"), height=15,
                    exportselection=False, activestyle="none")
    ys = ttk.Scrollbar(fr, orient="vertical", command=lb.yview)
    lb.configure(yscrollcommand=ys.set)
    lb.grid(row=0, column=0, sticky="nsew")
    ys.grid(row=0, column=1, sticky="ns")
    shown = []

    def refill(*_):
        q = sv.get().strip().lower()
        lb.delete(0, "end")
        shown.clear()
        for i, n in options:
            if q and q not in n.lower() and q not in str(i):
                continue
            shown.append((i, n))
            lb.insert("end", f"{n}   ({i})")
            if i in chosen:
                lb.selection_set("end")

    def on_sel(*_):
        sel = {shown[idx][0] for idx in lb.curselection()}
        for i, _n in shown:
            (chosen.add if i in sel else chosen.discard)(i)
        if not multi and len(chosen) > 1:
            chosen.clear()
            chosen.update(sel if len(sel) == 1 else list(sel)[:1])

    lb.bind("<<ListboxSelect>>", on_sel)
    sv.trace_add("write", refill)
    refill()
    cnt = tk.StringVar()
    ttk.Label(top, textvariable=cnt, style="Hint.TLabel").grid(row=2, column=0, sticky="w", padx=10)
    result = {"v": None}
    btns = ttk.Frame(top)
    btns.grid(row=3, column=0, sticky="ew", padx=10, pady=10)

    def done(ok):
        if ok:
            on_sel()
            result["v"] = list(chosen)
        top.destroy()
    ttk.Button(btns, text="OK", command=lambda: done(True)).pack(side="right")
    ttk.Button(btns, text="Cancel", command=lambda: done(False)).pack(side="right", padx=6)
    top.protocol("WM_DELETE_WINDOW", lambda: done(False))
    top.geometry("380x460")
    se.focus_set()
    try:
        top.grab_set()
    except tk.TclError:
        pass
    root.wait_window(top)
    return result["v"]
