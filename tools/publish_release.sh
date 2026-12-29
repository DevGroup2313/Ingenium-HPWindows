#!/bin/bash
# INGENIUM  |  Copyright (c) 2026 Yannie D. Forest. All rights reserved.
# NO LICENCE IS GRANTED. See LICENCE.txt.
#
# Puts finished apps on the repository's Releases page, under the one release
# "<app name> for <platform> (latest build)", replacing older copies of the
# same files.
#   tools/publish_release.sh <platform> <file> <name on the Releases page> [<file> <name> ...]
# The app's name comes from APP_NAME (the workflow reads it from app.json).
set -euo pipefail
if [ $# -lt 3 ] || [ $((($# - 1) % 2)) -ne 0 ]; then
  echo "usage: publish_release.sh <platform> <file> <name> [<file> <name> ...]" >&2
  exit 2
fi
PLATFORM="$1"; shift
TAG="latest"
APP="${APP_NAME:-Ingenium}"
# 28 December 2026: its name carries the version and the day of this build, so the newest build is seen as the newest at once.
_VF="${INGENIUM_VERSION:-${INGENIUM_BUILD:-}}"
_V=""; [ -z "$_VF" ] || _V=" $(printf '%s' "$_VF" | cut -d. -f1-2)"
_DAY="$(( 10#$(date -u +%d) )) $(LC_ALL=C date -u +%B) $(date -u +%Y)"
TITLE="$APP$_V for $PLATFORM (latest build, $_DAY)"
NOTES_FILE="${RUNNER_TEMP:-/tmp}/notes.md"
# 6.8: every branch publishes to this one release, so a build never replaces a newer one of the same platform: an older
# branch's build (its version is lower) is kept with its own run only. (The Forge's Fire APK was replaced so, 25 October 2026.)
HAVE="$(gh release view "$TAG" --json body --jq .body 2>/dev/null | sed -n 's/.*shows in About: \*\*\([^*]*\)\*\*.*/\1/p' | head -n 1 || true)"
# 6.9.1: a build number is <version>.<day>.<run>, and the version may have two parts (6.9) or three (6.9.1); to compare two
# builds, a two-part version is given a third part of 0, so 6.9.1.20261031.77 is seen as newer than 6.9.20261030.76.
norm_build() { printf '%s' "$1" | sed -E 's/^([0-9]+\.[0-9]+)\.([0-9]{8}\.[0-9]+)$/\1.0.\2/'; }
if [ -n "$HAVE" ] && [ -n "${INGENIUM_VERSION:-}" ] && [ "$HAVE" != "${INGENIUM_VERSION:-}" ] && [ "$(printf '%s\n%s\n' "$(norm_build "$HAVE")" "$(norm_build "${INGENIUM_VERSION:-}")" | sort -V | tail -n 1)" = "$(norm_build "$HAVE")" ]; then
  echo "::warning::The Releases page already has build $HAVE for $PLATFORM, newer than this build (${INGENIUM_VERSION:-}). It stays there; this build is kept with its run only."
  exit 0
fi

git tag -f "$TAG" "$GITHUB_SHA"
pushed=0; for i in 1 2 3; do if git push -f origin "refs/tags/$TAG"; then pushed=1; break; fi; sleep $((i * 10)); done   # 7.40: tried again
if [ "$pushed" != 1 ]; then
  echo "(the tag could not be moved, so the release stays where it is; the files are still replaced)"
  git tag -d "$TAG" > /dev/null 2>&1 || true
fi
if ! gh release view "$TAG" > /dev/null 2>&1; then
  gh release create "$TAG" --title "$TITLE" --notes "Building..." --latest \
    || { git fetch -q origin "refs/tags/$TAG:refs/tags/$TAG" 2>/dev/null || true; gh release view "$TAG" > /dev/null 2>&1; } \
    || { echo "::error::the release '$TAG' could not be made"; exit 1; }
fi
echo "### Published to Releases" >> "$GITHUB_STEP_SUMMARY"
# R74: files this build no longer makes (OBSOLETE, names separated by spaces)
# are taken off the release, so an old copy is never mistaken for a new one
for gone in ${OBSOLETE:-}; do
  if gh release delete-asset "$TAG" "$gone" -y > /dev/null 2>&1; then echo "* Removed the retired file $gone" >> "$GITHUB_STEP_SUMMARY"; fi
done
THIS_RUN=""
KEPT=""
while [ $# -gt 0 ]; do
  FILE="$1"; NAME="$2"; shift 2
  # 8.38: a model published beside the app (her choice of 6 December 2026) is the same file from build to build: when the
  # release already holds it at the same size it is not sent again, and it is never copied into each version's own release
  case "$NAME" in *.gguf)
    HAVE_SZ="$(gh release view "$TAG" --json assets --jq ".assets[] | select(.name == \"$NAME\") | .size" 2>/dev/null || true)"
    if [ -n "$HAVE_SZ" ] && [ "$HAVE_SZ" = "$(wc -c < "$FILE" | tr -d ' ')" ]; then
      echo "$NAME is on the release already, at the same size: not sent again"
      echo "* $NAME: on the release already" >> "$GITHUB_STEP_SUMMARY"
      THIS_RUN="$THIS_RUN$NAME"$'\n'
      continue
    fi ;;
  esac
  if [ "$(basename "$FILE")" != "$NAME" ]; then cp "$FILE" "${RUNNER_TEMP:-/tmp}/$NAME"; FILE="${RUNNER_TEMP:-/tmp}/$NAME"; fi
  ok=0
  for i in 1 2 3 4; do
    if gh release upload "$TAG" "$FILE" --clobber; then ok=1; break; fi
    echo "upload attempt $i failed; trying again"; sleep $((i * 20))
  done
  [ "$ok" = 1 ] || { echo "::error::$NAME could not be uploaded"; exit 1; }
  case "$NAME" in *.gguf) ;; *) KEPT="$KEPT$FILE"$'\n' ;; esac
  THIS_RUN="$THIS_RUN$NAME"$'\n'
  case "$NAME" in *-Setup.exe) SETUP_MB=$(( ($(wc -c < "$FILE") + 524288) / 1048576 )) ;; esac
  URL="https://github.com/${GITHUB_REPOSITORY}/releases/latest/download/${NAME}"
  echo "Published: $URL"
  echo "* [$NAME]($URL)" >> "$GITHUB_STEP_SUMMARY"
done

ALL="$( (gh release view "$TAG" --json assets --jq '.assets[].name' 2>/dev/null || true; printf '%s' "$THIS_RUN") | sed '/^$/d' | sort -u)"
# 29 December 2026: each Mac zip's size is read from the release itself (in GitHub's units, as its list of files shows them), with
# the room a Mac needs to unpack it: the zip, plus the app it unpacks, rounded up to the next half GB. Measured on 29 December
# 2026 from the zips' own lists of files: an app-only zip unpacks to 1.6 to 1.8 times its size (2.6 to 2.8 times in all with
# the zip) and a copy with models to about 1.23 times (2.23 in all), so the room is 2.9 or 2.4 times the zip. The notes had said "about 30 MB" for the app alone when it was about 450 MB, and named no room
# at all. A Mac without room fails the download in every browser, and Archive Utility then says "Error 640", which is macOS's code
# for "There isn't enough space" (NSFileWriteOutOfSpaceError); the owner met both on 29 December 2026.
SIZES="$(gh release view "$TAG" --json assets --jq '.assets[] | "\(.name)\t\(.size)"' 2>/dev/null || true)"
size_note() {
  local b; b="$(printf '%s\n' "$SIZES" | awk -F '\t' -v n="$1" '$1 == n { print $2; exit }')"
  [ -n "$b" ] || return 0
  awk -v b="$b" -v k="$1" 'BEGIN {
    if (b < 1000 * 1048576) d = sprintf("%d MB", int(b / 1048576 + 0.5)); else { d = sprintf("%.1f", b / 1073741824); sub(/\.0$/, "", d); d = d " GB" }
    f = (k ~ /-with-models\.zip$/) ? 2.4 : 2.9; r = b * f / 500000000; n = int(r); if (n < r) n++; if (n < 2) n = 2
    g = sprintf("%.1f", n * 0.5); sub(/\.0$/, "", g)
    printf ": about %s to download; unpacking it needs about %s GB of free space", d, g }'
}
{
  echo "$APP for $PLATFORM, built from \`${GITHUB_SHA:0:7}\` on branch \`${GITHUB_REF_NAME}\`."
  echo
  if [ -n "${INGENIUM_VERSION:-}" ]; then
    echo "The build number the app shows in About: **${INGENIUM_VERSION}**"
    echo
  fi
  echo "| File | What it is | How to install |"
  echo "| --- | --- | --- |"
  while IFS= read -r n; do
    [ -n "$n" ] || continue
    case "$n" in
      *-Mac-Intel.zip) echo "| **$n** | **Start here** for Intel Macs (macOS 13.3 or newer): the app alone$(size_note "$n"). The first time it opens, it downloads its two models (about 2 GB, once); a broken download carries on where it stopped. | Unzip it in Downloads (not in Applications) and drag the app to Applications. The first time, right-click it and choose Open (on macOS 15, open System Settings, Privacy and Security, and choose Open Anyway). MACOS_IF_BLOCKED.txt has the details. |" ;;
      *-Mac-Intel-with-models.zip) echo "| $n | The same Intel Mac app with its two models inside, for a Mac without internet$(size_note "$n"). | As above. |" ;;
      *-Mac-Apple-Silicon.zip) echo "| **$n** | **Start here** for Macs with Apple silicon (M1 and later, such as a Mac mini; macOS 13.3 or newer): the app alone$(size_note "$n"); its engine uses the graphics chip. The first time it opens, it downloads its two models (about 2 GB, once). | As for the Intel Mac. |" ;;
      *-Mac-Apple-Silicon-with-models.zip) echo "| $n | The same Apple silicon app with its two models inside, for a Mac without internet$(size_note "$n"). | As above. |" ;;
      *-Setup.exe) echo "| **$n** | **Start here** for Windows 10 and 11: the installer${SETUP_MB:+, about $SETUP_MB MB}. It needs nothing on the PC (no Python, no administrator password). The first time the app opens, it downloads its two models (about 2 GB, once). | Double-click it. If SmartScreen warns, choose More info, then Run anyway. It installs at once and puts ${APP} on the Desktop and in the Start menu; Settings, Apps can remove it. Run a newer one to update. |" ;;
      *-Windows-with-models.zip) echo "| $n | The same installer with Velox, its fast model, beside it (about 1 GB), for a PC without internet. Scriba's model is the .gguf file on this page. | Unzip it and double-click ${APP}-Setup.exe inside. |" ;;
      *.gguf) echo "| $n | A model of Ingenium's lineup as a file of its own (Scriba's, Qwen3.5 2B), for a computer without internet: the copy with the models carries Velox alone | Keep its name as it is. In Ingenium, open **Models**; under **Add a model**, click the box and choose this file. Ingenium uses the file where it is, so keep it there. With internet, Scriba can also be installed from Models without this file. |" ;;
      *.txt) echo "| $n | The licence of the .gguf model file on this page | Keep it with that file. |" ;;
      *-Windows-portable.zip) echo "| $n | ${APP}.exe, one file that needs no installing. It opens more slowly, because it unpacks itself each time. | Unzip it and double-click ${APP}.exe. It downloads its models the first time it opens. |" ;;
      *) echo "| $n | | |" ;;
    esac
  done <<< "$ALL"
  echo
  case "$PLATFORM" in
    Mac*) echo "**If the download or the unzipping fails:** Archive Utility's \"Error 640\" is macOS's code for \"There isn't enough space\", and a download that stops partway in every browser can have the same cause. See what is free in System Settings, General, Storage. Delete the half-finished download, empty the Bin, free some space and try again. Unzip in Downloads, then put the zip in the Bin once the app is in Applications."; echo ;;
    Windows*) echo "**If the download fails:** a download that stops partway in every browser can mean the PC is short of free space. See what is free in Settings, System, Storage. Delete the half-finished download, empty the Recycle Bin, free some space and try again."; echo ;;
  esac
  echo "The app runs its models on this computer with no connection. Each build was tested before it was published: the app's own engine answered a question with the built-in model."
} > "$NOTES_FILE"
# 7.40: GitHub's network can drop for a moment (7.39's Intel job: "Could not resolve host: github.com", then an i/o timeout on this
# last call, after both files were uploaded). Tried again with a pause; if it still fails, the files are published and only the notes
# wait for the next build, so the build is not marked failed for it.
ok=0
for i in 1 2 3 4; do
  if gh release edit "$TAG" --title "$TITLE" --notes-file "$NOTES_FILE" --latest; then ok=1; break; fi
  echo "the release notes could not be written (attempt $i); trying again"; sleep $((i * 15))
done
[ "$ok" = 1 ] || echo "::warning::The files are published, but the release notes could not be updated (GitHub did not answer). The next build writes them."

# 28 December 2026: the owner could not find the newest builds on GitHub ("the Ingenium new builds are still not on GitHub"). GitHub
# shows a release under the day it was first published: this one read 13 October for ten weeks, on the Releases page and on the
# repository's front page, while its files were replaced at every build. The first build of each day publishes it again (a draft for a
# moment, then published and marked the latest, as before), so the day shown is the newest build's. The links to its files
# (releases/download/latest/...) stay the same; for that moment they answer "not found".
RID="$(gh api "repos/$GITHUB_REPOSITORY/releases/tags/$TAG" --jq .id 2>/dev/null || true)"
PUB="$(gh api "repos/$GITHUB_REPOSITORY/releases/tags/$TAG" --jq .published_at 2>/dev/null || true)"
if [ -n "$RID" ] && [ "${PUB:0:10}" != "$(date -u +%Y-%m-%d)" ]; then
  if gh api -X PATCH "repos/$GITHUB_REPOSITORY/releases/$RID" -F draft=true > /dev/null 2>&1; then
    back=0
    for i in 1 2 3 4 5 6; do
      if gh api -X PATCH "repos/$GITHUB_REPOSITORY/releases/$RID" -F draft=false -f make_latest=true > /dev/null 2>&1; then back=1; break; fi
      echo "the release could not be published again (attempt $i); trying again"; sleep $((i * 5))
    done
    if [ "$back" = 1 ]; then
      echo "* The release \"$TITLE\" is shown under today's date" >> "${GITHUB_STEP_SUMMARY:-/dev/null}"
    else
      echo "::error::The release '$TAG' was left as a draft: on the Releases page, open it and press Publish release"; exit 1
    fi
  fi
fi

# 1 December 2026: each build is also kept under its own version. The one release "(latest build)" was the only one, and every build
# replaced its files, so an older build could no longer be had: installing "3.11" or "8.21" again gave the newest build. Now each version
# has a release of its own (tagged v<version>, such as v3.13), its files kept; it is never marked the latest, so the links to the latest
# build stay as they are.
VFULL="${INGENIUM_VERSION:-${INGENIUM_BUILD:-}}"
if [ -n "$VFULL" ] && [ -n "${KEPT:-}" ]; then
  VER="$(printf '%s' "$VFULL" | cut -d. -f1-2)"
  VTAG="v$VER"
  if ! gh release view "$VTAG" > /dev/null 2>&1; then
    gh release create "$VTAG" --target "$GITHUB_SHA" --title "$APP $VER for $PLATFORM" --latest=false \
      --notes "$APP $VER for $PLATFORM, built from \`${GITHUB_SHA:0:7}\`. These files stay here: install them to have $VER again. The newest build is always under \"$APP for $PLATFORM (latest build)\"." \
      || { sleep 10; gh release view "$VTAG" > /dev/null 2>&1; } || echo "::warning::the release $VTAG could not be made"
  fi
  if gh release view "$VTAG" > /dev/null 2>&1; then
    while IFS= read -r f; do
      [ -n "$f" ] || continue
      for i in 1 2 3; do gh release upload "$VTAG" "$f" --clobber && break; echo "upload to $VTAG, attempt $i failed"; sleep $((i * 15)); done
    done <<< "$KEPT"
    echo "* Kept as version $VER: https://github.com/${GITHUB_REPOSITORY}/releases/tag/$VTAG" >> "$GITHUB_STEP_SUMMARY"
  fi
fi
