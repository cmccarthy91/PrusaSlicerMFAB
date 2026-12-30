#!/bin/sh
# SPDX-License-Identifier: AGPL-3.0-only
# Builds the command-only PrusaSlicer (no screen parts) from a PrusaSlicer 2.9 source folder.
# Needs cmake, ninja, a C++ compiler, autoconf, libtool, texinfo, libgmp-dev, libmpfr-dev and zlib1g-dev.
# Usage: build.sh SOURCE_FOLDER OUTPUT_FOLDER
set -eu
export LC_ALL=C.UTF-8
src=$(cd "$1" && pwd)
mkdir -p "$2"
out=$(cd "$2" && pwd)
jobs=${JOBS:-$(nproc)}
libraries="Blosc Boost CGAL CURL Cereal EXPAT Eigen JPEG LibBGCode NLopt NanoSVG OCCT OpenEXR OpenSSL OpenVDB PNG Qhull TBB heatshrink json z3"
targets=""
cmake -S "$src/deps" -B "$out/deps" -G Ninja -DCMAKE_BUILD_TYPE=Release \
    "-DPrusaSlicer_deps_PLATFORM_PACKAGES=GMP;MPFR" >"$out/deps-setup.log"
for name in $libraries; do
    # Some versions leave one out, and then there is nothing to build.
    if ninja -C "$out/deps" -t query "dep_$name" >/dev/null 2>&1; then targets="$targets dep_$name"; fi
done
# shellcheck disable=SC2086
CMAKE_BUILD_PARALLEL_LEVEL=$jobs ninja -C "$out/deps" -j "${DEP_JOBS:-2}" $targets
cmake -S "$src" -B "$out/slicer" -G Ninja -DCMAKE_BUILD_TYPE=Release -DSLIC3R_STATIC=ON -DSLIC3R_GUI=OFF \
    -DSLIC3R_BUILD_TESTS=OFF -DCMAKE_PREFIX_PATH="$out/deps/destdir/usr/local"
ninja -C "$out/slicer" -j "$jobs" PrusaSlicer OCCTWrapper  # the second one reads STEP files
