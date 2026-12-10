#!/bin/bash
# Double-click to run: asks for the game file, builds the macOS app and opens the
# classic installer window, where the game is dragged into the Applications folder.
cd "$(dirname "$0")" || exit 1
echo "=== Buckshot Roulette (Godot) → macOS converter ==="
echo

if ! command -v python3 >/dev/null 2>&1; then
  echo "python3 was not found. Install the Xcode Command Line Tools:  xcode-select --install"
  read -r -p "Press Enter to close..." _
  exit 1
fi

if [ $# -gt 0 ]; then
  f="$1"
else
  echo "Drag the zip you downloaded from itch.io (or the extracted game folder) here, then press Enter:"
  read -r f
fi
# Strip the quotes / backslash escapes Terminal adds to a dragged-in path
f="$(printf '%s' "$f" | sed -e 's/[[:space:]]*$//' -e "s/^'\(.*\)'\$/\1/" -e 's/^"\(.*\)"$/\1/' -e 's/\\\(.\)/\1/g')"

echo
echo "Image quality:"
echo "  1) HD – sharp, at the display's native (Retina) resolution   [default]"
echo "  2) Original retro – 960×540 internal resolution, pixelated"
read -r -p "Choice (1/2, Enter = 1): " q
extra=(--hd)
[ "$q" = "2" ] && extra=()

python3 ./buckshot2mac.py "$f" "${extra[@]}" --dmg --open
status=$?
echo
read -r -p "Press Enter to close..." _
exit $status
