# GI-PS-Launcher — features & how it compares

GI-PS-Launcher is a **cross-platform (Linux + Windows) private-server launcher** for Genshin
Impact. It takes you from "nothing installed" to "in the world on a private server" in one app,
and can also host the server for you.

## What it does

**Game acquisition**
- Downloads a **clean game** from the official CDN **or** from mirrors.
- **Verifies** every file (md5 + size) against the official manifest.
- **Resumes** an interrupted download from exactly what's already on disk.
- **Auto-repairs** a corrupt download: re-fetches only the bad/missing files, then re-verifies.
- Detects an interrupted install and offers to **resume** it instead of treating it as complete.
- Shows download size and free-disk-space before fetching; refuses if there isn't room.

**Patching (the clean model)**
- **Patch-on-launch** from a *patch source* — a git repo with a `patcher.cfg`. The client is
  patched only for the launch and restored to stock afterward, so the install stays clean and the
  patch is reproducible and versioned. Nothing is hard-coded or baked in.
- Compatibility is checked against the selected install before you launch.

**Linux / Wine, handled for you**
- Downloads and manages the **Wine runner, prefix and DXVK** automatically — no manual Wine setup.
- Ships as a self-contained AppImage (and Windows `.exe`); **no system Python needed**.

**Hosting (optional)**
- **Build** a local server from a patch source's `[server]` section, or **add an existing** server
  folder. Start/stop it, watch its log, and use its console — all from the GUI.
- MongoDB is detected/managed for you.

**Co-op**
- **Passcode co-op**: host or join a friend's world with a shared code — no port-forwarding, no
  relay account, no login.

**Other**
- **Mirror tooling**: pack/repack an install into a mirror, index it.
- **Diagnostics** bundle for troubleshooting.
- Full **GUI** (Play / Game library / Patches / Local server / Settings) **and** a complete CLI.

## How it compares

| | **GI-PS-Launcher** | Cultivation | An Anime Game Launcher |
|---|---|---|---|
| Platforms | **Linux + Windows** | Windows | Linux |
| Purpose | **Private-server, end to end** | Private-server proxy/patch | Play the official game on Linux |
| Download + verify the game | **Yes** (official + mirrors, md5) | No (you bring the game) | Yes (official) |
| Resume + auto-repair downloads | **Yes** | — | Partial |
| Patch model | **Patch-on-launch, reverts to stock, git-sourced** | Runtime proxy + patch | Game patches (telemetry/fps), not private-server patch sources |
| Manages Wine/prefix/DXVK | **Yes, automatic** | n/a (Windows) | Yes |
| Host a server for you | **Yes (build/add, start/stop, console)** | No | No |
| Co-op (passcode) | **Yes** | No | No |
| Packaging | Self-contained AppImage / exe, no system Python | Windows app | AppImage/Flatpak |

**In short:** Cultivation is a Windows-side proxy-and-patch tool that assumes you already have the
game and host a server yourself. An Anime Game Launcher is a Linux launcher for the *official*
game. GI-PS-Launcher is the only one that does the **whole private-server flow** — fetch a clean
game, verify/repair it, patch it on launch, set up Wine, optionally host the server, and play
co-op — on **both** Linux and Windows, in one app.

*Names are trademarks of their respective projects; this comparison is a factual feature summary,
not an endorsement.*
