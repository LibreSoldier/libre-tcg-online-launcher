<p align="center"><img src="logo.png" width="160" alt="Libre's TCG Online Launcher logo"></p>

# Libre's TCG Online Launcher

A small server picker for the **Pokémon Trading Card Game Online** client (version **2.95.0.5815**).
Save the private servers you play on, see which ones are online, and switch between them with one click:
the launcher rewrites the connection lines of the game's `cake.cfg` and starts the game for you.

![Libre's TCG Online Launcher](Demo.png)

<sub>Once it finds your game, the window is titled "PTCGO Launcher" and uses the game's own icon.</sub>

> Fan-made project, not affiliated with The Pokémon Company, Nintendo, Creatures or GAME FREAK.
> It does **not** include the game. You need your own copy of the client. See [NOTICE.md](NOTICE.md).

## Features

- **Saved servers** with live status: 🟢 online · 🟠 starting · 🟡 partial · 🟣 not a PTCGO server · 🔴 offline · ⚪ unknown (you are offline)
- **Last Played** for each server
- **Ping** with signal bars, and the **country flag** of each server (see [Privacy](#privacy)), refreshed every 10 seconds
- **Offline warning** when your own internet connection is down
- **Fallback**: if the selected server is offline, connect to the next online one (order and members are configurable)
- **Automatic server name** (leave *Name* empty when saving and it is read from the server)
- **Share servers** as text (*Copy Info* / *Paste Info*) or as a `.cfg` file (*Import File* / *Export File*)
- **Settings**: finds the game automatically (or browse to it), with a read-only check of `cake.cfg`.
  On Linux you can choose the Wine build, prefix and environment variables.
- **Client patching**: some servers (such as PTCGO Revival) update the game files to their own build when you connect.
  The launcher marks them with ⚠ (hover for details), also flags servers whose update is misconfigured (the game would get
  stuck on its update screen), and puts the original game files back before you connect to any other server. No need to
  use the game's "reset client update" option first. The launcher never applies a server's patch itself: the game does.
  The game's updater reopens the game without the mods; the launcher tells you, and the next Connect loads them again.
- **Safe**: the original `cake.cfg` is backed up once (`cake.cfg.launcher-backup`) and can be restored from Settings

## Requirements

- To run from source: **Python 3.10 or newer** with Tk (standard library only, no extra packages)
- **Pokémon TCG Online 2.95.0.5815**, installed:
  - **Windows**: normal installation
  - **Linux**: in a Wine prefix (plain Wine or Lutris)
  - **macOS**: the `.app` (untested)

## Download

Get the latest version from the [Releases](../../releases) page:

| System | File | How to run |
|---|---|---|
| **Windows** | `LibreTCGOnlineLauncher-<version>-windows.zip` | Extract and run `LibreTCGOnlineLauncher.exe`. If SmartScreen warns about an unknown publisher, click **More info → Run anyway** (the executable is not code-signed). |
| **Linux** | `LibreTCGOnlineLauncher-<version>-linux.tar.gz` | Extract and run `./LibreTCGOnlineLauncher` |
| **macOS** | not available yet | run from source (below) |

No Python installation is needed for the executables.

## Run from source

| System | Setup | Run |
|---|---|---|
| **Windows** | Install Python from [python.org](https://www.python.org/downloads/windows/) and tick **"Add python.exe to PATH"** | Double-click `launcher_proto.py`, or `py launcher_proto.py` |
| **Linux** | Python is usually installed. If Tk is missing: `sudo apt install python3-tk` | `python3 launcher_proto.py` |
| **macOS** | Use the Python from [python.org](https://www.python.org/downloads/macos/) (the system Python's Tk is outdated) | `python3 launcher_proto.py` |

Keep `logo.png` next to `launcher_proto.py`.

## Usage

1. Open the launcher. It looks for the game automatically. If it isn't found, open **Settings…** and point it to the game
   folder, its `_Data` folder, the `.exe` or `cake.cfg`.
2. Add a server: fill in **hostname** (the URLs are suggested as `http://<host>:8000/`) and click **Save**,
   or use **Paste Info…** with the three lines a server owner gives you:
   ```
   hostname=203.0.113.10
   versionURL=http://203.0.113.10:8000/
   assetURL=http://203.0.113.10:8000/
   ```
3. Select a server and click **Connect**. Close the game first: it reads `cake.cfg` only at startup.

Each server has its own accounts. On most private servers the account is created the first time you log in.

## Privacy

To show a server's country, the launcher sends the server's IP address to [country.is](https://country.is)
once and keeps the answer in `geo.json`, then downloads the flag image from [flagcdn.com](https://flagcdn.com) into `flags/`.
These services also see your own IP address. Local and private addresses are never looked up.
To turn it off, untick **Show each server's country flag** in **Settings…**.
The ping is the time it takes to open a connection to the server's game port (or its web port if the game port is closed).
When none of your remote servers answers, the launcher checks your own connection by opening a connection
to 1.1.1.1 or 8.8.8.8 (port 443) and closing it right away, without sending any data.

## Where things are stored

| | Location |
|---|---|
| Servers, settings, country cache and flags | Windows `%APPDATA%\ptcgo-launcher` · macOS `~/Library/Application Support/ptcgo-launcher` · Linux `~/.config/ptcgo-launcher` |
| Copy of the original game files (for client patching) | `client-stock` in the folder above, made once while the game is unmodified |
| Backup of the original `cake.cfg` | next to `cake.cfg`, as `cake.cfg.launcher-backup` |

Once the game is found, the launcher shows the game's own icon, read from your installation and kept only on your computer.

## License

[GNU GPL v3.0 or later](LICENSE) © 2026 LibreSoldier. The logo text uses Orbitron (SIL Open Font License).
