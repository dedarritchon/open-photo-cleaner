#!/bin/sh
set -eu
ROOT=$(CDPATH= cd -- "$(dirname "$0")/../.." && pwd)
OUT="$ROOT/src/phone_photo_cleaner/trash-helper.jar"
BUILD=$(mktemp -d)
trap 'rm -rf "$BUILD"' EXIT
ANDROID_JAR=${ANDROID_JAR:-/tmp/ppc-sdk/platforms/android-34/android.jar}
D8=${D8:-/tmp/ppc-d8/cmdline-tools/bin/d8}
javac -encoding UTF-8 -source 8 -target 8 -classpath "$ANDROID_JAR" -d "$BUILD" \
  "$ROOT/tools/trash_helper/TrashHelper.java"
"$D8" --min-api 30 --output "$BUILD" "$BUILD/phone_photo_cleaner/TrashHelper.class"
jar cf "$OUT" -C "$BUILD" classes.dex
echo "wrote $OUT"
