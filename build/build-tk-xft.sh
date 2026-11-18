#!/bin/sh
# Builds an anti-aliased (Xft) Tk for the Linux AppImage, against an old glibc. Called by
# build-appimage.sh; usable on its own:  sh build-tk-xft.sh <outdir>
#
# Why: python-build-standalone's Tk 9.0.4 is built without Xft, so it only has X core bitmap
# fonts ("fixed": ugly, no em dash). This script rebuilds the SAME Tk 9.0.4 with --enable-xft
# and the same flags PBS uses (shared, threads, no zipfs), inside a Debian 10 "buster" root
# filesystem (glibc 2.28 = the floor Pillow's manylinux_2_28 wheel already sets), and collects
# the libXft/libXrender/libX11 it links to from that rootfs. build-appimage.sh then replaces PBS's
# lib/libtcl9tk9.0.so with it (same soname; _tkinter is unchanged, Tk reaches Tcl through stubs,
# PBS's libtcl9.0.so and tcl/tk script dirs stay) and drops the libs next to it, so PyInstaller
# bundles these buster copies (not the build host's).
# fontconfig + freetype are deliberately NOT bundled (the spec excludes them; AppImage excludelist
# convention): an old bundled fontconfig (2.13) can't parse current distros' /etc/fonts
# (dozens of "invalid attribute 'xsi:nil'" / "unknown element reset-dirs" errors on every start,
# broken sans-serif/monospace aliases) and can't read their font caches. The host's
# libfontconfig.so.1 / libfreetype.so.6 (ABI-stable sonames, present on any desktop) are used.
#
# No root/containers needed: the rootfs is the official Docker Hub `debian:buster` amd64 layer
# (pinned by its sha256 blob digest, fetched anonymously from the registry), entered with
# bubblewrap in a user namespace (fake uid 0) with the host network; apt installs pinned package
# versions from archive.debian.org. Tcl/Tk tarballs are checked against the sha256s PBS pins in
# its pythonbuild/downloads.json (tag 20261110). Nothing on the host system is modified.
# Needs: bwrap, curl, python3 (only for parsing the registry token), tar, sha256sum.
# Cache: $GIPSL_LINBUILD (default ~/.cache/gipsl-linbuild)/{rootfs,tkxft}.
set -e
OUT=${1:?usage: build-tk-xft.sh <outdir>}
C=${GIPSL_LINBUILD:-${XDG_CACHE_HOME:-$HOME/.cache}/gipsl-linbuild}

TK_VERSION=9.0.4
TCL_SHA256=d0aed49230bc02a65c1e0229e65f34590a4b037ec40d546f32573b467f7551ea
TK_SHA256=d7a146d2917eb8b5cc95276dbf0e3d03c7464d2b19c1675357857c989301dbb4
# debian:buster, linux/amd64 (manifest sha256:2a0c1b9175adf759420fe0fbd7f5b449038319171eb76554bb76cbe172b62b42)
ROOTFS_LAYER=sha256:3892befd2c3f36ceb247ba7d906de12601d69b806597e65c4c837cf3d93df119
APT_PKGS="build-essential=12.6 pkg-config=0.29-6 libc6-dev=2.28-10+deb10u4
 libx11-dev=2:1.6.7-1+deb10u4 libx11-6=2:1.6.7-1+deb10u4 libxft-dev=2.3.2-2 libxft2=2.3.2-2
 libfontconfig1-dev=2.13.1-2 libfontconfig1=2.13.1-2 libfreetype6-dev=2.9.1-3+deb10u3
 libfreetype6=2.9.1-3+deb10u3 libxext-dev=2:1.3.3-1+b2 zlib1g-dev=1:1.2.11.dfsg-1+deb10u2"

command -v bwrap >/dev/null || { echo "build-tk-xft: bwrap (bubblewrap) is required" >&2; exit 1; }
R=$C/rootfs/buster
if [ ! -f "$R/.gipsl-ready" ]; then
    mkdir -p "$C/rootfs/dl"
    tgz=$C/rootfs/dl/buster-rootfs.tar.gz
    if ! echo "${ROOTFS_LAYER#sha256:}  $tgz" | sha256sum -c --quiet 2>/dev/null; then
        echo "build-tk-xft: fetching debian:buster rootfs layer $ROOTFS_LAYER" >&2
        tok=$(curl -fsSL "https://auth.docker.io/token?service=registry.docker.io&scope=repository:library/debian:pull" \
              | python3 -I -c 'import sys, json; print(json.load(sys.stdin)["token"])')
        curl -fsSL --retry 3 -H "Authorization: Bearer $tok" -o "$tgz.part" \
             "https://registry-1.docker.io/v2/library/debian/blobs/$ROOTFS_LAYER"
        echo "${ROOTFS_LAYER#sha256:}  $tgz.part" | sha256sum -c --quiet
        mv "$tgz.part" "$tgz"
    fi
    rm -rf "$R"; mkdir -p "$R"
    tar -xzf "$tgz" -C "$R" --no-same-owner --exclude='dev/*'
    printf '%s\n' 'deb http://archive.debian.org/debian buster main' \
        'deb http://archive.debian.org/debian-security buster/updates main' > "$R/etc/apt/sources.list"
    printf '%s\n' 'Acquire::Check-Valid-Until "false";' 'APT::Sandbox::User "root";' \
        > "$R/etc/apt/apt.conf.d/99gipsl"
fi
mkdir -p "$C/tkxft/dl"
for f in "tcl$TK_VERSION-src.tar.gz $TCL_SHA256" "tk$TK_VERSION-src.tar.gz $TK_SHA256"; do
    set -- $f
    if ! echo "$2  $C/tkxft/dl/$1" | sha256sum -c --quiet 2>/dev/null; then
        curl -fL --retry 3 -o "$C/tkxft/dl/$1.part" "https://prdownloads.sourceforge.net/tcl/$1"
        echo "$2  $C/tkxft/dl/$1.part" | sha256sum -c --quiet
        mv "$C/tkxft/dl/$1.part" "$C/tkxft/dl/$1"
    fi
done

sandbox() {   # run a command inside the rootfs; $C is mounted at /work
    bwrap --unshare-user --uid 0 --gid 0 --bind "$R" / --proc /proc --dev /dev --tmpfs /tmp \
        --ro-bind /etc/resolv.conf /etc/resolv.conf --bind "$C" /work \
        --setenv PATH /usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin \
        --setenv HOME /root --setenv DEBIAN_FRONTEND noninteractive --setenv LC_ALL C "$@"
}
if [ ! -f "$R/.gipsl-ready" ]; then
    # first dpkg run fails configuring fontconfig-config under the fake root; a retry succeeds
    sandbox sh -c "apt-get update && { apt-get install -y --no-install-recommends $(echo $APT_PKGS) \
                   || dpkg --configure -a; } && dpkg --configure -a && apt-get clean"
    touch "$R/.gipsl-ready"
fi

sandbox sh -es "$TK_VERSION" <<'INNER'
V=$1; B=/work/tkxft/build-$V
rm -rf "$B"; mkdir -p "$B"; cd "$B"
tar --no-same-owner -xzf /work/tkxft/dl/tcl$V-src.tar.gz; tar --no-same-owner -xzf /work/tkxft/dl/tk$V-src.tar.gz
cd "$B/tcl$V/unix"
CFLAGS="-O2 -fPIC" ./configure --prefix=/opt/tk --enable-shared --enable-threads --disable-zipfs >configure.log
make -j"$(nproc)" binaries >make.log     # lib + stub lib (tclConfig.sh is from configure); no bundled pkgs
cd "$B/tk$V/unix"
CFLAGS="-O2 -fPIC" LDFLAGS='-Wl,--as-needed' \
    ./configure --prefix=/opt/tk --with-tcl="$B/tcl$V/unix" --enable-shared --enable-threads \
    --disable-zipfs --disable-rpath --enable-xft --disable-xss >configure.log
grep -q 'checking whether to use xft... yes' configure.log || { echo "Tk configure: no Xft" >&2; exit 1; }
make -j"$(nproc)" libtcl9tk$(echo $V | cut -d. -f1-2).so >make.log
INNER

V2=$(echo $TK_VERSION | cut -d. -f1-2)
rm -rf "$OUT.tmp"; mkdir -p "$OUT.tmp"
cp "$C/tkxft/build-$TK_VERSION/tk$TK_VERSION/unix/libtcl9tk$V2.so" "$OUT.tmp/"
# the X11/Xft part of the new Tk's shared-library closure, copied from the rootfs under its
# sonames. glibc and the fontconfig/freetype stack come from the host (see above), and so does
# libxcb.so.1 (+ libXau/libXdmcp): PyInstaller never bundles libxcb (its dylib exclude list).
KEEP='libXft.so.2 libXrender.so.1 libX11.so.6'
sandbox sh -c "ldd /work/tkxft/build-$TK_VERSION/tk$TK_VERSION/unix/libtcl9tk$V2.so" \
  | awk '$2 == "=>" && $3 ~ /^\// {print $1, $3}' \
  | while read -r so path; do case " $KEEP " in *" $so "*) cp -L "$R$path" "$OUT.tmp/$so";; esac; done
for so in $KEEP; do [ -f "$OUT.tmp/$so" ] || { echo "build-tk-xft: $so not in Tk's closure" >&2; exit 1; }; done
# Pillow's manylinux wheel links the system libz.so.1 (not vendored); without a copy here
# PyInstaller bundles the build host's, which on current distros needs GLIBC_ABI_DT_RELR (2.36)
cp -L "$R/lib/x86_64-linux-gnu/libz.so.1" "$OUT.tmp/libz.so.1"
nm -D "$OUT.tmp/libtcl9tk$V2.so" | grep -q ' U XftFontOpen' || { echo "built Tk lacks Xft" >&2; exit 1; }
rm -rf "$OUT"; mv "$OUT.tmp" "$OUT"
echo "build-tk-xft: $(ls "$OUT" | tr '\n' ' ')" >&2
