"""Game library -> "Pack for mirror…": pack an installed game into a mirror version folder
(chunked 7z + INDEX + gameassets.cfg schema 3 with content hashes) in a SEPARATE output folder
(default: <game parent>/packed/). The game is only read — never changed or deleted. Shows the
content hash before (computed / recorded) and after (read back from the written
gameassets.cfg), and the overall progress (bytes, %, speed, ETA) like downloads. Cancel stops
cleanly; Pack again with the same output folder resumes."""
import os
import tkinter as tk
from tkinter import ttk

from .widgets import WrapLabel, path_field

LEVELS = [str(i) for i in range(10)]


class PackDialog:
    def __init__(self, app, game, version=""):
        self.app, self.c, self.game = app, app.c, game
        self.job = None
        d = self.c.pack_defaults(game)
        self.top = top = tk.Toplevel(app.root)
        top.title("Pack for mirror")
        top.transient(app.root)
        f = ttk.Frame(top, padding=12)
        f.pack(fill="both", expand=True)
        f.columnconfigure(1, weight=1)
        r = 0
        ttk.Label(f, text="Pack for mirror", font=("TkDefaultFont", 11, "bold")).grid(
            row=r, column=0, columnspan=3, sticky="w")
        r += 1
        WrapLabel(f, text="Prepares this install for a mirror the launcher's downloader "
                          "understands: chunked 7z archives + INDEX + gameassets.cfg (with the "
                          "content hash) in a separate folder. The game is only read — nothing "
                          "in it is changed or deleted. Patched files are packed as their stock "
                          "copies.", style="Hint.TLabel", minwrap=520).grid(
            row=r, column=0, columnspan=3, sticky="ew", pady=(2, 8))
        r += 1
        self.game_var = tk.StringVar(value=game)
        ttk.Label(f, text="Game").grid(row=r, column=0, sticky="w", padx=(0, 8))
        path_field(f, self.game_var, width=60).grid(row=r, column=1, columnspan=2, sticky="ew")
        r += 1
        self.version = tk.StringVar(value=version or d["version"])
        ttk.Label(f, text="Version").grid(row=r, column=0, sticky="w", padx=(0, 8), pady=3)
        ttk.Entry(f, textvariable=self.version, width=12).grid(row=r, column=1, sticky="w", pady=3)
        r += 1
        self.out = tk.StringVar(value=d["out_root"])
        ttk.Label(f, text="Output folder").grid(row=r, column=0, sticky="w", padx=(0, 8))
        ttk.Entry(f, textvariable=self.out).grid(row=r, column=1, sticky="ew")
        ttk.Button(f, text="Browse...", command=self.browse).grid(row=r, column=2, padx=(6, 0))
        r += 1
        self.dest = tk.StringVar()
        WrapLabel(f, textvariable=self.dest, style="Hint.TLabel", minwrap=520).grid(
            row=r, column=1, columnspan=2, sticky="ew")
        r += 1
        opts = ttk.Frame(f)
        opts.grid(row=r, column=1, columnspan=2, sticky="w", pady=6)
        ttk.Label(f, text="Compression").grid(row=r, column=0, sticky="w", padx=(0, 8))
        self.level = tk.StringVar(value="9")
        ttk.Combobox(opts, textvariable=self.level, values=LEVELS, width=3,
                     state="readonly").grid(row=0, column=0)
        ttk.Label(opts, text="(0 = store, 9 = smallest)   Chunk size").grid(row=0, column=1,
                                                                             padx=(6, 6))
        self.chunk = tk.StringVar(value="2G")
        ttk.Entry(opts, textvariable=self.chunk, width=8).grid(row=0, column=2)
        r += 1
        ttk.Label(f, text="Voice-overs").grid(row=r, column=0, sticky="nw", padx=(0, 8))
        lf = ttk.Frame(f)
        lf.grid(row=r, column=1, columnspan=2, sticky="w")
        self.langs = {}
        for i, l in enumerate(d["languages"]):
            v = tk.BooleanVar(value=True)
            ttk.Checkbutton(lf, text=l, variable=v).grid(row=0, column=i, sticky="w", padx=(0, 10))
            self.langs[l] = v
        if not d["languages"]:
            ttk.Label(lf, text="none installed", style="Hint.TLabel").grid(row=0, column=0)
        r += 1
        self.space = tk.StringVar()
        WrapLabel(f, textvariable=self.space, style="Hint.TLabel", minwrap=520).grid(
            row=r, column=1, columnspan=2, sticky="ew", pady=(4, 0))
        r += 1
        hf = ttk.LabelFrame(f, text="Content hash", padding=8)
        hf.grid(row=r, column=0, columnspan=3, sticky="ew", pady=8)
        hf.columnconfigure(1, weight=1)
        self.h_before = tk.StringVar()
        self.h_after = tk.StringVar(value="—")
        ttk.Label(hf, text="Game (before)").grid(row=0, column=0, sticky="w", padx=(0, 8))
        ttk.Entry(hf, textvariable=self.h_before, state="readonly", width=80).grid(
            row=0, column=1, sticky="ew")
        ttk.Button(hf, text="Compute", command=self.compute).grid(row=0, column=2, padx=(6, 0))
        ttk.Label(hf, text="Packed (after)").grid(row=1, column=0, sticky="w", padx=(0, 8),
                                                  pady=(4, 0))
        ttk.Entry(hf, textvariable=self.h_after, state="readonly", width=80).grid(
            row=1, column=1, sticky="ew", pady=(4, 0))
        self.h_note = tk.StringVar()
        WrapLabel(hf, textvariable=self.h_note, style="Hint.TLabel", minwrap=500).grid(
            row=2, column=1, columnspan=2, sticky="ew")
        r += 1
        pf = ttk.Frame(f)
        pf.grid(row=r, column=0, columnspan=3, sticky="ew")
        pf.columnconfigure(0, weight=1)
        self.bar = ttk.Progressbar(pf, mode="determinate", maximum=1000)
        self.bar.grid(row=0, column=0, sticky="ew")
        self.prog = tk.StringVar(value="not started")
        self.phase = tk.StringVar()
        ttk.Label(pf, textvariable=self.prog, font=("TkDefaultFont", 10, "bold")).grid(
            row=1, column=0, sticky="w", pady=(4, 0))
        WrapLabel(pf, textvariable=self.phase, style="Hint.TLabel", minwrap=500).grid(
            row=2, column=0, sticky="ew")
        r += 1
        bf = ttk.Frame(f)
        bf.grid(row=r, column=0, columnspan=3, sticky="ew", pady=(10, 0))
        self.close_btn = ttk.Button(bf, text="Close", command=self.close)
        self.close_btn.pack(side="right")
        self.cancel_btn = ttk.Button(bf, text="Cancel", command=self.cancel, state="disabled")
        self.cancel_btn.pack(side="right", padx=6)
        self.pack_btn = ttk.Button(bf, text="Pack", command=self.start, style="Accent.TButton")
        self.pack_btn.pack(side="right")
        top.protocol("WM_DELETE_WINDOW", self.close)
        for v in (self.out, self.version):
            try:
                v.trace_add("write", lambda *a: self.update_dest())
            except (AttributeError, tk.TclError):
                pass
        rec = self.c.recorded_hash(game)
        if rec and rec.get("content_hash"):
            self.h_before.set(rec["content_hash"])
            self.h_note.set(f"recorded ({rec.get('source') or 'earlier'}; "
                            f"{'modified' if rec.get('modified') else 'official files'}) — "
                            f"Compute re-checks it")
        else:
            self.h_before.set("not computed yet")
            self.h_note.set("Compute reads every game file once (it is also computed when "
                            "packing starts)")
        self.free = d["free"]
        self.update_dest()
        self.update_space()

    # ---- helpers
    def selected_langs(self):
        return [l for l, v in self.langs.items() if v.get()]

    def update_dest(self):
        out, ver = self.out.get().strip(), self.version.get().strip() or "<version>"
        self.dest.set(f"writes {os.path.join(out, ver, '')} and "
                      f"{os.path.join(out, 'gameassets-index.cfg')} — upload the output folder "
                      f"as-is to a static HTTPS host (see PACKING.txt)" if out else "")

    def update_space(self):
        from ..common import human
        try:
            total, est = self.c.pack_estimate(self.game, self.selected_langs(),
                                              int(self.level.get() or 9))
        except Exception as e:                       # stat errors: shown, not fatal
            self.space.set(f"size: {e}")
            return
        msg = (f"game data {human(total)}, archives about {human(est)}; {human(self.free)} "
               f"free on the output disk")
        if self.free < est:
            msg += " — WARNING: probably not enough space"
        self.space.set(msg)

    def browse(self):
        from tkinter import filedialog
        d = filedialog.askdirectory(parent=self.top, title="Output folder (outside the game)",
                                    initialdir=os.path.dirname(self.out.get()) or None)
        if d:
            self.out.set(d)
            self.update_dest()

    def _running(self):
        return self.job is not None and self.job.running

    # ---- actions
    def compute(self):
        if self._running():
            return
        self.h_before.set("computing ...")
        self.job = self.app.start_job("content hash", self.c.game_hash, self.game,
                                      on_done=self._hash_done)
        self.cancel_btn.configure(state="normal")

    def _hash_done(self, job):
        self.cancel_btn.configure(state="disabled")
        if job.ok and job.result:
            r = job.result
            self.h_before.set(r["content_hash"])
            self.h_note.set(f"{r['content_files']} game files; "
                            + ("MODIFIED vs pkg_version" if r.get("modified") else "official files")
                            + "".join(f"; {l} {h[:19]}…" for l, h in sorted(r["audio"].items())))
        else:
            self.h_before.set("not computed (" + (job.error or "failed") + ")")

    def validate(self):
        from ..common import VERSION_RE
        from ..pack import nested, parse_size
        out = self.out.get().strip()
        ver = self.version.get().strip()
        if not out:
            return "Choose an output folder."
        if ver and not VERSION_RE.match(ver):
            return f"Version {ver!r} is not X.Y.Z."
        try:
            chunk = parse_size(self.chunk.get())
        except Exception:
            return f"Chunk size {self.chunk.get()!r}: use e.g. 2G or 500M."
        if chunk <= 0:
            return "Chunk size must be > 0."
        if nested(self.game, out) or nested(self.game, os.path.join(out, ver or "x")):
            return ("The output folder must be outside the game folder (and must not contain "
                    "it). The default is a 'packed' folder next to the game.")
        return None

    def start(self):
        if self._running():
            return
        err = self.validate()
        if err:
            self.app.error("Pack for mirror", err)
            return
        from ..pack import parse_size
        langs = self.selected_langs()
        self.prog.set("starting ...")
        self.phase.set("")
        self.h_after.set("—")
        self.job = self.app.start_job(
            f"pack {self.version.get().strip() or self.game}", self.c.pack_game, self.game,
            self.out.get().strip(), self.version.get().strip() or None, int(self.level.get()),
            parse_size(self.chunk.get()), langs, on_done=self.done)
        self.job.overall_sink = self.show_overall
        self.pack_btn.configure(state="disabled")
        self.cancel_btn.configure(state="normal")

    def show_overall(self, info):
        from ..common import fmt_bytes_pair, fmt_eta
        self.bar.configure(value=int(info["pct"] * 10))
        txt = f"{fmt_bytes_pair(info['done'], info['total'])} — {info['pct']:.1f}%"
        if info.get("speed"):
            txt += f"   {info['speed'] / (1 << 20):.1f} MiB/s   ETA {fmt_eta(info.get('eta'))}"
        self.prog.set(txt)
        self.phase.set(" · ".join(x for x in (info.get("step"), info.get("phase")) if x))

    def done(self, job):
        self.pack_btn.configure(state="normal")
        self.cancel_btn.configure(state="disabled")
        if not job.ok or not job.result:
            self.prog.set("stopped" if job.error == "cancelled" else "failed")
            self.phase.set((job.error or "failed") + " — Pack again with the same output "
                                                      "folder resumes")
            self.pack_btn.configure(text="Resume")
            return
        res = job.result
        self.pack_btn.configure(text="Pack")
        self.bar.configure(value=1000)
        self.prog.set(f"finished: {res['out']}")
        self.phase.set("content hash re-checked; archives tested; INDEX, SHA256SUMS, "
                       "gameassets.cfg, CONTENT.txt and PACKING.txt written")
        after = self.c.packed_hash(res["out"]) or res["content"]["content_hash"]
        before = res["content"]["content_hash"]
        self.h_before.set(before)
        self.h_after.set(after)
        same = after == before
        self.h_note.set(("gameassets.cfg records the same hash ✓" if same else
                         "MISMATCH between the game and gameassets.cfg") + "; "
                        + ("MODIFIED vs pkg_version" if res["content"].get("modified")
                           else "official files")
                        + f". Upload {res['out_root']} as-is (PACKING.txt).")

    def cancel(self):
        if self._running():
            self.job.cancel()
            self.phase.set("cancelling ...")

    def close(self):
        if self._running():
            if not self.app.ask("Pack for mirror", "Packing is still running. Cancel it and "
                                                   "close? (Pack again later resumes.)"):
                return
            self.job.cancel()
        try:
            self.top.destroy()
        except tk.TclError:
            pass
