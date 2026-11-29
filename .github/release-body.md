## Vibechek {{TAG}}

ML-powered DJ library organizer. Two flavors:

### Desktop app (recommended for most users)

Download the installer for your platform:
- **Windows**: `.exe` (NSIS installer)
- **macOS**: `.dmg` (Apple Silicon)
- **Linux**: `.AppImage` or `.deb`

Includes the CLI as a bundled sidecar — nothing else to install.

> **macOS first launch (unsigned beta build):** these beta `.dmg`s are
> not yet notarized by Apple, so Gatekeeper will refuse the first open
> with a "Vibechek is damaged / can't be verified" message. To run it:
> right-click **Vibechek.app → Open → Open**, or clear the quarantine
> flag in Terminal:
> ```
> xattr -dr com.apple.quarantine /Applications/Vibechek.app
> ```
> You only need to do this once. Signed + notarized builds are planned
> for the stable release.

### CLI only

For headless / scripting use, grab the `vibechek-*-x64.{zip,tar.gz}`
archive, extract, and put the `vibechek` binary on your `PATH`.

### ML analysis (`vibechek analyze`)

**Windows desktop installer: nothing to set up.** The native
analysis engine is bundled and is the default — a fresh install
analyzes fully in-process (no WSL, no separate Python). WSL remains
available as a fallback for the `essentia_tf`/`onnx` engines — see
[docs/INSTALL.md](https://github.com/captinjack99/Vibechek/blob/main/docs/INSTALL.md).

Linux/macOS (and the Windows CLI zip): install Essentia separately:

```
pip install essentia-tensorflow
vibechek download-models
```
