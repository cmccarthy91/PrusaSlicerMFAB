#!/bin/sh
# SPDX-License-Identifier: AGPL-3.0-only
# Packs a finished build with the service, the license and the address of its exact source.
# Usage: pack.sh BUILD_FOLDER SOURCE_COMMIT OUTPUT_FOLDER
set -eu
here=$(cd "$(dirname "$0")" && pwd)
root=$(dirname "$here")
commit=$2
mkdir -p "$3"
out=$(cd "$3" && pwd)
box="$out/mfab-slicer"
mkdir -p "$box/bin" "$box/profiles" "$box/resources"
cp "$1/slicer/src/prusa-slicer" "$1/slicer/src/OCCTWrapper.so" "$box/bin/"
strip "$box/bin/prusa-slicer" "$box/bin/OCCTWrapper.so"
# The slicer finds its data beside its program. Screen pictures, fonts and translations are left out.
cp -r "$root/resources/data" "$root/resources/profiles" "$box/resources/"
cp "$here/slicer_service.py" "$here/README.md" "$root/LICENSE" "$box/"
cp "$here"/profiles/*.ini "$here"/profiles/*.json "$box/profiles/"
echo "https://github.com/cmccarthy91/PrusaSlicerMFAB/tree/$commit" >"$box/SOURCE"
tar -C "$out" -czf "$out/mfab-slicer.tar.gz" mfab-slicer
rm -r "$box"
(cd "$out" && sha256sum mfab-slicer.tar.gz >mfab-slicer.tar.gz.sha256)
cat "$out/mfab-slicer.tar.gz.sha256"
