"""Apply a background-derived palette (see ..background.derive_palette) to ttk ('clam' base) and
to the classic Tk widgets (Text, Listbox, Canvas, dialogs) — live, so it can change when the
background finishes loading."""
import tkinter as tk

from ..background import rgb_, with_lightness, hex_


def _shade(h, dl):
    """#hex with its HLS lightness shifted by dl."""
    import colorsys
    r, g, b = (c / 255 for c in rgb_(h))
    hh, l, s = colorsys.rgb_to_hls(r, g, b)
    return hex_(with_lightness(rgb_(h), max(0.0, min(1.0, l + dl)), s))


def apply_palette(root, style, p):
    """Configure every ttk style the GUI uses + option-database defaults + existing tk widgets."""
    try:
        if style.theme_use() != "clam" and "clam" in style.theme_names():
            style.theme_use("clam")
    except (tk.TclError, TypeError):
        pass
    hover, press = _shade(p["raised"], 0.06), _shade(p["raised"], 0.10)
    acc_hover = _shade(p["accent"], 0.06)
    c = style.configure
    c(".", background=p["surface"], foreground=p["fg"], fieldbackground=p["field"],
      bordercolor=p["border"], darkcolor=p["surface"], lightcolor=p["surface"],
      troughcolor=p["base"], selectbackground=p["select"], selectforeground=p["select_fg"],
      insertcolor=p["fg"], arrowcolor=p["fg"], focuscolor=p["accent"])
    style.map(".", foreground=[("disabled", p["muted"])], background=[("disabled", p["surface"])])
    c("TFrame", background=p["surface"])
    c("Bg.TFrame", background=p["base"])
    c("Panel.TFrame", background=p["surface"], bordercolor=p["border"])
    c("TLabel", background=p["surface"], foreground=p["fg"])
    c("Hint.TLabel", background=p["surface"], foreground=p["muted"])
    c("Title.TLabel", background=p["surface"], foreground=p["accent"],
      font=("TkHeadingFont", 13, "bold"))
    c("TButton", background=p["raised"], foreground=p["fg"], bordercolor=p["border"],
      lightcolor=p["raised"], darkcolor=p["raised"], padding=(10, 4))
    style.map("TButton", background=[("disabled", p["surface"]), ("pressed", press),
                                     ("active", hover)],
              foreground=[("disabled", p["muted"])],
              bordercolor=[("focus", p["accent"])])
    c("Accent.TButton", background=p["accent"], foreground=p["accent_fg"],
      lightcolor=p["accent"], darkcolor=p["accent"], bordercolor=p["accent"], padding=(18, 6),
      font=("TkDefaultFont", 11, "bold"))
    style.map("Accent.TButton", background=[("disabled", p["raised"]), ("pressed", p["accent"]),
                                            ("active", acc_hover)],
              foreground=[("disabled", p["muted"])], lightcolor=[("active", acc_hover)],
              darkcolor=[("active", acc_hover)])
    c("Tabish.TButton", padding=(12, 2))
    c("TNotebook", background=p["base"], bordercolor=p["border"],
      padding=(8, 6, 8, 0), tabmargins=(0, 0, 0, 0),
      lightcolor=p["surface"], darkcolor=p["surface"])
    c("TNotebook.Tab", background=p["base"], foreground=p["muted"], padding=(14, 6),
      bordercolor=p["border"], lightcolor=p["base"], darkcolor=p["base"], focusthickness=0)
    style.map("TNotebook.Tab",
              padding=[("selected", (14, 6))],
              background=[("selected", p["surface"]), ("active", p["raised"])],
              foreground=[("selected", p["fg"]), ("active", p["fg"])],
              bordercolor=[("selected", p["accent"]), ("active", p["border"])],
              lightcolor=[("selected", p["surface"]), ("active", p["raised"])],
              darkcolor=[("selected", p["surface"]), ("active", p["raised"])])
    for s in ("TEntry", "TCombobox"):
        c(s, fieldbackground=p["field"], foreground=p["fg"], insertcolor=p["fg"],
          bordercolor=p["border"], lightcolor=p["field"], darkcolor=p["field"],
          background=p["raised"], arrowcolor=p["fg"], padding=3)
        style.map(s, fieldbackground=[("readonly", p["field"]), ("disabled", p["surface"])],
                  foreground=[("disabled", p["muted"]), ("readonly", p["fg"])],
                  bordercolor=[("focus", p["accent"])], lightcolor=[("focus", p["field"])],
                  background=[("active", hover), ("pressed", press)],
                  selectbackground=[("readonly", "!focus", p["field"]), ("focus", p["select"])],
                  selectforeground=[("readonly", "!focus", p["fg"]), ("focus", p["select_fg"])])
    c("Treeview", background=p["field"], fieldbackground=p["field"], foreground=p["fg"],
      bordercolor=p["border"], lightcolor=p["field"], darkcolor=p["field"])
    style.map("Treeview", background=[("selected", p["select"])],
              foreground=[("selected", p["select_fg"])])
    c("Treeview.Heading", background=p["raised"], foreground=p["fg"], bordercolor=p["border"],
      lightcolor=p["raised"], darkcolor=p["raised"], padding=(4, 3))
    style.map("Treeview.Heading", background=[("active", hover)])
    for s in ("Vertical.TScrollbar", "Horizontal.TScrollbar", "TScrollbar"):
        c(s, background=p["raised"], troughcolor=p["base"], bordercolor=p["base"],
          arrowcolor=p["fg"], lightcolor=p["raised"], darkcolor=p["raised"], gripcount=0)
        style.map(s, background=[("active", hover), ("pressed", press)])
    for s in ("Horizontal.TProgressbar", "TProgressbar"):
        c(s, background=p["accent"], troughcolor=p["field"], bordercolor=p["border"],
          lightcolor=p["accent"], darkcolor=p["accent"])
    c("TCheckbutton", background=p["surface"], foreground=p["fg"],
      indicatorbackground=p["field"], indicatorforeground=p["accent"], upperbordercolor=p["border"],
      lowerbordercolor=p["border"])
    style.map("TCheckbutton", background=[("active", p["surface"])],
              indicatorbackground=[("pressed", p["raised"]), ("selected", p["field"])])
    c("TLabelframe", background=p["surface"], bordercolor=p["border"], lightcolor=p["surface"],
      darkcolor=p["surface"])
    c("TLabelframe.Label", background=p["surface"], foreground=p["accent"],
      font=("TkDefaultFont", 10, "bold"))
    c("TPanedwindow", background=p["base"])
    c("Sash", sashthickness=7, background=p["base"], lightcolor=p["border"],
      bordercolor=p["base"], gripcount=12)

    # classic Tk widgets: future ones via the option database, existing ones by walking
    o = root.option_add
    for pat, val in (("*Text.background", p["field"]), ("*Text.foreground", p["fg"]),
                     ("*Text.insertBackground", p["fg"]),
                     ("*Text.selectBackground", p["select"]),
                     ("*Text.selectForeground", p["select_fg"]),
                     ("*Text.highlightThickness", 0),
                     ("*Listbox.background", p["field"]), ("*Listbox.foreground", p["fg"]),
                     ("*Listbox.selectBackground", p["select"]),
                     ("*Listbox.selectForeground", p["select_fg"]),
                     ("*Listbox.highlightThickness", 0),
                     ("*TCombobox*Listbox.background", p["field"]),
                     ("*TCombobox*Listbox.foreground", p["fg"]),
                     ("*TCombobox*Listbox.selectBackground", p["select"]),
                     ("*TCombobox*Listbox.selectForeground", p["select_fg"]),
                     ("*Toplevel.background", p["surface"]),
                     ("*Dialog*background", p["surface"]), ("*Dialog*foreground", p["fg"]),
                     ("*Canvas.background", p["surface"])):
        o(pat, val)
    try:
        root.configure(background=p["base"])
    except tk.TclError:
        pass
    _walk(root, p)


def _walk(w, p):
    for ch in w.winfo_children():
        try:
            cls = ch.winfo_class()
            if cls == "Text":
                ch.configure(background=p["field"], foreground=p["fg"], insertbackground=p["fg"],
                             selectbackground=p["select"], selectforeground=p["select_fg"],
                             highlightthickness=0)
            elif cls == "Listbox":
                ch.configure(background=p["field"], foreground=p["fg"],
                             selectbackground=p["select"], selectforeground=p["select_fg"],
                             highlightthickness=0)
            elif cls == "Canvas" and not getattr(ch, "keep_background", False):
                ch.configure(background=p["surface"])
            elif cls == "Toplevel":
                ch.configure(background=p["surface"])
        except tk.TclError:
            pass
        _walk(ch, p)
