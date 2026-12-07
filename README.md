# OpenExile

OpenExile is an open-source Linux companion for *Path of Exile 2*.

[Install OpenExile](#install-openexile) · [Download the latest preview](https://github.com/alderbyteworks/OpenExile/releases)

![OpenExile citadel overlooking a mountain valley](artwork/citadel.jpg)

**Pre-alpha.** We released this first build just before the *Path of Exile 2* 1.0 launch. Many of the features below are still in active development. Expect gaps in coverage and changes to how the tools work as we refine them.

**Game rules and use at your own risk.** We’ve made a good-faith effort to follow Grinding Gear Games’ Terms of Use and third-party tool rules. You’re responsible for how you use OpenExile. We provide it as is, without warranty. To the extent permitted by law, the authors and copyright holders disclaim liability for claims or losses arising from its use, including account restrictions or loss of game progress. [GGG Terms of Use](https://www.pathofexile.com/legal/terms-of-use-and-privacy-policy) · [GGG third-party tool rules](https://www.pathofexile.com/developer/docs) · [OpenExile license](LICENSE)

Our vision is to keep the things you learn about your character, your loot, and the market close at hand while you play. A vendor search you save in Act 1 should still be one shortcut away on your next character. When a promising item drops, you should be able to check its price, compare it with your gear, and get back to the map.

The native GTK 4 dashboard gives you room to plan between sessions. In game, a configurable selection wheel, keyboard shortcuts, and compact overlays put the tools you choose within reach. OpenExile is an independent fan project unaffiliated with Grinding Gear Games.

## Support OpenExile

Donation proceeds will be used to improve the app, build new features, and fix bugs. [Donate on Ko-fi](https://ko-fi.com/alderbyteworks).

## Install OpenExile

Pick one installation method.

| What you want | Use |
| --- | --- |
| Debian, Ubuntu, Mint, Fedora Workstation, openSUSE Tumbleweed, or Arch, including in-game integration | [Native package](#native-package) |
| The desktop dashboard on Bazzite, Fedora Atomic, or another x86_64 Linux system with Flatpak | [Flatpak desktop preview](#flatpak-desktop-preview) |
| A host install without sudo for the app itself | [Source archive](#source-archive) |

### Native package

1. Open [GitHub Releases](https://github.com/alderbyteworks/OpenExile/releases), expand **Assets** on the newest preview, and download the package named in your command below.
2. Open a terminal in the folder containing the download. For example, run `cd ~/Downloads` if you saved it there.
3. Run the command for your distribution. Your package manager installs the required dependencies. Keep Arch up to date with `sudo pacman -Syu` so it can resolve dependencies from its repositories.

| Distribution | Install command |
| --- | --- |
| Debian, Ubuntu, Linux Mint | `sudo apt install ./openexile-preview-debian.deb` |
| Fedora Workstation | `sudo dnf install ./openexile-preview-fedora.rpm` |
| openSUSE Tumbleweed | `sudo zypper install ./openexile-preview-opensuse.rpm` |
| Arch Linux | `sudo pacman -U ./openexile-preview-arch.pkg.tar.zst` |

Open **OpenExile** from your applications menu or run `poe2-multitool`. For game shortcuts, overlays, or screen scans, see [optional dependencies](#optional-dependencies).

### Flatpak desktop preview

Requires an **x86_64** (Intel or AMD) Linux system, [Flatpak](https://flatpak.org/setup/), and the GNOME 51 runtime. The bundle and runtime supply Python and GTK. The sandboxed preview is intended for the desktop dashboard.

Download **OpenExile-desktop-preview.flatpak** from the latest [release’s Assets](https://github.com/alderbyteworks/OpenExile/releases), then open a terminal in the download folder and run these commands.

```sh
flatpak remote-add --user --if-not-exists flathub https://flathub.org/repo/flathub.flatpakrepo
flatpak install --user flathub org.gnome.Platform//51
flatpak install --user ./OpenExile-desktop-preview.flatpak
```

If `flatpak info org.gnome.Platform//51` already finds the runtime, you can skip the first two commands. Open **OpenExile** from your applications menu or run `flatpak run local.poe2.Multitool`.

### Source archive

1. Download **OpenExile-preview.tar.gz** from the latest [release’s Assets](https://github.com/alderbyteworks/OpenExile/releases). Open a terminal in the download folder and extract it.

   ```sh
   tar -xzf OpenExile-preview.tar.gz
   cd OpenExile
   ```

2. Run `bash packaging/check-deps.sh`. If it reports missing **required** packages, use the command below for your distribution, then run the check again. The app needs system Python **3.10 or newer** with SQLite, PyGObject, GTK 4, pycairo, the GI Cairo bridge, NumPy, and Pillow. If you use a Python virtual environment, deactivate it before running the check or installer so they pick up the system packages.

   | Distribution | Required dependencies |
   | --- | --- |
   | Debian, Ubuntu, Linux Mint | `sudo apt install python3 python3-gi gir1.2-gtk-4.0 python3-cairo python3-gi-cairo python3-numpy python3-pil` |
   | Fedora Workstation | `sudo dnf install python3 python3-gobject gtk4 python3-cairo python3-numpy python3-pillow` |
   | openSUSE Tumbleweed | `sudo zypper install python3 python3-gobject python3-gobject-cairo typelib-1_0-Gtk-4_0 python3-cairo python3-numpy python3-Pillow` |
   | Arch Linux | `sudo pacman -S --needed python python-gobject gtk4 python-cairo python-numpy python-pillow` |

3. Run `bash packaging/install.sh` and open **OpenExile** from your applications menu. The launcher uses the extracted folder, so keep it in place. To install a separate copy under `~/.local/opt/poe2-multitool`, use `bash packaging/install.sh --copy`. To launch from a terminal, run `~/.local/bin/poe2-multitool`.

To remove the menu entry, launcher, and service while keeping your settings and data, run `bash packaging/install.sh --uninstall` from the extracted folder. If you used `--copy`, the installer prints the location of the app copy so you can remove it too.

### Optional dependencies

Install only the extras for the features you use. Package names below are for Debian, Ubuntu, and Mint. On other distributions, look for the named tool or library in your package manager. Run `bash packaging/check-deps.sh` from the extracted source archive to see which extras are detected.

| Feature | Extra tools |
| --- | --- |
| Game-session companion and desktop shortcut actions | GLib command-line tools for `gapplication` (`libglib2.0-bin`), and a systemd user session for the companion service |
| In-game selection wheel on compatible Wayland desktops | GTK 3 and GtkLayerShell (`gir1.2-gtk-3.0 gir1.2-gtklayershell-0.1`) |
| X11 or Gamescope shortcuts and game-window focus | Python Xlib and xdotool (`python3-xlib xdotool`). Native packages already require Python Xlib. |
| Game clipboard bridge | `wl-clipboard` for Wayland, or `xclip` or `xsel` for X11 |
| Screen scans | Tesseract and English OCR data (`tesseract-ocr tesseract-ocr-eng`), plus OpenCV (`python3-opencv`) for template matching |
| X11 screen capture for scans | Python Xlib (`python3-xlib`). ImageMagick (`imagemagick`) supplies the fallback capture tool. |
| Wayland screen capture for scans | `xdg-desktop-portal` and your desktop’s portal backend, such as `xdg-desktop-portal-kde` or `xdg-desktop-portal-gnome`. PipeWire stream capture also uses GStreamer tools and plugins (`gstreamer1.0-tools gstreamer1.0-pipewire gstreamer1.0-plugins-base gstreamer1.0-plugins-good`). |
| Path of Building engine download and calculations | Git and LuaJIT (`git luajit`) |
| Desktop keyring for saved tokens | A running Secret Service backend, such as GNOME Keyring or KWallet with Secret Service enabled. The optional `secret-tool` utility is provided by `libsecret-tools`. |

If you already run PoE2 in **nested Gamescope** and want automatic game attachment, enable the companion after installing a native package or using the source installer.

```sh
systemctl --user enable --now poe2-multitool.service
```

## Inside OpenExile

![OpenExile dashboard with the tool library and favourites sidebar](docs/images/dashboard.png)

| Switch regex groups | Edit a loot filter |
| --- | --- |
| ![Active regex group chooser with Campaign, General, Mercenary Campaign and Ritual Tablets](docs/images/regex-groups.png) | ![Loot filter editor showing socket rules and a preview of a rare item label](docs/images/loot-filter.png) |
| Press **Shift + backtick** to choose which group your numbered shortcuts use. | Select a rule and preview how its item label will appear before saving. |

| Read a guide | Customize the dashboard |
| --- | --- |
| ![Guide library with the beginner’s guide open and a section index on the right](docs/images/guide-library.png) | ![Appearance settings with a live dashboard preview and theme choices](docs/images/theme-editor.png) |
| Jump to a section of the beginner’s guide or browse guides by mechanic. | Compare themes in the live preview before applying one to your workspace. |

<details>
<summary><strong>Explore the artwork behind the six tool groups</strong></summary>

| Regex | Economy |
| --- | --- |
| ![An open grimoire lit by violet light](artwork/banners/regex.jpg) | ![An underground treasury with coins and a merchant’s balance](artwork/banners/economy.jpg) |
| **Crafting** | **Progression** |
| ![A torchlit forge and anvil](artwork/banners/crafting.jpg) | ![A traveller ascending a mountain stairway toward a shrine](artwork/banners/progression.jpg) |
| **Workspace** | **Community** |
| ![A scholar’s desk overlooking distant mountains](artwork/banners/workspace.jpg) | ![A market encampment with a notice board](artwork/banners/community.jpg) |

The project’s artwork notes describe how the banners, class portraits, and tool emblems were made. [Artwork notes](artwork/SOURCES.md)

</details>

## What you can do with OpenExile

- **Search vendors and stash tabs.** Build regex searches for campaign gear, vendors, waystones, tablets, and relics. Save them in named groups with ten numbered slots each. Press **Shift + backtick** (the key left of **1**) to pick the active group, then **Shift + 1** through **Shift + 0** to copy a slot. Paste it into the game search box. You can also copy an item's base name for a quick stash search.
- **Price loot and follow the market.** Check a copied item or currency stack, estimate the value of tracked inventory and stash items, and see when a price was last updated. Explore league trends, market heatmaps, and currency-flipping estimates. Save custom searches or open the official trade site with your item filters filled in.
- **Craft items and tune loot filters.** Inspect modifier tiers, simulate a craft against a target roll, compare costs, and look up instilling and anointment recipes. Scan Ritual rewards, rune rewards, Well of Souls choices, and revealed modifiers. Preview loot-label changes before installing a filter.
- **Plan characters and upgrades.** Import Path of Building builds, compare a dropped item with equipped gear, and prepare trade searches for upgrades. Explore classes, ascendancies, passive trees, and the Atlas. Follow campaign and alt-leveling routes, or look up gear progression, farming strategies, gambling, and strongholds in the guide library.
- **Keep a workspace for each session.** Pin a checklist over the game, sketch on a whiteboard, or time a run with splits from the game log. Beginner and Advanced modes have their own tabs and wheel layouts. Set favourites, remap shortcuts, change themes, and back up your settings and saved work.
- **Use community tools and optional services.** Create a player card, browse service and guild listings, share crafting sequences and hideout designs, or revisit reveal announcements by timestamp. Shared activity requires a configured community service. The optional AI assistant uses your own OpenRouter key for questions about builds and crafting.

**Preview availability.** The public release omits several game datasets and the inventory-title image used for detection. This limits offline pricing, data-driven builders, tree views, and automatic inventory hints. Screen scans require OCR support. In-game shortcuts and overlays depend on your desktop and game session.

## In-game input and trade

In a nested Gamescope session on Wayland, the game-session companion can show a small ember medallion at the top-right of the desktop output. Click it to open the selection wheel. The badge closes when the game detaches.

Copy an item in PoE2, then use Read clipboard, Ctrl+E, or paste its text into a tool. The stash base-name helper and regex presets copy text for you to paste. Screenshots require a scan action for each frame. Legacy automatic clipboard registration and wheel-click bindings are retired.

With PoE2 focused in the attached Gamescope session, hover an inventory item and press and release **Ctrl+Shift+E** for its quick price, or **Ctrl+E** for the full Price Checker. Each shortcut sends one Ctrl+C to the game and waits for a fresh copy. In desktop mode, copy the item manually and use **Read clipboard**. The quick card shows stack value, trend, volume, league and snapshot time when a price is available. **Search market** opens trade and **Close** dismisses the popup. The Wayland game badge shows the configured shortcuts beside the inventory header when it recognizes the English Inventory title. On Gamescope it samples a compositor screenshot after inventory controls are used and periodically checks the upper-right title area for other ways of opening the panel. Hover the badge or the dashboard wheel button to see the shortcuts at any time.

Tools opened by a shortcut or from the wheel appear in **overlay view**: one framed panel with the tool's name, without the dashboard sidebar and tabs. **Dashboard** in its title bar (or Ctrl+Space) opens the full dashboard; Esc or the close button hides the panel. Overlay shortcuts: **Ctrl+Caps Lock** Economy Overlay, **F3** Investment, Loot Filter and Build / Character unbound until you assign them under Settings, Hotkeys. Turn overlay view off with the `overlay_first` shell setting.

Price Checker and Quick Upgrade prepare your filters locally. Choose Search in browser to see listings on the official trade website. Economy estimates use poe.ninja, PoE2Scout, and dated local snapshots. Direct GGG network requests are disabled in the shared HTTP client, with one exception: item pictures are downloaded once from the static image CDN (`web.poecdn.com/gen/image`, `/image`) and kept in the local cache. The trade and currency-exchange APIs stay blocked.

### Walkthrough controls

| Task | In OpenExile |
|---|---|
| Check a reward | Open the Runeshape Combinations panel and press **F6**. Prices appear beside confirmed OCR rows. Open Rune Rewards to review uncertain matches or refresh prices. |
| Shop a vendor | Choose an act in **Vendor**. Act 4 starts an empty modifier selection with movement speed, minion levels and cast speed. Adjust the minimum rolls and save to a numbered slot. **Shift+4** copies slot 4. A brief in-game notice names the profile and preset. Press **Ctrl+V** in the vendor search. |
| Edit ground loot | Under **Loot Filter → Master filter**, scan visible labels or search for a base. Compare the current label and your preview side by side as you adjust visibility, text colour and size. Save the preference for reuse across filters. **Apply Master Override** opens the filter diff. Save, then choose **Use in PoE2**. With the game closed, this sets the filter for next launch. During play, close game chat and click **Use in PoE2** to send the switch or reload command to the game. If OpenExile cannot target the game window, it gives you the command to paste. To switch bases, choose a profile, preview it and select **Install filter**. |
| Compare gear | Import the character URL or PoB code. Under **Compare Item**, choose the build and gear set, then paste the copied item. The engine reports available Spirit after the swap. In **Build / Character**, the statistics panel lets you recalculate with a tree and configuration supplied by the build. |
| Simulate a target | In **Crafting → Simulate**, select the currency, modifier, minimum roll and trial count. Each trial starts from the same item and stops at its first hit or the cap. The median covers successful trials. Accepting an example adds its actual rolls and costs to the current craft. |
| Open trade searches | In **Item Trade Links**, choose a league and search by item or category. Left-click opens the search and hides the dashboard. Right-click keeps the dashboard open. Shift-click a unique for PoE2DB. Weapon level caps and weighted gear filters travel with the search URL. |

## The dashboard

Open the main menu in the header and choose **Beginner** or **Advanced**. Beginner puts campaign guidance, regex, loot filters, basic trade and valuation on a smaller wheel and filters the tool library, search and favourites. Its wheel uses action labels such as **Price an item** and **Shop a vendor**. Advanced opens the full catalogue, including crafting simulation, build comparison and investment analysis. Each mode remembers its workspace tabs and wheel layout. Advanced is the default.

- **Library** with every tool as a tile, grouped Regex / Workspace / Economy / Crafting / Progression /
  Community, each group page with its banner. Search filters by name, group and description. Every tool is
  available to everyone; there are no tiers or locks.
- **Favourites**: Add to favourites on any tool page; the Favourites view and wheel sector list them.
- **Workspace tabs**: Ctrl+T new tab, Ctrl+W close, Ctrl+Shift+T reopen, middle-click closes, Ctrl+PgUp/PgDn
  switch. Each tab has its own back/forward history (Alt+Left / Alt+Right or the arrows). Tabs and history
  are restored on the next start.
- **Header status**: global hotkey state, price league, Divine:Exalted ratio and the age
  of the price data (live / stale / bundled). Each chip opens the page that changes it.
- **Background mode** (Settings → General): closing hides the window, Ctrl+Space or the wheel brings it back,
  Menu → Quit exits. GTK 4 has no tray API; this replaces minimise-to-tray.
- **Themes** from Customize UI apply at start-up and live: theme, frame, wallpaper, text size, icon mode,
  tile order and hidden tiles.

## The selection wheel

Press `` ` `` (the key left of 1, bound by physical position) in game or click **Selection wheel**. Click a
sector or press its shortcut letter; the centre opens the dashboard; Left/Right and Enter work too; Escape
or `` ` `` closes. Settings → Selection wheel edits the layout: pick and reorder sectors in both rings (any
number; sector art and labels scale with the count; either ring may be empty), assign one-key shortcuts,
preview live, save. The layout is stored in settings and included in backups. Under a Wayland session with
a layer-shell compositor the wheel runs as a GTK 3 helper (`wheel_overlay.py`) above the game.

## Tools

| Group | Tools |
|---|---|
| Regex | Regex presets (profiles, slots, preset library), Campaign / Vendor / Waystone / Tablet / Relic builders, Regex overlay (quick-copy panel over the game) |
| Economy | Price Checker (Ctrl+E), Economy Overlay, PoE2MT.com Economy, Inventory Value (F10), Stash Overlay, Investment / currency flipping, Heatmap, Item Trade Links, Custom Trade Links |
| Crafting | Crafting simulator, Community Crafts, Instilling, Well of Souls (F8), Item Info, Rune Rewards (F6), Ritual Loot (F5), Loot Filter editor, Revealed Mods (F9) |
| Progression | Build / Character (PoB import), Quick Upgrade, Compare Item, Build Planner, Ascendancy picker (Shift+K), Atlas tree, Campaign Overlay, Alt Leveling, Farming, Gamble, Gear, Stronghold, Guide Library |
| Workspace | Field notes (pin over the game, Ctrl+Shift+X), Speedrun timer (auto-splits from Client.txt), Whiteboard, Keyboard map, Stash base-name search, Customize UI, OpenExile Tips, AI Assistant, Settings, Hotkeys, Backup and restore, Getting started tour |
| Community | Player Card, Service Board, MTX Hideouts, 1.0 Copium |

Every page shows explicit loading, empty, error and offline states. Without network, pages fall back to the
cache and then to bundled snapshots, always labelled with their date; a failed refresh keeps the last
good data on screen with its age.

## Settings

Settings (sidebar, header menu, or the Settings tile) has a search box and these sections:

- **General**: background mode, start hidden, restore tabs, the tour.
- **Hotkeys**: every command with its binding, backend status and conflicts (a banner with jump-to links);
  Change records a new chord, Reset restores the default, hold/toggle mode for the wheel. Changes apply at
  once. Commands also include regex slot copies (Shift+1…0 by default, then paste into the game search box) and the regex
  overlay toggle.
- **Selection wheel**: the layout editor above.
- **Game installation**: Steam (native, Flatpak, Snap), Heroic/Lutris/Bottles/Wine prefixes and custom
  prefixes; pick the installation that loot filters and the game log use; desktop capability report
  (shortcuts, overlay, layer-shell, Gamescope, portal, clipboard, input, capture, OCR, tray).
- **Economy & trade**: league (official and private), league list refresh, price data status and refresh,
  provider order.
- **AI assistant**: OpenRouter model, context length, system prompt, connection test. The key is read only
  from `OPENROUTER_API_KEY` in the environment or `.env` at the checkout root.
- **Community service**: local or remote community backend URL.
- **Backup & restore**: export one archive with settings (theme, tabs, wheel, tool options), the database and
  your files; import verifies it, makes a safety copy first and rolls back on failure.
- **Data & cache**: folder locations, sizes, HTTP cache clear/prune, Path of Building engine download.
- **About**: version, service status, the Windows settings reference captures.

Where things live: settings `~/.config/poe2-multitool/settings.json` (shortcuts in `shortcuts.json`, overlay
positions in `overlays.json`), user data and the SQLite database `~/.local/share/poe2-multitool/`, caches
`~/.cache/poe2-multitool/`, logs/state `~/.local/state/poe2-multitool/`.

## Connect to the game

`game-session.py` (installed as the `poe2-multitool.service` user unit) watches for PoE2 inside a nested
Gamescope session (Steam app 2694490), starts or reaches OpenExile with `attach-game <display>`, and the app
grabs its global shortcuts on that display. When the game exits it detaches. A game running directly on
the desktop needs no companion: the app's own shortcut backend (X11 grab, the GlobalShortcuts portal, or a
desktop shortcut running `gapplication action local.poe2.Multitool command '"price.check"'`) covers it.
Escape in the game-connected dashboard hides it and keeps the current workspace.

## Build the Linux preview packages

With nFPM on your PATH, run `python3 packaging/build-linux.py dist/linux` to build the source archive, native packages, and checksums. To build the x86_64 Flatpak separately, install the GNOME 51 runtime and Python with pip, then run `packaging/build-flatpak.sh dist/linux/OpenExile-desktop-preview.flatpak`.

## Develop on Windows (WSL)

WSL2 (Ubuntu 24.04) runs the app, the tests and headless screenshots. From Git Bash at the checkout root:

```sh
bash dev/wsl.sh "python3 -m pytest tests -q"                                   # all unit tests (offline)
bash dev/wsl.sh "python3 -m pytest tests/test_shell.py -q"                     # one file
bash dev/wsl.sh "dev/gui.sh python3 dev/smoke.py dev/screenshots/all"          # every page, headless, PNGs
bash dev/wsl.sh "dev/gui.sh python3 dev/smoke.py --only 'Settings,Home' dev/screenshots/shell"
bash dev/wsl.sh "dev/gui.sh python3 dev/ui_gallery.py"                         # widget kit gallery
```

From PowerShell: `.\dev\wsl.ps1 setup` (one-time packages), `.\dev\wsl.ps1` (open the dashboard on the
Windows desktop), `.\dev\wsl.ps1 smoke`.

`dev/smoke.py` points all four XDG directories at a throwaway folder, uses the file secret backend, skips the
tour, waits `SMOKE_SETTLE_MS` (1500 ms) per page plus up to `SMOKE_MAX_WAIT_MS` (8000 ms) while spinners run,
retries empty renders, and prints `ALL OK` or the tracebacks. `--ask "question"` also sends one AI Assistant
request; `POE2MT_SMOKE_SEED=module:function` seeds sample data. Useful variables: `POE2MT_NO_HOTKEYS=1`,
`POE2MT_NO_ONBOARDING=1`, `POE2MT_OFFLINE=1`, `POE2MT_LIVE=1` (live network tests). The game watcher and the
in-game wheel cannot be exercised under WSL.

Repository layout and rules for contributors: [docs/dev/BUILD-RULES.md](docs/dev/BUILD-RULES.md). Tool plug-ins
are `tools/<name>.py` with `KEYS` and `build(ctx, key)`; shared services are in `core/` with notes in
`docs/dev/*.md`.

## Project files

- [Implementation handoff](IMPLEMENTATION-HANDOFF.md) maps the work to the original catalog IDs.
- [Linux technical specification](Linux-Technical-Specification.md) and [feature inventory](Feature-Inventory.md)
  describe the parity target.
- [Asset sources](artwork/SOURCES.md) documents the dashboard and wheel illustrations.
- [Live captures](verification/) show milestones.
