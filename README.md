# System Updater

A cross-platform update script for Linux and macOS that keeps your system packages, developer tools, and Docker containers up to date in a single run. It defaults to auto-yes mode, supports interactive confirmation, skips unavailable tools gracefully, and ends with a clear summary of completed tasks, pending actions (like reboots), and any failures.

## What It Updates

- **Linux**: System packages on Ubuntu/Debian (`apt`), Fedora/RHEL (`dnf`), Arch (`yay`/`pacman`), and Omarchy (`omarchy`), plus Snap, Flatpak, and firmware (`fwupdmgr`). On Fedora/RHEL, also checks for services and reboots required after updates.
- **macOS**: macOS software updates, Homebrew (formulae & casks), Mac App Store (`mas`), Ruby Gems, npm, and Oh My Zsh.
- **Developer Tools (Linux & macOS)**: `pip3`, Vim plugins (Vundle & vim-plug), VS Code / VS Code Insiders extensions, Tmux plugins (TPM), and user-local AI agent CLIs (`agy`, `claude`, `codex`, `gemini`, `opencode`, and local npm `copilot`; system/Homebrew installs are left untouched).
- **Docker (Linux & macOS)**: Pulls Docker Compose images, restarts only containers affected by updates, and cleans up dangling images.

## Installation

### Homebrew (macOS / Linux)
```bash
brew tap waynelloyd/system-updater
brew install system-updater
```

### Manual Installation
Requires **Python 3.6+** and **PyYAML** (automatically installed with Homebrew):

```bash
curl -fsSL https://raw.githubusercontent.com/waynelloyd/homebrew-system-updater/refs/heads/main/system-updater.py -o system-updater
chmod +x system-updater
sudo mv system-updater /usr/local/bin/
pip3 install PyYAML>=6.0
```

## Usage

```bash
# Run all updates (auto-yes is the default)
system-updater

# Run with confirmation prompts
system-updater -i

# Skip specific tasks
system-updater --skip-os-updates --skip-firmware
system-updater --skip-docker-pull --skip-docker-prune

# Disable emoji icons and use plain ASCII labels
system-updater --no-emoji
```

### Command Line Options

| Option | Description |
| --- | --- |
| `-i, --interactive` | Prompt before applying updates |
| `--skip-os-updates` | Skip OS package updates |
| `--skip-snap` | Skip Snap updates (Linux) |
| `--skip-flatpak` | Skip Flatpak updates (Linux) |
| `--skip-firmware` | Skip firmware updates (Linux) |
| `--skip-pip` | Skip Python `pip` updates |
| `--skip-vscode` | Skip VS Code / Insiders extension updates |
| `--skip-ai-agents` | Skip user-local AI agent CLI updates |
| `--skip-vim` | Skip Vim plugin updates (Vundle & vim-plug) |
| `--skip-tmux` | Skip Tmux plugin updates (TPM) |
| `--skip-omz` | Skip Oh My Zsh updates (macOS) |
| `--skip-docker-pull` | Skip Docker Compose image pulls and restarts |
| `--skip-docker-prune` | Skip Docker cleanup |
| `--apply-firmware` | Automatically apply firmware updates without prompting (Linux) |
| `--service-restart` | Automatically restart services needing restart without prompting (Fedora/RHEL) |
| `--no-emoji` | Disable emoji icons in output and use plain ASCII labels instead |
| `--configure` | Launch interactive configuration wizard |
| `--print-config` | Show effective configuration and exit |
| `--version` | Show script version and exit |

At the end of a run, the script prints a summary of completed, skipped, and disabled tasks along with any pending actions or failures (exiting non-zero if any task failed).

## Configuration

Default options can be saved in `~/.config/system-updater/config.json` (CLI flags always override config values). Run `system-updater --configure` to generate it interactively, or edit it directly:

```json
{
  "no-emoji": false,
  "skip-docker-prune": true,
  "skip-vscode": false,
  "skip-tmux": true,
  "apply-firmware": false
}
```

## Changelog

### v1.1.18
- **Added**: Optional `--no-emoji` flag (and `no-emoji` config option) to replace emoji icons with plain ASCII labels in output.

### v1.1.17
- **Fixed**: Suppressed upstream Node.js deprecation warnings during VS Code extension updates using `NODE_NO_WARNINGS=1` (since VS Code's CLI wrapper unsets `NODE_OPTIONS`).

### v1.1.16
- **Added**: User-local AI agent CLI updates (`agy`, `claude`, `codex`, `gemini`, `opencode`, and local npm `copilot`) with `--skip-ai-agents`.
- **Improved**: Quieted DNF repository-loading chatter during Fedora/RHEL restart checks.

### v1.1.15
- **Fixed**: Gracefully skips Fedora/RHEL restart checks with an install hint when the `dnf needs-restarting` plugin is missing.
- **Improved**: Silenced upstream Node.js deprecation warnings during VS Code extension updates.

### v1.1.14
- **Added**: VS Code stable and Insiders extension updates with version change reporting.
- **Changed**: Fedora/RHEL upgrades now refresh repository metadata before updating.
- **Improved**: Task summary now separates completed, skipped, and option-disabled tasks.

## License

Provided as-is for system maintenance purposes. Use at your own discretion.
