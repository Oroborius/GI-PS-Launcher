#!/bin/sh
# Linux release: PyInstaller one-dir build wrapped into an AppImage.
#
# Python: by default a pinned python-build-standalone (PBS) CPython from
#   https://github.com/astral-sh/python-build-standalone/releases — built against an old glibc
#   (the bundled ELFs need GLIBC <= 2.17) and shipping its own Tcl/Tk, so the AppImage runs on
#   old distros and without a system Tk. The tarball is downloaded once, checked against the
#   sha256 pinned below, extracted to $PBS_DIR, and gets a venv with PyInstaller $PYI_VERSION
#   and Pillow $PILLOW_VERSION (its manylinux_2_28 wheel raises the glibc floor to 2.28).
#   PBS's Tk has no Xft (bitmap "fixed" fonts only), so build-tk-xft.sh rebuilds the same Tk 9.0.4
#   with Xft inside a pinned Debian 10 rootfs (bubblewrap, no root) and its libtcl9tk9.0.so plus the
#   buster libXft/libXrender/libX11 are overlaid onto the PBS lib dir
#   (stamp file .tk-xft in the PBS tree; a different/removed overlay re-extracts PBS first).
#   First run needs bwrap and network (Docker Hub, archive.debian.org, sourceforge); ~3 min.
#   fontconfig/freetype come from the host at runtime (see build-tk-xft.sh). The overlay also
#   carries buster's libz.so.1 (Pillow links the system one). TK_XFT=0: stock PBS Tk and no libz
#   overlay - the build host's libz then gets bundled (on glibc >= 2.36 hosts it needs
#   GLIBC_ABI_DT_RELR, which the floor check below warns about).
#   A distro python3 (PYTHON=python3, needs `pip install pyinstaller pillow` and the tk package) also
#   works, but the AppImage then requires that distro's glibc or newer (Arch: 2.4x).
# appimagetool: on PATH or in $APPIMAGETOOL — from https://github.com/AppImage/appimagetool
#   (releases: appimagetool-x86_64.AppImage; chmod +x it). Not downloaded by this script.
# Output: dist/GI-PS-Launcher-<version>-x86_64.AppImage
# Overrides (env): PYTHON (interpreter with PyInstaller; skips PBS), PBS_DIR (default
#   ~/.cache/gipsl-linbuild/pbs), DISTPATH / WORKPATH (PyInstaller dirs, default dist / work),
#   OUT (AppImage path, default as above).
#   Without FUSE, run with APPIMAGE_EXTRACT_AND_RUN=1 (passed through to appimagetool).
# Portable mode inside an AppImage keeps config/ and data/ next to the .AppImage file
# (create an empty file named 'portable' there); otherwise XDG dirs are used.
set -e
cd "$(dirname "$0")"

PBS_TAG=20261110
PBS_PY=3.14.10
PBS_FILE="cpython-$PBS_PY+$PBS_TAG-x86_64-unknown-linux-gnu-install_only_stripped.tar.gz"
PBS_SHA256=c2ff2e97422f5d3896a16e0317fd212ba977bbf2688d93a6f7a03d817506bd30
PYI_VERSION=6.22.3
PILLOW_VERSION=13.0.0     # decodes the GUI background art (optional at runtime, bundled here)

pbs_python() {       # prints the PBS venv python, setting it up on first use (messages -> stderr)
    dir=${PBS_DIR:-${XDG_CACHE_HOME:-$HOME/.cache}/gipsl-linbuild/pbs}
    home="$dir/cpython-$PBS_PY-$PBS_TAG"
    venv="$dir/venv-$PBS_PY-$PBS_TAG"
    want=none                                       # Xft Tk overlay wanted (see header)
    if [ "${TK_XFT:-1}" != 0 ]; then
        tkout="$dir/../tkxft/out-$(sha256sum build-tk-xft.sh | cut -c1-12)"
        [ -f "$tkout/libtcl9tk9.0.so" ] || sh build-tk-xft.sh "$tkout" >&2
        want=$(cd "$tkout" && sha256sum * | sha256sum | cut -c1-16)
    fi
    have=$(cat "$home/.tk-xft" 2>/dev/null || echo none)
    if [ "$have" != "$want" ] && [ "$have" != none ]; then
        echo "PBS tree has a different Tk overlay ($have) - re-extracting" >&2; rm -rf "$home"
    fi
    if [ ! -x "$home/python/bin/python3" ]; then
        mkdir -p "$dir/dl"
        tgz="$dir/dl/$PBS_FILE"
        if [ ! -f "$tgz" ]; then
            url="https://github.com/astral-sh/python-build-standalone/releases/download/$PBS_TAG/$(printf %s "$PBS_FILE" | sed 's/+/%2B/')"
            echo "downloading $url" >&2
            curl -fL --retry 3 -o "$tgz.part" "$url" >&2
            mv "$tgz.part" "$tgz"
        fi
        got=$(sha256sum "$tgz" | cut -d' ' -f1)
        if [ "$got" != "$PBS_SHA256" ]; then
            echo "SHA256 mismatch for $tgz: $got (want $PBS_SHA256)" >&2
            rm -f "$tgz"; exit 1
        fi
        rm -rf "$home.tmp"; mkdir -p "$home.tmp"
        tar -xzf "$tgz" -C "$home.tmp"
        rm -rf "$home"; mv "$home.tmp" "$home"
    fi
    if [ "$want" != none ] && [ "$(cat "$home/.tk-xft" 2>/dev/null)" != "$want" ]; then
        cp "$tkout"/* "$home/python/lib/"
        echo "$want" > "$home/.tk-xft"
        echo "overlaid Xft Tk from $tkout onto $home/python/lib" >&2
    fi
    if [ ! -x "$venv/bin/python" ] || ! "$venv/bin/python" -I -c "import PyInstaller, PIL, sys; sys.exit(PyInstaller.__version__ != '$PYI_VERSION' or PIL.__version__ != '$PILLOW_VERSION')" 2>/dev/null; then
        [ -x "$venv/bin/python" ] || "$home/python/bin/python3" -I -m venv "$venv" >&2
        "$venv/bin/python" -I -m pip install -q "pyinstaller==$PYI_VERSION" "pillow==$PILLOW_VERSION" >&2
    fi
    "$venv/bin/python" -I -c "import tkinter, ssl, sqlite3, compression.zstd, PIL.ImageTk" >&2
    echo "$venv/bin/python"
}

PYI_LIBPATH=${LD_LIBRARY_PATH:-}
if [ -n "$PYTHON" ]; then PY=$PYTHON; else
    PY=$(pbs_python)
    # PyInstaller resolves the overlaid libs' own deps (libXft -> libXrender, Pillow -> libz ...)
    # by search path: make it find the buster copies in the PBS lib dir, not the build host's.
    # Only for the PyInstaller run (appimagetool etc. must keep using the host's libs).
    PYI_LIBPATH="$(dirname "$(readlink -f "$(dirname "$PY")/python3")")/../lib${PYI_LIBPATH:+:$PYI_LIBPATH}"
fi
echo "building with $PY ($($PY -c 'import sys; print(sys.version.split()[0])'))"
DISTPATH=${DISTPATH:-dist}
WORKPATH=${WORKPATH:-work}
VER=$($PY -c 'import sys; sys.path.insert(0, ".."); import gipsl; print(gipsl.__version__)')
TOOL=${APPIMAGETOOL:-$(command -v appimagetool || true)}
[ -n "$TOOL" ] || { echo "appimagetool not found: get it from https://github.com/AppImage/appimagetool/releases and set APPIMAGETOOL=/path/to/it"; exit 1; }
$PY -c 'import tkinter' 2>/dev/null || echo "WARNING: tkinter missing — the AppImage will only have the CLI/wizard"
LD_LIBRARY_PATH=$PYI_LIBPATH GIPSL_ONEDIR=1 $PY -m PyInstaller --clean --noconfirm --distpath "$DISTPATH" --workpath "$WORKPATH" gi-ps-launcher.spec
OUT=${OUT:-$DISTPATH/GI-PS-Launcher-$VER-x86_64.AppImage}
APPDIR=$WORKPATH/AppDir
rm -rf "$APPDIR"
mkdir -p "$APPDIR/usr/bin" "$APPDIR/usr/share/applications" "$APPDIR/usr/share/icons/hicolor/scalable/apps"
cp -a "$DISTPATH/gi-ps-launcher/." "$APPDIR/usr/bin/"
cp gi-ps-launcher.desktop "$APPDIR/" ; cp gi-ps-launcher.desktop "$APPDIR/usr/share/applications/"
cp gi-ps-launcher.svg "$APPDIR/" ; cp gi-ps-launcher.svg "$APPDIR/usr/share/icons/hicolor/scalable/apps/"
# appimagetool wants a PNG (.DirIcon / <Icon>.png); render one from the SVG if a converter exists
if command -v rsvg-convert >/dev/null; then rsvg-convert -w 256 -h 256 gi-ps-launcher.svg -o "$APPDIR/gi-ps-launcher.png"
elif command -v magick >/dev/null; then magick -background none gi-ps-launcher.svg -resize 256x256 "$APPDIR/gi-ps-launcher.png"
else ln -s gi-ps-launcher.svg "$APPDIR/.DirIcon"; fi
cat > "$APPDIR/AppRun" <<'RUN'
#!/bin/sh
HERE="$(dirname "$(readlink -f "$0")")"
exec "$HERE/usr/bin/gi-ps-launcher" "$@"
RUN
chmod +x "$APPDIR/AppRun"
# glibc floor: the newest GLIBC_x.y symbol version any bundled ELF needs (informational)
if command -v objdump >/dev/null; then
    syms=$(find "$APPDIR/usr/bin" -type f -exec sh -c 'head -c4 "$1" | grep -q ELF && objdump -T "$1"' _ {} \; 2>/dev/null)
    floor=$(printf %s "$syms" | grep -o 'GLIBC_[0-9][0-9.]*' | sort -uV | tail -1)
    echo "glibc floor of the bundle: ${floor:-unknown}"
    # DT_RELR-packed libs (built on glibc >= 2.36 distros) need this marker version, which the
    # GLIBC_x.y scan above doesn't see
    if printf %s "$syms" | grep -q GLIBC_ABI_DT_RELR; then
        echo "WARNING: a bundled ELF needs GLIBC_ABI_DT_RELR (glibc >= 2.36) - a build-host library slipped in:"
        find "$APPDIR/usr/bin" -type f -exec sh -c 'head -c4 "$1" | grep -q ELF && objdump -T "$1" 2>/dev/null | grep -q GLIBC_ABI_DT_RELR && echo "  $1"' _ {} \;
    fi
fi
mkdir -p "$(dirname "$OUT")"
# APPIMAGE_RUNTIME=/path/to/runtime-x86_64: use a local type2 runtime (offline builds); else
# appimagetool downloads it
ARCH=x86_64 "$TOOL" ${APPIMAGE_RUNTIME:+--runtime-file "$APPIMAGE_RUNTIME"} "$APPDIR" "$OUT"
ls -l "$OUT"
