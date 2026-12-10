# buckshot2mac

**Play Buckshot Roulette (and other Godot games) natively on your Mac.**

`buckshot2mac` takes the **Windows** (or Linux) release you downloaded from itch.io and turns it into a
native macOS app (`.app`). The app is a universal binary, so it runs on Apple Silicon and Intel Macs.
There is no Wine, CrossOver or emulation: the game runs on the official macOS build of the Godot engine.

[![CI](https://github.com/batorr/buckshot2mac/actions/workflows/ci.yml/badge.svg)](https://github.com/batorr/buckshot2mac/actions/workflows/ci.yml)
![macOS](https://img.shields.io/badge/platform-macOS-black?logo=apple)
![Python](https://img.shields.io/badge/python-3.9%2B-blue?logo=python&logoColor=white)
![Dependencies](https://img.shields.io/badge/dependencies-none-brightgreen)
![License](https://img.shields.io/badge/license-MIT-green)

> [!IMPORTANT]
> This repository contains **no game files** and never downloads any. It only converts a copy you
> already own. Don't share the `.app` or `.dmg` you build, because it contains the whole game.
> Get Buckshot Roulette on [itch.io](https://mikeklubnika.itch.io/buckshot-roulette) or
> [Steam](https://store.steampowered.com/app/2835570/).

## Why this works

Buckshot Roulette is made with the Godot engine. A Godot game has two parts:

- the **engine** (`Buckshot Roulette.exe`), which is platform-specific;
- the **game data** (`.pck`): scenes, scripts, textures and sounds. This part is platform-independent.

`buckshot2mac` pulls out the game data (from a separate `.pck` or from inside the `.exe`), reads exactly which
Godot version the game was built with, downloads the **official macOS engine** for that same version
(Godot export templates, MIT licensed), and combines the two into a `.app`.

**Which download should I pick?** The game data is the same in all of them, so any works. The Windows
zip is the better choice because the tool can also take the game's icon from it. For Buckshot Roulette
it turns the game's own icon (the bloody shell base) into a macOS-style one: a rounded square with a
brass rim, shadows and crisply upscaled pixel art. To keep the original icon unchanged, use
`--plain-icon`.

## Usage

Requirements: macOS and Python 3. Nothing else needs to be installed: the tool only uses the Python
standard library and tools that come with macOS. If `python3` is missing, run
`xcode-select --install`.

```bash
git clone https://github.com/batorr/buckshot2mac.git
cd buckshot2mac
```

### The easy way

1. Download the game from itch.io (Windows version, `.zip`).
2. Double-click `Convert.command`.
3. Drag the downloaded zip into the Terminal window, press Enter, then pick an image quality
   (HD or original retro).
4. The classic Mac installer window opens: drag **Buckshot Roulette** onto the **Applications**
   folder, then start the game from there. Eject the installer disk when you're done.

The installer is a disk image (`Buckshot Roulette.dmg`) placed next to the zip. You can delete it
after installing, or keep it to install the game again later.

> If macOS won't open the `.command` file, right-click it and choose **Open**, or run it from
> Terminal: `bash Convert.command`

### From Terminal

```bash
python3 buckshot2mac.py ~/Downloads/buckshot-roulette-windows.zip --hd --open
```

This puts `Buckshot Roulette.app` next to the zip and starts it. To get the installer window
instead, add `--dmg`.

Useful options:

| Option | What it does |
|---|---|
| `--hd` | sharp image at the display's native (Retina) resolution, instead of the game's 960×540 internal resolution |
| `--fill` / `--no-fill` | fill the display without black bars, or keep the original aspect ratio (fill is on by default for Buckshot Roulette) |
| `-o ~/Applications` | where to put the `.app` (or `.dmg`) |
| `--dmg` | make an installer disk image (`.dmg`) that opens as the classic drag-to-Applications window, instead of a bare `.app` |
| `--open` | launch the app when it's done (with `--dmg`: open the installer window) |
| `--name "My Game"` | app name (default: the game's own name) |
| `--plain-icon` | use the Windows icon as is, instead of the macOS-style version |
| `--templates PATH` | use local Godot templates (`.tpz`, `macos.zip` or a folder) instead of downloading |
| `--godot-version 4.2.1` | override the detected Godot version |
| `--debug-template` | use the debug engine: more error output in the console |
| `--overwrite` | replace an existing `.app` (or `.dmg`) with the same name that this tool didn't make |
| `--force` | continue despite warnings (e.g. native extensions) |
| `--keep-temp` | keep temporary files, for debugging |
| `--clear-cache` | delete downloaded templates |

Accepted input: `.zip`, `.tar.gz`, `.7z`, `.rar`, an extracted folder, an `.exe` / `.x86_64` with
embedded game data, a standalone `.pck`, and Inno Setup / NSIS installers (these need
`brew install innoextract` or `brew install sevenzip`).

### Other Godot games

The tool isn't limited to Buckshot Roulette. It works with most Godot 4 games, and Godot 3 support is
experimental. See [Limitations](#limitations) for what can't be converted.

## Display on a MacBook: aspect ratio and resolution

Buckshot Roulette is 16:9, but MacBook displays are 16:10 (on notched models the full-screen area
below the notch is also about 16:10). So the original game gets black bars at the top and bottom.

- **Fill (on by default)**: the image adapts to the display's real aspect ratio, so it fills the screen
  without bars on every Apple Silicon MacBook (Air 13"/15", Pro 14"/16"). The 3D scene keeps the
  same vertical framing and loses about 5% on each side. The menu, the table, the health display
  and the item area have been tested and are fully visible. To turn it off: `--no-fill`.

  The game's fade and loading layers have a fixed 16:9 size, so in fill mode they would leave a strip
  uncovered at the bottom. To fix this, the converter adds a small helper script (`buckshot2mac_fit.gd`)
  to the game data, which stretches full-screen overlay layers to the whole display at runtime.
  Images are scaled proportionally, so the loading ring stays round. Overlays with transparent edges
  and text (such as the "Consume pills?" prompt) are left alone, so their buttons stay where they
  belong. Godot 4 games only.
- **HD (`--hd`)**: by default the game renders at 960×540 and upscales that. In HD mode the 3D image
  is rendered at the display's native resolution, which is much sharper. The retro color-reduction
  and dithering post-effects are kept, just finer. Measured at about 57% load on one CPU core on an
  M4 Pro.

These settings are written into the game's own `project.binary` inside the `.pck`. All other game
data stays unchanged.

## What exactly does it do?

1. Unpacks the input and finds the Godot game data.
2. Locates the files inside the pack, verifying them with md5. If the data was embedded in the
   `.exe`, it writes it out as a standalone `.pck` (rewriting the internal offsets, not the data).
3. Reads the exact engine version from the executable (e.g. `4.1.1.stable.official`).
4. From GitHub (`godotengine/godot-builds`, then `godotengine/godot`), downloads **only the macOS
   part** (~90–100 MB) of the ~1 GB template package using HTTP Range requests. The template is
   cached in `~/Library/Caches/buckshot2mac/`. If a matching Godot template is already installed on the
   Mac, that one is used.
5. Assembles the `.app`: engine + `Contents/Resources/<name>.pck` + `Info.plist` + icon. The icon is
   taken from the game's `.exe`. For Buckshot Roulette it is restyled for macOS using the drawing
   APIs built into macOS (AppKit via `osascript`), so nothing needs to be installed.
6. Signs it ad hoc (`codesign -s -`) and does a test run of the engine (`--version`).
7. With `--dmg`, it wraps the app in a compressed disk image with a link to the Applications
   folder. The window layout (background with an arrow, icon positions, no toolbar) is written
   straight into the image's `.DS_Store` file, so Finder isn't scripted and no permission prompt
   appears. The background follows the Mac's light or dark appearance at build time, so Finder's
   icon labels stay readable.

## Limitations

- **Encrypted PCK**: if the developer encrypted the game data, the official engine can't load it.
  The tool detects this and tells you.
- **C# (.NET) Godot games** are not supported. The tool detects this.
- **GDExtension / native plugins** (e.g. Steam integration): Windows `.dll` files can't be used on
  macOS. The tool warns you, and you can still try with `--force`.
- If the game uses a custom-built engine, the tool warns you. It usually still works.

## Troubleshooting

- **"… is running right now. Quit the game …"**: the converter won't replace the app while the game is
  running, because the game keeps reading from the `.pck` and would crash. Quit the game and run the
  converter again.
- **The app still shows the Godot icon**: Finder and the Dock cache app icons. The converter
  refreshes this cache when it builds the app, but if an old icon still sticks, move the app to
  another folder and back, or log out and in again.
- **Graphics glitches or a black screen**: try the compatibility (OpenGL) renderer (Godot 4.x):
  ```bash
  "Buckshot Roulette.app/Contents/MacOS/Buckshot Roulette" --rendering-method gl_compatibility
  ```
- **`Identifier "Steam" not declared` errors in the log (Buckshot Roulette)**: this is normal. The
  itch.io release contains the Steam version's game data but runs on the official Godot engine without
  Steam, so the Windows itch.io release prints the same errors. Only the Steam features
  (achievements, leaderboards) don't work.
- **Detailed log**: start the game from Terminal as shown above, without the extra option. If that's
  not enough, rebuild it with `--debug-template`.
- **"… can't be opened because Apple cannot check it for malicious software"**: right-click the app
  and choose **Open**. If that doesn't help: `xattr -cr "Buckshot Roulette.app"`.
- **Save files**: `~/Library/Application Support/Godot/app_userdata/Buckshot Roulette/`

## Development

Everything lives in a single file, [`buckshot2mac.py`](buckshot2mac.py), with no third-party dependencies. The
unit tests build small synthetic Godot packs, so they need no game files:

```bash
python3 -m unittest discover -s tests -v
```

## Related projects

- [zeriaxdev/buckshot-roulette-mac](https://github.com/zeriaxdev/buckshot-roulette-mac) builds a Mac
  version from the **Steam** copy, ported to Godot 4.4 with GodotSteam, so online multiplayer and
  achievements work. Use it if you own the game on Steam and want the Steam features.
- `buckshot2mac` works from the DRM-free **itch.io** download, keeps the game on the exact engine version
  it was built with, needs no Steam and no build tools, and works with other Godot games too.

## Legal

This project contains no game data and doesn't download any. It only lets you make a macOS version
of your own, purchased copy for yourself. Don't distribute the finished `.app` or `.dmg`, because it
contains the game. Buckshot Roulette is made by Mike Klubnika. This project is not affiliated with the developer
or publisher.

The Godot engine is MIT licensed. `buckshot2mac` itself is released under the [MIT License](LICENSE).
