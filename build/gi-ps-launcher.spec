# PyInstaller spec for one-file builds of GI-PS-Launcher (run from launcher/build/):
#   pyinstaller --clean gi-ps-launcher.spec
# Produces:
#   Windows: dist/gi-ps-launcher.exe      (windowed GUI; no console window)
#            dist/gi-ps-launcher-cli.exe  (console: same program, for the CLI / wizard)
#   Linux:   build-appimage.sh (GIPSL_ONEDIR=1 one-dir build -> AppDir -> appimagetool) is the
#            release; plain `pyinstaller` here also gives a one-file dist/gi-ps-launcher.
#            Build on a system with tk so tkinter is bundled.
# Internal child processes re-invoke the binary itself (`--internal genshinmanager|forwarder`),
# so no Python is needed at runtime except for things that run external Python scripts
# (a profile's `python3 ...` build steps, the Linux security-file stand-in secsrv.py).
import os, sys
from PyInstaller.utils.hooks import collect_submodules

APP = os.path.abspath(os.path.join(SPECPATH, '..'))
sys.path.insert(0, APP)            # so collect_submodules finds the gipsl package
hidden = collect_submodules('gipsl') + ['tkinter', 'tkinter.ttk', 'tkinter.filedialog',
                                        'tkinter.messagebox', 'tkinter.scrolledtext']
# `--internal runpy` runs a patch repo's stdlib-only helper scripts (build steps, the Linux
# security-file stand-in) inside the frozen launcher: bundle what such scripts commonly import
hidden += ['runpy', 'argparse', 'json', 'hashlib', 'struct', 'shutil', 'ssl', 'socket',
           'socketserver', 'http.server', 'http.client', 'urllib.request', 'zipfile', 'tarfile',
           'gzip', 'base64', 'binascii', 'pathlib', 'tempfile', 'subprocess', 'threading',
           'select', 'selectors', 'datetime', 'logging', 'configparser', 'csv', 'io', 're']
# Pillow (optional): decodes the GUI background art (webp/jpeg). Bundled when the build
# interpreter has it (`pip install pillow`); without it the app falls back to the plain theme.
try:
    import PIL                                                      # noqa: F401
    hidden += ['PIL.Image', 'PIL.ImageTk', 'PIL._imagingtk', 'PIL._tkinter_finder', 'PIL.WebPImagePlugin',
               'PIL.JpegImagePlugin', 'PIL.PngImagePlugin']
    print('spec: Pillow', PIL.__version__, 'bundled (background art)')
except ImportError:
    print('spec: WARNING Pillow not installed - background art disabled in this build')

def analysis():
    return Analysis([os.path.join(APP, 'gi-ps-launcher.py')], pathex=[APP],
                    hiddenimports=hidden, datas=[], excludes=[], noarchive=False)

a = analysis()
pyz = PYZ(a.pure)
windows = sys.platform.startswith('win')
def prune_tcl_extensions(a):
    """Linux: the Tcl hook copies the whole system Tcl library dir, which on Arch contains a
    `graphviz -> ../graphviz/tcl` symlink; dependency analysis of those Tcl extensions then pulls
    in ~60 MB (libgvc, cairo/pango, gd, heif/aom/x265/...) that tkinter never loads. Drop the
    graphviz entries and keep only the binaries reachable (DT_NEEDED closure) from the rest."""
    import subprocess
    def dt_needed(path):     # direct DT_NEEDED only (bindepend.get_imports is ldd's transitive set)
        out = subprocess.run(['objdump', '-p', path], capture_output=True, text=True).stdout
        return [l.split()[1] for l in out.splitlines() if l.strip().startswith('NEEDED')]
    bad = lambda dest: dest.replace(os.sep, '/').startswith('_tcl_data/graphviz')
    a.datas = [e for e in a.datas if not bad(e[0])]
    # fontconfig/freetype always come from the host (AppImage excludelist convention): a bundled
    # copy is either the build host's (raises the glibc floor) or an old one that can't parse the
    # target's /etc/fonts. Not following them also drops their private deps (harfbuzz, png, ...).
    host_fonts = ('libfontconfig.so.1', 'libfreetype.so.6')
    bins = [e for e in a.binaries if not bad(e[0]) and os.path.basename(e[0]) not in host_fonts]
    by_name = {os.path.basename(e[0]): e for e in bins}
    roots = [e for e in bins if e[2] == 'EXTENSION' or os.path.basename(e[0]).startswith('libpython')
             or '/' in e[0].replace(os.sep, '/')]           # ext modules, libpython, files in subdirs
    keep, todo = set(), [e[0] for e in roots]
    while todo:
        dest = todo.pop()
        if dest in keep:
            continue
        keep.add(dest)
        for name in dt_needed(by_name.get(os.path.basename(dest), (0, dest))[1]):
            e = by_name.get(name)
            if e and e[0] not in keep:
                todo.append(e[0])
    dropped = sorted(e[0] for e in a.binaries if e[0] not in keep)
    print('prune_tcl_extensions: dropped', len(dropped), 'binaries:', ' '.join(dropped))
    # never bundle the build host's libmvec / C++ runtime: they need the host's (new) glibc, and
    # manylinux wheels (Pillow's libavif) expect libstdc++/libgcc_s from the target system
    host_only = ('libmvec.so.1', 'libstdc++.so.6', 'libgcc_s.so.1')
    a.binaries = [e for e in bins if e[0] in keep and os.path.basename(e[0]) not in host_only]


if os.environ.get('GIPSL_ONEDIR'):        # Linux AppImage: one-dir build, wrapped by build-appimage.sh
    if sys.platform.startswith('linux'):
        prune_tcl_extensions(a)
    exe = EXE(pyz, a.scripts, [], exclude_binaries=True, name='gi-ps-launcher', console=True,
              upx=False, strip=False)
    coll = COLLECT(exe, a.binaries, a.datas, name='gi-ps-launcher', upx=False, strip=False)
else:                                      # one-file (Windows .exe; plain Linux binary)
    exe = EXE(pyz, a.scripts, a.binaries, a.datas, [], name='gi-ps-launcher',
              console=not windows, upx=False, strip=False, icon=None)
if windows and not os.environ.get('GIPSL_ONEDIR'):
    b = analysis()
    exe_cli = EXE(PYZ(b.pure), b.scripts, b.binaries, b.datas, [], name='gi-ps-launcher-cli',
                  console=True, upx=False, strip=False)
