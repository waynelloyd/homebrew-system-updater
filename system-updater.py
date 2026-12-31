#!/usr/bin/env python3
"""
System Update Script
Handles updates for Omarchy/Fedora/Ubuntu, snap refresh, docker-compose pull, and docker system prune
"""

import builtins
import subprocess
import sys
import os
import argparse
import platform
import json
import codecs
import re
import shutil
from pathlib import Path
import time
import itertools
import threading
import yaml

# Define the script version. Remember to update this for each new release.
__version__ = "1.1.18"

# Global list to store pending actions
pending_actions = []
# Global list to store failures/issues that need attention
failures = []

# Global flag controlling emoji output (enabled by default; disable with --no-emoji)
USE_EMOJI = True

_EMOJI_ASCII_MAP = {
    '✅': '[OK]',
    '❌': '[ERR]',
    '⚠': '[WARN]',
    'ℹ': '[INFO]',
    '📋': '[LIST]',
    '🔄': '[SYNC]',
    '⊘': '[SKIP]',
    '🤔': '[?]',
    '📦': '[PKG]',
    '🧹': '[CLEAN]',
    '⏹': '[STOP]',
    '🗑': '[RM]',
    '🚀': '[START]',
    '🎉': '[OK]',
    '🚨': '[!]',
    '🔍': '[SEARCH]',
    '🐳': '',
    '🛠': '',
    '🔔': '',
    '🔧': '',
    '📊': '',
}

_EMOJI_PATTERN = re.compile(
    '(' + '|'.join(re.escape(icon) for icon in _EMOJI_ASCII_MAP) + ')\ufe0f?([ ]*)'
)

def format_output_text(text):
    """Replace emoji icons with ASCII labels when USE_EMOJI is False."""
    if USE_EMOJI or not isinstance(text, str):
        return text

    def _replace(match):
        label = _EMOJI_ASCII_MAP[match.group(1)]
        spaces = match.group(2)
        if not label:
            return ''
        return f"{label} " if spaces else label

    return _EMOJI_PATTERN.sub(_replace, text)

def print(*args, **kwargs):
    if not USE_EMOJI:
        args = tuple(format_output_text(arg) if isinstance(arg, str) else arg for arg in args)
    builtins.print(*args, **kwargs)

def input(prompt=""):
    if not USE_EMOJI and isinstance(prompt, str):
        prompt = format_output_text(prompt)
    return builtins.input(prompt)

def run_command(command, description, auto_yes=False, env=None):
    """Run a command and handle output, recording failures into `failures`"""
    print(f"\n{'='*50}")
    print(f"Running: {description}")
    print(f"Command: {' '.join(command)}")
    print(f"{'='*50}")
    
    try:
        if auto_yes and '-y' not in command:
            # Add -y flag for commands that support it
            if any(cmd in command for cmd in ['apt', 'dnf', 'yum']):
                command.append('-y')
            elif any(cmd in command for cmd in ['pacman', 'yay']):
                command.append('--noconfirm')
        
        subprocess.run(command, check=True, capture_output=False, env=env) # Modified: Removed unused 'result =' assignment
        print(f"✅ {description} completed successfully")
        return True
    except subprocess.CalledProcessError as e:
        msg = f"{description} failed with exit code {e.returncode} (command: {' '.join(command)})"
        print(f"❌ {msg}")
        failures.append(msg)
        return False
    except FileNotFoundError:
        msg = f"Command not found: {command[0]} (command: {' '.join(command)})"
        print(f"❌ {msg}")
        failures.append(msg)
        return False

def is_podman():
    """Detect if docker command is actually Podman compatibility layer"""
    try:
        result = subprocess.run(['docker', '--version'],
                               check=True, capture_output=True, text=True)
        return 'podman' in result.stdout.lower()
    except (subprocess.CalledProcessError, FileNotFoundError):
        return False

def is_user_service(service_name):
    """Determine if a service is a user service or system service.
    
    Since dnf needs-restarting reports system services, we prioritize those.
    Checks the actual unit file location to determine service type.
    Returns False if it's a system service (requires 'sudo systemctl'),
    Returns True ONLY if it exists ONLY as a user service (not found in system).
    """
    # Check if service file exists in system location (highest priority)
    system_paths = [
        f'/usr/lib/systemd/system/{service_name}',
        f'/etc/systemd/system/{service_name}',
        f'/run/systemd/system/{service_name}',
    ]
    
    for system_path in system_paths:
        if os.path.exists(system_path):
            return False  # It's a system service
    
    # If not found in system, check if it exists as a user service
    user_paths = [
        os.path.expanduser(f'~/.config/systemd/user/{service_name}'),
        f'/usr/lib/systemd/user/{service_name}',
        f'/run/systemd/user/{service_name}',
    ]
    
    for user_path in user_paths:
        if os.path.exists(user_path):
            return True  # It's a user service
    
    # If path check fails, fall back to runtime check
    try:
        # Try system service check first (will fail if system service doesn't exist)
        system_result = subprocess.run(['sudo', '-n', 'systemctl', 'status', service_name],
                                      check=False, capture_output=True, text=True, timeout=2)
        # If sudo check succeeds without password prompt, it's accessible as system service
        if system_result.returncode in (0, 3):
            return False
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, FileNotFoundError):
        pass
    
    # Fall back to checking user service
    try:
        user_result = subprocess.run(['systemctl', '--user', 'status', service_name],
                                    check=False, capture_output=True, text=True, timeout=2)
        return user_result.returncode in (0, 3)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, FileNotFoundError):
        pass
    
    # Default to system service if we can't determine
    return False

def should_restart_service(service_name, is_user_svc):
    """Check if a service is enabled and/or running and should be restarted.

    Args:
        service_name: The systemd service name
        is_user_svc: Boolean indicating if it's a user service (vs system service)
    
    Returns:
        Tuple of (should_restart, enabled, active, refuses_manual) booleans
        - should_restart: True if service is enabled OR active (running) AND not refusing manual control
        - enabled: True if service is enabled for auto-start
        - active: True if service is currently active/running
        - refuses_manual: True if service refuses manual start/stop (dependency-only)
    """
    try:
        prefix = ['systemctl', '--user'] if is_user_svc else ['sudo', 'systemctl']
        
        # Check if service refuses manual start/stop
        show_result = subprocess.run(prefix + ['show', service_name, '--property=RefuseManualStart,RefuseManualStop'],
                                    check=False, capture_output=True, text=True, timeout=2)
        refuses_manual = False
        if show_result.returncode == 0:
            output = show_result.stdout.lower()
            refuses_manual = 'yes' in output  # Will match "RefuseManualStart=yes" or "RefuseManualStop=yes"
        
        # If service refuses manual control, don't try to restart it
        if refuses_manual:
            return (False, False, False, True)
        
        # Check if service is enabled
        enabled_result = subprocess.run(prefix + ['is-enabled', service_name],
                                       check=False, capture_output=True, text=True, timeout=2)
        enabled = enabled_result.returncode == 0
        
        # Check if service is active (running)
        active_result = subprocess.run(prefix + ['is-active', service_name],
                                      check=False, capture_output=True, text=True, timeout=2)
        active = active_result.returncode == 0
        
        # Restart only if service is enabled OR already running
        should_restart = enabled or active
        
        return (should_restart, enabled, active, False)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, FileNotFoundError):
        # If we can't check, assume we should restart (safe default)
        return (True, True, True, False)
    
def get_config_file():
    """Get the path to the configuration file"""
    config_dir = Path.home() / '.config' / 'system-updater'
    config_dir.mkdir(parents=True, exist_ok=True)
    return config_dir / 'config.json'

def load_config():
    """Load configuration from file"""
    config_file = get_config_file()
    if config_file.exists():
        try:
            with open(config_file, 'r') as f:
                return json.load(f)
        except (json.JSONDecodeError, IOError):
            pass
    return {}

def save_config(config):
    """Save configuration to file"""
    config_file = get_config_file()
    try:
        with open(config_file, 'w') as f:
            json.dump(config, f, indent=2)
        return True
    except IOError:
        print(f"⚠️  Could not save config to {config_file}")
        return False

def find_docker_compose_files():
    """Find docker-compose files in user's home directory"""
    home = Path.home()
    compose_files = []
    
    # Common compose file names
    compose_names = ['docker-compose.yml', 'docker-compose.yaml', 'compose.yml', 'compose.yaml']
    
    # Search in home directory and common subdirectories
    search_paths = [
        home,
        home / 'docker',
        home / 'projects',
        home / 'dev',
        home / 'development',
    ]
    
    # Add any directories that contain docker-compose files
    for search_path in search_paths:
        if search_path.exists() and search_path.is_dir():
            try:
                for compose_name in compose_names:
                    compose_files.extend(search_path.glob(f'**/{compose_name}'))
            except PermissionError:
                continue
    
    # Remove duplicates and filter out container overlay paths
    unique_dirs = list(set(f.parent for f in compose_files))
    
    # Filter out container storage overlay paths (podman/docker internal paths)
    filtered_dirs = []
    for dir_path in unique_dirs:
        path_str = str(dir_path)
        # Skip container overlay storage paths
        if '/.local/share/containers/storage/overlay/' in path_str:
            continue
        # Skip other temporary/cache paths
        if any(skip in path_str for skip in ['/tmp/', '/.cache/', '/var/tmp/']):
            continue
        filtered_dirs.append(dir_path)
    
    return sorted(filtered_dirs)

def setup_docker_compose_config(auto_yes=False):
    """Setup docker-compose configuration on first run"""
    config = load_config()
    
    if 'docker_compose_setup_done' in config:
        return config.get('docker_compose_paths', [])
    
    print(f"\n{'='*60}")
    print("🐳 DOCKER-COMPOSE SETUP")
    print(f"{'='*60}")
    print("Searching for docker-compose files in your home directory...")
    
    compose_dirs = find_docker_compose_files()
    
    if not compose_dirs:
        print("ℹ️  No docker-compose files found in common locations")
        if not auto_yes:
            enable_docker = input("Would you like to enable Docker operations anyway? (y/N): ").lower().startswith('y')
        else:
            enable_docker = False
        
        config['docker_compose_setup_done'] = True
        config['docker_compose_enabled'] = enable_docker
        config['docker_compose_paths'] = []
        save_config(config)
        return []
    
    print(f"\n📋 Found docker-compose files in {len(compose_dirs)} location(s):")
    for i, path in enumerate(compose_dirs, 1):
        compose_files = []
        for name in ['docker-compose.yml', 'docker-compose.yaml', 'compose.yml', 'compose.yaml']:
            if (path / name).exists():
                compose_files.append(name)
        print(f"  {i}. {path} ({', '.join(compose_files)})")
    
    # Always prompt on first setup, regardless of auto-yes mode
    print(f"\nWould you like to enable docker-compose operations for these locations?")
    print("Options:")
    print("  a) Enable all locations")
    print("  s) Select specific locations")
    print("  n) Disable docker-compose operations")
    
    choice = input("Choice (a/s/n): ")


    if choice == 'n':
        selected_paths = []
    elif choice == 's':
        selected_paths = []
        for i, path in enumerate(compose_dirs, 1):
            enable = input(f"Enable {path}? (y/N): ").lower().startswith('y')
            if enable:
                selected_paths.append(path)
    else:  # 'a' or default
        selected_paths = compose_dirs
    
    config['docker_compose_setup_done'] = True
    config['docker_compose_enabled'] = len(selected_paths) > 0
    config['docker_compose_paths'] = [str(p) for p in selected_paths]
    save_config(config)
    
    if selected_paths:
        print(f"✅ Docker-compose operations enabled for {len(selected_paths)} location(s)")
    else:
        print("ℹ️  Docker-compose operations disabled")
    
    return selected_paths

def detect_os():
    """Detect the operating system"""
    system = platform.system().lower()
    
    if system == 'darwin':
        return 'macos'
    elif system == 'linux':
        return detect_linux_distro()
    else:
        return 'unknown'

def detect_linux_distro():
    """Detect the Linux distribution"""
    try:
        with open('/etc/os-release', 'r') as f:
            content = f.read().lower()
            if 'id=omarchy' in content or 'name="omarchy"' in content:
                return 'omarchy'
            elif 'id=arch' in content:
                return 'arch'
            elif 'ubuntu' in content or 'debian' in content:
                return 'ubuntu'
            elif 'fedora' in content:
                return 'fedora'
            elif 'centos' in content or 'rhel' in content:
                return 'rhel'
    except FileNotFoundError:
        pass
    
    # Fallback detection
    if os.path.exists('/usr/bin/apt'):
        return 'ubuntu'
    elif os.path.exists('/usr/bin/dnf'):
        return 'fedora'
    elif os.path.exists('/usr/bin/yum'):
        return 'rhel'
    elif os.path.exists('/usr/bin/pacman'):
        return 'arch'
    
    return 'linux_unknown'

def update_omarchy_packages(auto_yes=False):
    """Update Omarchy and its system packages using the supported Omarchy command."""
    try:
        subprocess.run(['omarchy', '--help'], check=True, capture_output=True)
    except (subprocess.CalledProcessError, FileNotFoundError):
        msg = "omarchy command not found; cannot update Omarchy packages"
        print(f"❌ {msg}")
        failures.append(msg)
        return False

    command = ['omarchy', 'update']
    if auto_yes:
        command.append('-y')
    return run_command(command, "Updating Omarchy and system packages")

def update_arch_packages(auto_yes=False):
    """Update Arch Linux packages with yay when available, otherwise pacman."""
    try:
        subprocess.run(['pacman', '--version'], check=True, capture_output=True)
    except (subprocess.CalledProcessError, FileNotFoundError):
        msg = "pacman command not found; cannot update Arch Linux packages"
        print(f"❌ {msg}")
        failures.append(msg)
        return False

    try:
        subprocess.run(['yay', '--version'], check=True, capture_output=True)
        command = ['yay', '-Syu']
        description = "Updating Arch Linux packages and AUR packages (yay)"
    except (subprocess.CalledProcessError, FileNotFoundError):
        command = ['sudo', 'pacman', '-Syu']
        description = "Updating Arch Linux packages (pacman)"

    return run_command(command, description, auto_yes)

def update_vim_plugins_vundle():
    """Update Vim plugins using Vundle (interactive).

    Always run the interactive Vundle update command so plugin update progress
    is visible when the script is executed from a shell.
    """
    vundle_path = Path.home() / '.vim' / 'bundle' / 'Vundle.vim'
    if not vundle_path.exists():
        return None  # Skip if Vundle is not installed

    # Ensure vim binary exists
    try:
        subprocess.run(['vim', '--version'], check=True, capture_output=True)
    except (subprocess.CalledProcessError, FileNotFoundError):
        msg = "vim not found; skipping Vim plugin (Vundle) update"
        print(f"⚠️  {msg}")
        failures.append(msg)
        return None

    # Always run the interactive command to show progress
    cmd = ['vim', '+PluginUpdate', '+qall']
    return run_command(cmd, "Updating Vim plugins (Vundle)")

def update_vim_plugins_vimplug():
    """Update Vim plugins using vim-plug (interactive).

    Always run PlugUpgrade then PlugUpdate with the standard +commands so
    plugin update progress is visible when executed from a shell.
    """
    plug_paths = [
        Path.home() / '.vim' / 'autoload' / 'plug.vim',
        Path.home() / '.local' / 'share' / 'nvim' / 'site' / 'autoload' / 'plug.vim',
    ]

    if not any(p.exists() for p in plug_paths):
        return None  # Skip if vim-plug is not installed

    # Ensure vim binary exists
    try:
        subprocess.run(['vim', '--version'], check=True, capture_output=True)
    except (subprocess.CalledProcessError, FileNotFoundError):
        msg = "vim not found; skipping Vim plugin (vim-plug) update"
        print(f"⚠️  {msg}")
        failures.append(msg)
        return None

    # Always run the interactive commands to show progress
    cmd = ['vim', '+PlugUpgrade', '+PlugUpdate --sync 4', '+qall']
    return run_command(cmd, "Updating Vim plugins (vim-plug)")

def update_tmux_plugins(): # Modified: Removed unused auto_yes parameter
    """Update tmux plugins using TPM if installed (~/.tmux/plugins/tpm).

    This locates the TPM update_plugins script in common locations (including
    ~/.tmux/plugins/tpm/bin/update_plugins), ensures the tmux server is started,
    and runs the script with bash. Failures are recorded in the global
    `failures` list but don't stop the rest of the run.
    """
    tpm_base = Path.home() / '.tmux' / 'plugins' / 'tpm'
    if not tpm_base.exists():
        return None  # Skip if TPM is not installed

    # Common candidate locations for the update script
    candidates = [
        tpm_base / 'bin' / 'update_plugins',
        tpm_base / 'update_plugins',
        tpm_base / 'scripts' / 'update_plugins',
    ]

    update_script = None
    for cand in candidates:
        if cand.exists():
            update_script = cand
            break

    if not update_script:
        # Not found, skip silently but record a warning for visibility
        msg = f"TPM update script not found in {tpm_base} (checked {', '.join(str(p) for p in candidates)})"
        print(f"⚠️  {msg}")
        failures.append(msg)
        return False

    print(f"\n{'='*50}")
    print("Running: Updating tmux plugins (TPM)")
    print(f"Script: {update_script} all")
    print(f"{'='*50}")

    # Ensure tmux server is available - start it if necessary (no-op if already running)
    try:
        subprocess.run(['tmux', 'start-server'], check=False, capture_output=True)
    except FileNotFoundError:
        msg = "tmux command not found; cannot update tmux plugins"
        print(f"❌ {msg}")
        failures.append(msg)
        return False

    # Execute the update script using bash (more portable than direct exec)
    try:
        subprocess.run(['bash', str(update_script), 'all'], check=True, capture_output=False)
        print("✅ tmux plugins updated successfully")
        return True
    except subprocess.CalledProcessError as e:
        msg = f"tmux plugin update failed with exit code {e.returncode} (command: {update_script} all)"
        print(f"❌ {msg}")
        failures.append(msg)
        return False
    except Exception as e:
        msg = f"tmux plugin update encountered an error: {e}"
        print(f"⚠️  {msg}. Continuing...")
        failures.append(msg)
        return False

def update_oh_my_zsh(): # Modified: Removed unused auto_yes parameter
    """Update Oh My Zsh framework"""
    from pathlib import Path
    oh_my_zsh_path = Path.home() / '.oh-my-zsh'
    upgrade_script = oh_my_zsh_path / 'tools' / 'upgrade.sh'
    if not oh_my_zsh_path.exists() or not upgrade_script.exists():
        return None  # Skip if Oh My Zsh is not installed

    # Run the upgrade script directly with zsh
    command = ['zsh', str(upgrade_script)]
    try:
        result = subprocess.run(command, check=False, capture_output=False)
        print("✅ Oh My Zsh update completed (exit code: {}), continuing...".format(result.returncode))
        return True
    except Exception as e:
        print(f"⚠️  Oh My Zsh update encountered an error: {e}. Continuing...")
        return True

def update_macos_system_software(): # Modified: Removed unused auto_yes parameter
    """Update macOS system software using softwareupdate.

    First checks for available updates (`softwareupdate -l`) and only runs
    installation (`-ia`) if updates are present. This prevents printing a
    successful-install message when nothing was updated.
    """
    # Announce check step (consistent with other tasks)
    print(f"\n{'='*50}")
    print("Running: Checking for macOS system updates")
    print(f"Command: softwareupdate -l")
    print(f"{'='*50}")

    # Check for available updates first
    try:
        list_result = subprocess.run(['softwareupdate', '-l'], check=False, capture_output=True, text=True)
    except FileNotFoundError:
        msg = "softwareupdate command not found; skipping macOS system updates"
        print(f"⚠️  {msg}")
        failures.append(msg)
        return None

    list_out = (list_result.stdout or "") + "\n" + (list_result.stderr or "")
    lower_list = list_out.lower()

    # Detect common "no updates" phrases
    no_update_phrases = ["no new software available", "no new", "no updates available", "none available"]
    if any(phrase in lower_list for phrase in no_update_phrases):
        print("✅ No macOS system updates available")
        return True

    # If we reach here, there are updates to install
    print(f"\n{'='*50}")
    print("Running: Installing macOS system updates")
    print(f"Command: softwareupdate -ia")
    print(f"{'='*50}")

    try:
        install_result = subprocess.run(['softwareupdate', '-ia'], check=False, capture_output=True, text=True)

        install_out = (install_result.stdout or "") + "\n" + (install_result.stderr or "")
        lower_install = install_out.lower()

        # Check if a restart is required
        if any(phrase in lower_install for phrase in ["restart", "reboot"]):
            pending_actions.append("A restart is required to complete the installation of some macOS updates.")

        # If output indicates no updates, report accordingly
        if any(phrase in lower_install for phrase in no_update_phrases) or not install_out.strip():
            print("✅ No macOS system updates available")
            return True

        if install_result.returncode == 0:
            print("✅ macOS system updates installed successfully")
            return True
        else:
            print(f"❌ Installing macOS system updates failed with exit code {install_result.returncode}")
            if install_result.stdout:
                print(install_result.stdout)
            if install_result.stderr:
                print(install_result.stderr)
            return False

    except Exception as e:
        print(f"❌ Installing macOS system updates failed: {e}")
        return False

def update_homebrew_packages(): # Modified: Removed unused auto_yes parameter
    """Update macOS packages using Homebrew"""
    # Check if brew is installed
    try:
        subprocess.run(['brew', '--version'], check=True, capture_output=True)
    except (subprocess.CalledProcessError, FileNotFoundError):
        return None  # Skip if Homebrew is not installed
    
    success = True
    
    # Update Homebrew itself
    if not run_command(['brew', 'update'], "Updating Homebrew"):
        success = False
    
    # Upgrade formulae
    if not run_command(['brew', 'upgrade'], "Upgrading Homebrew formulae"):
        success = False
    
    # Upgrade casks
    if not run_command(['brew', 'upgrade', '--cask'], "Upgrading Homebrew casks"):
        success = False
    
    # Remove outdated downloads
    if not run_command(['brew', 'autoremove'], "Removing outdated Homebrew downloads"):
        success = False
    
    # Cleanup old versions
    if not run_command(['brew', 'cleanup'], "Cleaning up Homebrew"):
        success = False
    
    return success

def update_mas_apps(): # Modified: Removed unused auto_yes parameter
    """Update Mac App Store applications using mas CLI"""
    # Check if mas is installed
    try:
        subprocess.run(['mas', 'version'], check=True, capture_output=True)
    except (subprocess.CalledProcessError, FileNotFoundError):
        return None  # Skip if mas is not installed
    
    # Check for outdated apps
    print(f"\n{'='*50}")
    print("Running: Checking for Mac App Store updates")
    print(f"Command: mas outdated")
    print(f"{'='*50}")
    
    try:
        result = subprocess.run(['mas', 'outdated'], 
                              check=True, capture_output=True, text=True)
        
        if not result.stdout.strip():
            print("✅ No Mac App Store updates available")
            return True
        
        print("📋 Available App Store updates:")
        print(result.stdout)
        
        # Update all apps
        return run_command(['mas', 'upgrade'], "Updating Mac App Store applications")
        
    except subprocess.CalledProcessError:
        print("⚠️  Could not check Mac App Store updates")
        return True

def update_ruby_gems(): # Modified: Removed unused auto_yes parameter
    """Update Ruby gems (user only)"""
    # Check if gem is installed
    try:
        subprocess.run(['gem', '--version'], check=True, capture_output=True)
    except (subprocess.CalledProcessError, FileNotFoundError):
        return None  # Skip if RubyGems is not installed
    
    # Check if user has any gems installed first
    try:
        list_result = subprocess.run(['gem', 'list', '--user-install'], 
                                   check=True, capture_output=True, text=True)
        if not list_result.stdout.strip() or "no gems" in list_result.stdout.lower():
            return None  # Skip if no user gems are installed
    except subprocess.CalledProcessError:
        return None  # Skip if user gems cannot be checked
    
    # Update user gems only (avoid system permission issues)
    print(f"\n{'='*50}")
    print("Running: Checking for outdated user Ruby gems")
    print(f"Command: gem outdated --user-install")
    print(f"{'='*50}")
    
    try:
        result = subprocess.run(['gem', 'outdated', '--user-install'], 
                              check=True, capture_output=True, text=True)
        
        if result.stdout.strip():
            print("📋 Outdated user Ruby gems:")
            print(result.stdout)
            return run_command(['gem', 'update', '--user-install'], "Updating user Ruby gems")
        else:
            print("✅ No outdated user Ruby gems found")
            return True
        
    except subprocess.CalledProcessError:
        return None  # Skip if outdated gems cannot be checked

def update_npm_packages(): # Modified: Removed unused auto_yes parameter
    """Update global and user npm packages"""
    # Check if npm is installed
    try:
        subprocess.run(['npm', '--version'], check=True, capture_output=True)
    except (subprocess.CalledProcessError, FileNotFoundError):
        return None  # Skip if npm is not installed
    
    success = True
    
    # Update global packages
    print(f"\n{'='*50}")
    print("Running: Checking for outdated global npm packages")
    print(f"Command: npm outdated -g")
    print(f"{'='*50}")
    
    try:
        result = subprocess.run(['npm', 'outdated', '-g'], 
                              check=True, capture_output=True, text=True)
        
        if result.stdout.strip():
            print("📋 Outdated global npm packages:")
            print(result.stdout)
            if not run_command(['npm', 'update', '-g'], "Updating global npm packages"):
                success = False
        else:
            print("✅ No outdated global npm packages found")
        
    except subprocess.CalledProcessError as e:
        if e.returncode == 1:  # npm outdated returns 1 when there are outdated packages
            if e.stdout.strip():
                print("📋 Outdated global npm packages:")
                print(e.stdout)
                if not run_command(['npm', 'update', '-g'], "Updating global npm packages"):
                    success = False
            else:
                print("✅ No outdated global npm packages found")
        else:
            success = False
    
    # Update user packages (check if package.json exists in current directory)
    import os
    
    # Only check current directory for package.json (most common use case)
    has_local_packages = os.path.exists("package.json")
    
    if has_local_packages:
        print(f"\n{'='*50}")
        print("Running: Checking for outdated user npm packages")
        print(f"Command: npm outdated")
        print(f"{'='*50}")
        
        try:
            result = subprocess.run(['npm', 'outdated'], 
                                  check=True, capture_output=True, text=True)
            
            if result.stdout.strip():
                print("📋 Outdated user npm packages:")
                print(result.stdout)
                if not run_command(['npm', 'update'], "Updating user npm packages"):
                    success = False
            else:
                print("✅ No outdated user npm packages found")
            
        except subprocess.CalledProcessError as e:
            if e.returncode == 1:  # npm outdated returns 1 when there are outdated packages
                if e.stdout.strip():
                    print("📋 Outdated user npm packages:")
                    print(e.stdout)
                    if not run_command(['npm', 'update'], "Updating user npm packages"):
                        success = False
                else:
                    print("✅ No outdated user npm packages found")
            # Don't fail overall for user package issues
    
    return success

def update_vscode_extensions():
    """Update extensions for installed VS Code stable and Insiders builds."""
    commands = []
    for executable, display_name, app_name in (
        ('code', 'VS Code', 'Visual Studio Code.app'),
        ('code-insiders', 'VS Code Insiders', 'Visual Studio Code - Insiders.app'),
    ):
        command = shutil.which(executable)
        if not command and detect_os() == 'macos':
            app_cli_paths = [
                Path('/Applications') / app_name / 'Contents' / 'Resources' / 'app' / 'bin' / executable,
                Path.home() / 'Applications' / app_name / 'Contents' / 'Resources' / 'app' / 'bin' / executable,
            ]
            command = next((str(path) for path in app_cli_paths if path.is_file()), None)
        if command:
            commands.append((display_name, command))

    if not commands:
        return None

    vscode_env = os.environ.copy()
    # VS Code's CLI wrapper explicitly unsets NODE_OPTIONS before launching Electron,
    # so use NODE_NO_WARNINGS=1 (which is preserved) to silence upstream Node warnings
    # like DEP0169 (url.parse() DeprecationWarning).
    vscode_env['NODE_NO_WARNINGS'] = '1'

    def get_extension_versions(command, display_name):
        try:
            result = subprocess.run(
                [command, '--list-extensions', '--show-versions'],
                check=True,
                capture_output=True,
                text=True,
                env=vscode_env,
            )
        except subprocess.CalledProcessError as e:
            msg = f"Could not list {display_name} extensions (exit code {e.returncode})"
            print(f"⚠️  {msg}")
            failures.append(msg)
            return None
        except FileNotFoundError:
            msg = f"Could not list {display_name} extensions: command not found ({command})"
            print(f"⚠️  {msg}")
            failures.append(msg)
            return None

        versions = {}
        for line in result.stdout.splitlines():
            extension_id, separator, version = line.strip().rpartition('@')
            if separator:
                versions[extension_id.lower()] = (extension_id, version)
        return versions

    success = True
    for display_name, command in commands:
        before_versions = get_extension_versions(command, display_name)
        update_success = run_command(
            [command, '--update-extensions'],
            f"Updating {display_name} extensions",
            env=vscode_env,
        )
        after_versions = get_extension_versions(command, display_name)

        if before_versions is not None and after_versions is not None:
            updated_extensions = [
                (after_versions[key][0], before_versions[key][1], after_versions[key][1])
                for key in before_versions.keys() & after_versions.keys()
                if before_versions[key][1] != after_versions[key][1]
            ]
            if updated_extensions:
                print(f"📦 {display_name} extensions updated ({len(updated_extensions)}):")
                for extension_id, old_version, new_version in sorted(updated_extensions):
                    print(f"  - {extension_id}: {old_version} -> {new_version}")
            else:
                print(f"ℹ️  No {display_name} extension updates found")
        else:
            success = False

        if not update_success:
            success = False
    return success


def _is_user_local_path(path):
    """Return True if path resolves inside the user's home directory and is not Homebrew-managed."""
    try:
        resolved = Path(path).resolve()
        home = Path.home().resolve()
        resolved.relative_to(home)
    except (OSError, ValueError):
        return False

    homebrew_markers = {'Cellar', 'Caskroom', '.linuxbrew'}
    return homebrew_markers.isdisjoint(resolved.parts)


def _find_local_ai_agent_binary(executable, fallback_paths):
    """Find a user-local executable for an AI agent CLI, leaving system/Homebrew installs untouched."""
    which_path = shutil.which(executable)
    if which_path:
        candidate = Path(which_path)
        if candidate.is_file() and os.access(str(candidate), os.X_OK) and _is_user_local_path(candidate):
            return str(candidate), candidate.resolve()
        # Respect active system/Homebrew/IDE-managed binary on PATH
        return None

    for candidate in fallback_paths:
        candidate_path = Path(candidate)
        if candidate_path.is_file() and os.access(str(candidate_path), os.X_OK) and _is_user_local_path(candidate_path):
            return str(candidate_path), candidate_path.resolve()

    return None


def update_ai_agents():
    """Update user-local AI agent CLI installs under $HOME (leaves system/Homebrew installs untouched)."""
    home = Path.home()
    agent_specs = (
        {
            'name': 'Antigravity CLI',
            'executable': 'agy',
            'fallback_paths': [home / '.local' / 'bin' / 'agy'],
            'native_update_args': ['update'],
            'npm_package': None,
        },
        {
            'name': 'Claude Code',
            'executable': 'claude',
            'fallback_paths': [
                home / '.local' / 'bin' / 'claude',
                home / '.claude' / 'local' / 'claude',
            ],
            'native_update_args': ['update'],
            'npm_package': '@anthropic-ai/claude-code',
        },
        {
            'name': 'OpenAI Codex CLI',
            'executable': 'codex',
            'fallback_paths': [home / '.local' / 'bin' / 'codex'],
            'native_update_args': ['update'],
            'npm_package': '@openai/codex',
        },
        {
            'name': 'Gemini CLI',
            'executable': 'gemini',
            'fallback_paths': [],
            'native_update_args': None,
            'npm_package': '@google/gemini-cli',
        },
        {
            'name': 'OpenCode',
            'executable': 'opencode',
            'fallback_paths': [
                home / '.opencode' / 'bin' / 'opencode',
                home / '.local' / 'bin' / 'opencode',
            ],
            'native_update_args': ['upgrade'],
            'npm_package': '@opencode/cli',
        },
        {
            'name': 'GitHub Copilot CLI',
            'executable': 'copilot',
            'fallback_paths': [],
            'native_update_args': None,
            'npm_package': '@github/copilot',
        },
    )

    def get_agent_version(binary):
        try:
            result = subprocess.run(
                [binary, '--version'],
                check=False,
                capture_output=True,
                text=True,
            )
        except (OSError, FileNotFoundError):
            return None
        if result.returncode != 0:
            return None
        output = result.stdout.strip() or result.stderr.strip()
        if not output:
            return None
        return output.splitlines()[0].strip()

    agents_to_update = []
    for spec in agent_specs:
        found = _find_local_ai_agent_binary(spec['executable'], spec['fallback_paths'])
        if not found:
            continue
        binary, resolved = found

        if spec['npm_package'] and 'node_modules' in resolved.parts:
            sibling_npm = Path(binary).parent / 'npm'
            npm_cmd = str(sibling_npm) if sibling_npm.is_file() and os.access(str(sibling_npm), os.X_OK) else shutil.which('npm')
            if not npm_cmd:
                msg = f"npm not found; cannot update local {spec['name']} ({binary})"
                print(f"⚠️  {msg}")
                failures.append(msg)
                continue
            update_cmd = [npm_cmd, 'install', '-g', f"{spec['npm_package']}@latest"]
        elif spec['native_update_args']:
            update_cmd = [binary] + list(spec['native_update_args'])
        else:
            continue

        agents_to_update.append((spec['name'], binary, update_cmd))

    if not agents_to_update:
        return None

    success = True
    for name, binary, update_cmd in agents_to_update:
        before_version = get_agent_version(binary)
        update_success = run_command(update_cmd, f"Updating {name}")
        after_version = get_agent_version(binary)

        if update_success:
            if before_version and after_version:
                if before_version != after_version:
                    print(f"📦 {name} updated: {before_version} -> {after_version}")
                else:
                    print(f"ℹ️  {name} is already up to date ({after_version})")
        else:
            success = False

    return success

def run_dnf_services_check():
    command = ['dnf', '-q', 'needs-restarting', '-s']
    process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                               stdin=None, text=True)
    stderr_output = []

    def forward_stderr():
        decoder = codecs.getincrementaldecoder('utf-8')('replace')
        while True:
            chunk = os.read(process.stderr.fileno(), 4096)
            if not chunk:
                break
            stderr_output.append(decoder.decode(chunk))
            sys.stderr.write(stderr_output[-1])
            sys.stderr.flush()
        remaining = decoder.decode(b'', final=True)
        if remaining:
            stderr_output.append(remaining)
            sys.stderr.write(remaining)
            sys.stderr.flush()

    stderr_thread = threading.Thread(target=forward_stderr)
    stderr_thread.start()
    stdout = process.stdout.read()
    returncode = process.wait()
    stderr_thread.join()
    process.stdout.close()
    process.stderr.close()
    return subprocess.CompletedProcess(command, returncode, stdout, ''.join(stderr_output))


def is_dnf_needs_restarting_available():
    """Return True if the dnf needs-restarting plugin/subcommand is available."""
    try:
        result = subprocess.run(
            ['dnf', 'needs-restarting', '--help'],
            check=False,
            capture_output=True,
            text=True,
        )
    except FileNotFoundError:
        return False
    return result.returncode == 0


def check_fedora_restart_needs(auto_yes=False, service_restart=False):
    """Check for services and system restart needs on Fedora/RHEL systems"""
    # Check if dnf is available
    try:
        dnf_version = subprocess.run(
            ['dnf', '--version'],
            check=True,
            capture_output=True,
            text=True,
        )
    except (subprocess.CalledProcessError, FileNotFoundError):
        return None  # Skip if dnf is not available

    # Check if the needs-restarting plugin is installed before running checks
    if not is_dnf_needs_restarting_available():
        is_dnf5 = 'dnf5' in (dnf_version.stdout + dnf_version.stderr).lower()
        install_cmd = (
            "sudo dnf install 'dnf5-command(needs-restarting)'"
            if is_dnf5
            else "sudo dnf install 'dnf-command(needs-restarting)'"
        )
        msg = (
            "dnf needs-restarting plugin is not installed; skipping restart check. "
            f"Install with: {install_cmd}"
        )
        print(f"\n⚠️  {msg}")
        pending_actions.append(msg)
        return None

    print(f"\n{'='*50}")
    print("Running: Checking for restart requirements")
    print(f"Command: dnf needs-restarting")
    print(f"{'='*50}")

    # Check for services that need restarting
    services_result = run_dnf_services_check()

    if services_result.returncode == 0:
        print("✅ No services need restarting")
    elif services_result.returncode == 1:
        if services_result.stdout.strip():
            services = services_result.stdout.strip().split('\n')
            print(f"🔄 Found {len(services)} services that need restarting:")
            for service in services:
                print(f"   - {service}")

            # Prompt for confirmation unless --service-restart is set
            if service_restart or (auto_yes and service_restart):
                restart_confirmed = True
            else:
                restart_confirmed = input("\n🤔 Restart these services automatically? (y/N): ").lower().startswith('y')
            if restart_confirmed:
                print("🔄 Restarting services...")
                for service in services:
                    service_name = service.strip()
                    if service_name:
                        # dnf reports system services, so restart system version first
                        should_restart_sys, enabled_sys, active_sys, refuses_sys = should_restart_service(service_name, False)
                        
                        if should_restart_sys:
                            run_command(['sudo', 'systemctl', 'restart', service_name],
                                      f"Restarting {service_name} (system)")
                        else:
                            print(f"\n{'='*50}")
                            print(f"Skipping: {service_name} (system)")
                            print(f"{'='*50}")
                            if refuses_sys:
                                print(f"⊘ {service_name} is configured to refuse manual start/stop (dependency-only service) - skipping restart")
                            else:
                                print(f"⊘ {service_name} is disabled and inactive - skipping system restart")
                        
                        # Also check if a user version of the same service exists and is enabled/running
                        # If the service package was updated, both versions share the updated libraries
                        user_paths = [
                            os.path.expanduser(f'~/.config/systemd/user/{service_name}'),
                            f'/usr/lib/systemd/user/{service_name}',
                            f'/run/systemd/user/{service_name}',
                        ]
                        user_service_exists = any(os.path.exists(path) for path in user_paths)
                        
                        if user_service_exists:
                            should_restart_user, enabled_user, active_user, refuses_user = should_restart_service(service_name, True)
                            if should_restart_user:
                                run_command(['systemctl', '--user', 'restart', service_name],
                                          f"Restarting {service_name} (user)")
                            else:
                                print(f"\n{'='*50}")
                                print(f"Skipping: {service_name} (user)")
                                print(f"{'='*50}")
                                if refuses_user:
                                    print(f"⊘ {service_name} user instance is configured to refuse manual start/stop - skipping user restart")
                                else:
                                    print(f"⊘ {service_name} user instance is disabled and inactive - skipping user restart")
            else:
                print("ℹ️  Services not restarted. You can restart them manually later.")
                pending_actions.append("Some services on your Fedora/RHEL system were not restarted. You may want to restart them manually.")
        else:
            print("✅ No services need restarting")
    else:
        print("⚠️  Could not check service restart requirements")

    # Check if system reboot is needed
    reboot_result = subprocess.run(['dnf', '-q', 'needs-restarting', '-r'],
                                   stdout=subprocess.PIPE, stderr=None, stdin=None,
                                   text=True, check=False)

    reboot_required_warning = "should not be restarted but require a reboot" in services_result.stderr.lower()
    if reboot_result.returncode == 1 or reboot_required_warning:
        print("🚨 SYSTEM REBOOT REQUIRED")
        print("   Some updates require a system restart to take effect")
        pending_actions.append("A system reboot is required for some updates to take effect on your Fedora/RHEL system.")

        if auto_yes:
            print("⚠️  Auto-yes mode enabled, but system reboot requires manual confirmation")
            print("   Please reboot your system when convenient")
        else:
            reboot_choice = input("\n🤔 Reboot system now? (y/N): ").lower()
            if reboot_choice.startswith('y'):
                print("🔄 Initiating system reboot in 10 seconds...")
                print("   Press Ctrl+C to cancel")
                try:
                    subprocess.run(['sleep', '10'], check=True)
                    subprocess.run(['sudo', 'reboot'], check=True)
                except KeyboardInterrupt:
                    print("\n❌ Reboot cancelled")
                except subprocess.CalledProcessError:
                    print("❌ Failed to initiate reboot")
            else:
                print("ℹ️  System reboot postponed. Please reboot when convenient.")
    elif reboot_result.returncode == 0:
        print("✅ System reboot not required")
    else:
        print("⚠️  Could not determine if system reboot is needed")

    return True

def refresh_snaps(): # Modified: Removed unused auto_yes parameter
    """Refresh snap packages (Linux only)"""
    os_type = detect_os()
    if os_type == 'macos':
        return None  # Skip on macOS
    
    # Check if snap is installed
    try:
        subprocess.run(['snap', '--version'], check=True, capture_output=True)
        return run_command(['sudo', 'snap', 'refresh'], "Refreshing snap packages")
    except (subprocess.CalledProcessError, FileNotFoundError):
        return None  # Skip if snap is not installed

def update_flatpaks(): # Modified: Removed unused auto_yes parameter
    """Update Flatpak packages (Linux only)"""
    os_type = detect_os()
    if os_type == 'macos':
        return None  # Skip on macOS
    
    # Check if flatpak is installed
    try:
        subprocess.run(['flatpak', '--version'], check=True, capture_output=True)
    except (subprocess.CalledProcessError, FileNotFoundError):
        return None  # Skip if Flatpak is not installed
    
    success = True
    
    # Update flatpak repositories
    if not run_command(['flatpak', 'update', '--appstream'], "Updating Flatpak repositories"):
        success = False
    
    # Update flatpak applications
    if not run_command(['flatpak', 'update', '-y'], "Updating Flatpak applications"):
        success = False
    
    return success

def update_pip_packages(): # Modified: Removed unused auto_yes parameter
    """Update pip packages (system and user)"""
    # Check if pip3 is installed
    try:
        subprocess.run(['pip3', '--version'], check=True, capture_output=True)
    except (subprocess.CalledProcessError, FileNotFoundError):
        return None  # Skip if pip3 is not installed
    
    success = True
    
    # Update system pip packages
    print(f"\n{'='*50}")
    print("Running: Updating system pip packages")
    print(f"Command: pip3 list --outdated --format=columns")
    print(f"{'='*50}")
    
    try:
        # Get outdated system packages
        result = subprocess.run(['pip3', 'list', '--outdated', '--format=columns'], 
                              check=True, capture_output=True, text=True)
        
        if result.stdout.strip() and len(result.stdout.strip().split('\n')) > 2:
            # Extract package names (skip header lines)
            lines = result.stdout.strip().split('\n')[2:]  # Skip first 2 header lines
            packages = [line.split()[0] for line in lines if line.strip()]
            
            if packages:
                print(f"📋 Found {len(packages)} outdated system packages: {', '.join(packages)}")
                
                # Upgrade each package
                for package in packages:
                    try:
                        subprocess.run(['pip3', 'install', '-U', package], check=True, capture_output=False)
                    except subprocess.CalledProcessError:
                        print(f"⚠️  Failed to update {package}")
                        success = False
                
                print("✅ System pip packages updated")
            else:
                print("✅ No outdated system pip packages found")
        else:
            print("✅ No outdated system pip packages found")
        
    except subprocess.CalledProcessError:
        print("⚠️  Could not check system pip packages")
        success = False
    
    # Update user pip packages
    print(f"\n{'='*50}")
    print("Running: Updating user pip packages")
    print(f"Command: pip3 list --user --outdated --format=columns")
    print(f"{'='*50}")
    
    try:
        # Get outdated user packages
        result = subprocess.run(['pip3', 'list', '--user', '--outdated', '--format=columns'], 
                              check=True, capture_output=True, text=True)
        
        if result.stdout.strip() and len(result.stdout.strip().split('\n')) > 2:
            # Extract package names (skip header lines)
            lines = result.stdout.strip().split('\n')[2:]  # Skip first 2 header lines
            packages = [line.split()[0] for line in lines if line.strip()]
            
            if packages:
                print(f"📋 Found {len(packages)} outdated user packages: {', '.join(packages)}")
                
                # Upgrade each package
                for package in packages:
                    try:
                        subprocess.run(['pip3', 'install', '--user', '-U', package], check=True, capture_output=False)
                    except subprocess.CalledProcessError:
                        print(f"⚠️  Failed to update user package {package}")
                        # Don't fail overall for user package failures
                
                print("✅ User pip packages updated")
            else:
                print("✅ No outdated user pip packages found")
        else:
            print("✅ No outdated user pip packages found")
        
    except subprocess.CalledProcessError:
        print("⚠️  Could not check user pip packages")
        # Don't fail overall if user packages check fails
    
    return success

def update_firmware(auto_yes=False, apply_firmware=False):
    """Update firmware using fwupdmgr (Linux only).

    Behavior:
      - Run `fwupdmgr refresh` (non-forced) and handle exit codes (treat 2 as warning).
      - Run `fwupdmgr get-updates` to detect available updates.
      - If updates are available, prompt the user to confirm applying them (unless auto_yes).
      - If confirmed, perform a forced refresh (`fwupdmgr refresh --force`) for robustness, then apply updates.
    """
    os_type = detect_os()
    if os_type == 'macos':
        return None  # Skip on macOS
    
    # Check if fwupdmgr is installed
    try:
        subprocess.run(['sudo', 'fwupdmgr', '--version'], check=True, capture_output=True)
    except (subprocess.CalledProcessError, FileNotFoundError):
        msg = "fwupdmgr not found or not installed. Install with: sudo apt install fwupd (Ubuntu) or sudo dnf install fwupd (Fedora)"
        print(f"⚠️  {msg}")
        failures.append(msg)
        return None
    
    # Refresh firmware metadata (normal refresh)
    print(f"\n{'='*50}")
    print("Running: Refreshing firmware metadata")
    refresh_cmd = ['sudo', 'fwupdmgr', 'refresh']
    print(f"Command: {' '.join(refresh_cmd)}")
    print(f"{'='*50}")
    
    try:
        # Run without raising on non-zero so we can handle specific fwupdmgr exit codes gracefully
        refresh_result = subprocess.run(refresh_cmd, check=False, capture_output=True, text=True)

        if refresh_result.returncode == 0:
            print("✅ Firmware metadata refreshed successfully")
        elif refresh_result.returncode == 2:
            # Exit code 2 is commonly used by fwupdmgr to indicate non-fatal conditions
            # (e.g. UEFI capsule updates not available). Treat this as a warning and continue.
            print("⚠️  Firmware metadata refresh returned exit code 2 - non-fatal (capsules unsupported or similar). Continuing...")
            if refresh_result.stdout:
                print(refresh_result.stdout.strip())
            if refresh_result.stderr:
                print(refresh_result.stderr.strip())
        else:
            # Other non-zero exit codes are unexpected; record as a failure for visibility
            print(f"⚠️  Firmware metadata refresh failed with exit code {refresh_result.returncode}")
            if refresh_result.stdout:
                print("STDOUT:", refresh_result.stdout)
            if refresh_result.stderr:
                print("STDERR:", refresh_result.stderr)
            failures.append(f"Firmware metadata refresh failed with exit code {refresh_result.returncode}")
    except Exception as e:
        # Catch any unexpected exception from subprocess.run so the script can continue
        print(f"⚠️  Exception while refreshing firmware metadata: {e}")
        failures.append(f"fwupdmgr refresh exception: {e}")

    # Check for available firmware updates
    print(f"\n{'='*50}")
    print("Running: Checking for firmware updates")
    get_updates_cmd = ['sudo', 'fwupdmgr', 'get-updates']
    print(f"Command: {' '.join(get_updates_cmd)}")
    print(f"{'='*50}")
    
    try:
        result = subprocess.run(get_updates_cmd, 
                              check=True, capture_output=True, text=True)
        
        if "No updates available" in result.stdout or not result.stdout.strip():
            print("ℹ️  No firmware updates available")
            return True
        
        print("📋 Available firmware updates:")
        print(result.stdout)
        
        # Decide whether to apply updates: apply if --apply-firmware was set, or in auto_yes mode,
        # otherwise prompt the user for confirmation.
        if apply_firmware or auto_yes:
            apply_confirm = True
        else:
            apply_confirm = input("\n🤔 Apply these firmware updates now? (y/N): ").lower().startswith('y')

        if not apply_confirm:
            print("ℹ️  Firmware updates were not applied. You can run 'fwupdmgr update' manually later.")
            pending_actions.append("Firmware updates are available but were not applied automatically.")
            return True

        # User confirmed: perform a forced refresh before applying updates for robustness
        print(f"\n{'='*50}")
        print("Running: Refreshing firmware metadata (forced)")
        force_refresh_cmd = ['sudo', 'fwupdmgr', 'refresh', '--force']
        print(f"Command: {' '.join(force_refresh_cmd)}")
        print(f"{'='*50}")
        try:
            subprocess.run(force_refresh_cmd, check=False, capture_output=True, text=True)
        except Exception:
            # Non-fatal; we'll attempt to apply updates anyway and capture failures
            pass

        # Apply firmware updates
        command = ['sudo', 'fwupdmgr', 'update']
        if auto_yes:
            command.append('--assume-yes')

        print(f"\n{'='*50}")
        print("Running: Applying firmware updates")
        print(f"Command: {' '.join(command)}")
        print(f"{'='*50}")

        try:
            subprocess.run(command, check=True, capture_output=False)
            print("✅ Firmware updates completed successfully")
            pending_actions.append("A reboot may be required for firmware updates to take effect.")
            return True
        except subprocess.CalledProcessError as e:
            print(f"❌ Firmware update failed with exit code {e.returncode}")
            if e.stdout:
                print("STDOUT:", e.stdout)
            if e.stderr:
                print("STDERR:", e.stderr)
            failures.append(f"Firmware update failed with exit code {e.returncode}")
            return False
    except subprocess.CalledProcessError as e:
        if e.returncode == 2:  # No updates available
            print("ℹ️  No firmware updates available")
            return True
        else:
            print(f"❌ Firmware update failed with exit code {e.returncode}")
            if e.stdout:
                print("STDOUT:", e.stdout)
            if e.stderr:
                print("STDERR:", e.stderr)
            return False
    except Exception as e:
        print(f"⚠️  An error occurred while checking or applying firmware updates: {e}")
        return False

def build_restart_targets(updated_images, compose_path):
    """Given a list of updated image names, return an ordered list of containers to explicitly stop
    because they are network-dependent sidecars of an updated service.
    """

    # Find compose file
    compose_file = None
    for name in ['docker-compose.yml', 'docker-compose.yaml', 'compose.yml', 'compose.yaml']:
        candidate = compose_path / name
        if candidate.exists():
            compose_file = candidate
            break

    if not compose_file:
        return [] # No compose file, no specific restarts needed

    try:
        with open(compose_file, 'r') as f:
            compose = yaml.safe_load(f)
    except Exception as e:
        print(f"⚠️  Could not parse compose file {compose_path / compose_file}: {e}")
        return [] # Fallback to letting docker-compose up -d handle everything

    services = compose.get('services', {})
    if not services:
        return []

    # Debug: Print all services and their network modes
    # print(f"🔍 DEBUG: Found {len(services)} services in compose file")

    # Map service names to their container names (if specified)
    svc_name_to_container_name = {name: svc.get('container_name', name) for name, svc in services.items()}

    # Map image names to service names
    image_to_svc_name = {}
    for svc_name, svc_config in services.items():
        image = svc_config.get('image', '')
        if image:
            image_to_svc_name[image] = svc_name

    # print(f"🔍 DEBUG: Image to service mapping: {image_to_svc_name}")

    # Build a graph of network dependencies: network_provider_service_name -> set of network_consumer_service_names
    network_dependents_graph = {svc_name: set() for svc_name in services}

    for svc_name, svc_config in services.items():
        network_mode = str(svc_config.get('network_mode', ''))

        network_provider_svc_name = None
        if network_mode.startswith('service:'):
            provider_ref = network_mode.split('service:')[1].strip()
            if provider_ref in services: # It refers to another service by name
                network_provider_svc_name = provider_ref
                # print(f"🔍 DEBUG: Service '{svc_name}' depends on service '{provider_ref}' via network_mode")
        elif network_mode.startswith('container:'):
            provider_ref = network_mode.split('container:')[1].strip()
            # This can refer to a container name or a service name
            # Try to resolve container name back to service name
            for s_name, s_config in services.items():
                if s_config.get('container_name') == provider_ref or s_name == provider_ref:
                    network_provider_svc_name = s_name
                    # print(f"🔍 DEBUG: Service '{svc_name}' depends on container/service '{provider_ref}' via network_mode")
                    break

        if network_provider_svc_name and network_provider_svc_name in network_dependents_graph:
            network_dependents_graph[network_provider_svc_name].add(svc_name)
            # print(f"🔍 DEBUG: Added '{svc_name}' to dependents of '{network_provider_svc_name}'")
        elif network_mode and network_mode != 'bridge' and network_mode != 'host':
            # print(f"🔍 DEBUG: Service '{svc_name}' has network_mode='{network_mode}' but could not resolve provider")
            continue

    # Find all network consumers (direct and transitive) of an updated service
    services_to_explicitly_stop = set()

    def find_network_consumers_recursive(provider_svc, visited=None):
        if visited is None:
            visited = set()
        if provider_svc in visited:
            return set() # Already processed
        visited.add(provider_svc)

        consumers = set()
        for dependent_svc in network_dependents_graph.get(provider_svc, set()):
            consumers.add(dependent_svc)
            consumers.update(find_network_consumers_recursive(dependent_svc, visited))
        return consumers

    # Identify services whose images are updated
    updated_service_names = set()
    for updated_img in updated_images:
        # print(f"🔍 DEBUG: Trying to match updated image: '{updated_img}'")
        matched = False
        for img_key, svc_name in image_to_svc_name.items():
            # Try exact match first
            if img_key == updated_img:
                updated_service_names.add(svc_name)
                # print(f"🔍 DEBUG: Image '{updated_img}' exactly matched to service '{svc_name}'")
                matched = True
                break

            # Try repository match (without tag)
            img_repo = updated_img.split(':')[0] if ':' in updated_img else updated_img
            key_repo = img_key.split(':')[0] if ':' in img_key else img_key

            if img_repo and img_repo == key_repo:
                updated_service_names.add(svc_name)
                # print(f"🔍 DEBUG: Image '{updated_img}' matched by repository to service '{svc_name}'")
                matched = True
                break

            # Try matching the image name part (handle registry prefixes)
            if img_repo in img_key or img_key in img_repo:
                updated_service_names.add(svc_name)
                # print(f"🔍 DEBUG: Image '{updated_img}' partially matched to service '{svc_name}'")
                matched = True
                break

        if not matched:
            # print(f"⚠️  DEBUG: Could not match updated image '{updated_img}' to any service")
            pass

    # print(f"🔍 DEBUG: Updated services: {updated_service_names}")
    # print(f"🔍 DEBUG: Network dependency graph: {dict(network_dependents_graph)}")

    for updated_svc in updated_service_names:
        # Find all services that network-depend on this updated service (directly or indirectly)
        # These are the ones we need to explicitly stop.
        consumers = find_network_consumers_recursive(updated_svc)
        # print(f"🔍 DEBUG: Service '{updated_svc}' has network consumers: {consumers}")
        services_to_explicitly_stop.update(consumers)

    # print(f"🔍 DEBUG: Services to stop: {services_to_explicitly_stop}")

    # Convert service names to container names for stopping
    containers_to_stop = {svc_name_to_container_name[s] for s in services_to_explicitly_stop}

    # print(f"🔍 DEBUG: Containers to stop (by name): {containers_to_stop}")

    if not containers_to_stop:
        return []

    # Order the containers to stop: consumers first (reverse topological sort of the subset)
    # This ensures that if A depends on B, and B depends on C, and C is updated,
    # we stop A, then B, then C.
    def get_stop_order(containers_subset):
        ordered_containers = []
        remaining_containers = set(containers_subset)
        
        # Build a local graph for the subset of containers we care about stopping
        local_network_dependents = {c: set() for c in containers_subset}
        for provider_svc_name, consumer_svc_names in network_dependents_graph.items():
            provider_container_name = svc_name_to_container_name.get(provider_svc_name)
            if provider_container_name in containers_subset:
                for consumer_svc_name in consumer_svc_names:
                    consumer_container_name = svc_name_to_container_name.get(consumer_svc_name)
                    if consumer_container_name in containers_subset:
                        local_network_dependents[provider_container_name].add(consumer_container_name)

        while remaining_containers:
            # Find containers that are not network providers for any other container still in 'remaining_containers'
            # (i.e., they are "leaf" consumers in the current subgraph)
            ready_to_stop = set()
            for c in remaining_containers:
                is_provider_for_others_in_subset = False
                for provider, consumers in local_network_dependents.items():
                    if provider == c and any(consumer in remaining_containers for consumer in consumers):
                        is_provider_for_others_in_subset = True
                        break
                if not is_provider_for_others_in_subset:
                    ready_to_stop.add(c)
            
            if not ready_to_stop:
                # Should not happen if graph is acyclic and logic is correct, but as a fallback
                # if there's a cycle or an issue, just add remaining.
                ordered_containers.extend(sorted(list(remaining_containers)))
                break
            
            ordered_containers.extend(sorted(list(ready_to_stop)))
            remaining_containers -= ready_to_stop
        
        return ordered_containers

    return get_stop_order(containers_to_stop)

def docker_compose_pull(auto_yes=False): # Modified: Removed unused auto_yes parameter
    """Pull docker-compose images in configured directories and restart if updates found"""

    config = load_config()
    compose_paths = config.get('docker_compose_paths', [])
    
    if not compose_paths:
        print("ℹ️  No docker-compose directories configured, skipping")
        return None
    
    # Filter out invalid paths (container overlay paths, etc.)
    valid_paths = []
    for path_str in compose_paths:
        # Skip container overlay storage paths
        if '/.local/share/containers/storage/overlay/' in path_str:
            continue
        # Skip other temporary/cache paths
        if any(skip in path_str for skip in ['/tmp/', '/.cache/', '/var/tmp/']):
            continue
        valid_paths.append(path_str)
    
    # Update config to remove invalid paths
    if len(valid_paths) != len(compose_paths):
        config['docker_compose_paths'] = valid_paths
        save_config(config)
        print(f"🧹 Cleaned up {len(compose_paths) - len(valid_paths)} invalid docker-compose paths")
    
    if not valid_paths:
        print("ℹ️  No valid docker-compose directories configured, skipping")
        return None
    
    overall_success = True
    ran_compose_pull = False
    
    for path_str in valid_paths:
        compose_path = Path(path_str)
        updated_images = []
        
        if not compose_path.exists():
            print(f"⚠️  Directory {compose_path} no longer exists, skipping")
            continue
        
        # Find the compose file in this directory
        compose_file = None
        for name in ['docker-compose.yml', 'docker-compose.yaml', 'compose.yml', 'compose.yaml']:
            if (compose_path / name).exists():
                compose_file = name
                break
        
        if not compose_file:
            print(f"⚠️  No compose file found in {compose_path}, skipping")
            continue
        
        # Change to compose directory and run docker-compose pull
        original_cwd = os.getcwd()
        try:
            os.chdir(compose_path)
            
            print(f"\n{'='*50}")
            print(f"Running: Pulling docker-compose images in {compose_path}")
            print(f"Command: docker-compose pull")
            print(f"{'='*50}")
            
            # Snapshot image IDs before pull to detect changes
            pre_pull_digests = {}
            try:
                images_result = subprocess.run(
                    ['docker', 'images', '--format', '{{.Repository}}:{{.Tag}}=={{.ID}}'],
                    capture_output=True, text=True, check=False
                )
                for line in images_result.stdout.splitlines():
                    if '==' not in line:
                        continue
                    name, digest = line.split('==', 1)
                    name = name.strip().replace('docker.io/library/', 'docker.io/')
                    if name.endswith(':latest'):
                        name = name[:-7]  # strip :latest to match compose file references
                    digest = digest.strip()
                    if '<none>' in name:
                        name = name.split(':')[0]
                    pre_pull_digests[name] = digest
            except Exception as e:
                print(f"⚠️  Could not snapshot pre-pull image digests: {e}")
            ran_compose_pull = True
            process = subprocess.Popen(['docker-compose', 'pull'],
                                       stdout=subprocess.PIPE, 
                                       stderr=subprocess.PIPE, 
                                       text=True,
                                       env={**os.environ, 'TERM': 'dumb', 'NO_COLOR': '1'})
            
            # --- Corrected Spinner and Non-Blocking Read ---
            stdout_output = []
            stderr_output = []

            def stream_reader(stream, output_list):
                for stream_line in iter(stream.readline, ''): # Modified: Renamed 'line' to 'stream_line'
                    output_list.append(stream_line)
                stream.close()
                
            stdout_thread = threading.Thread(target=stream_reader, args=(process.stdout, stdout_output))
            stderr_thread = threading.Thread(target=stream_reader, args=(process.stderr, stderr_output))
            stdout_thread.start()
            stderr_thread.start()

            spinner = itertools.cycle(['-', '/', '|', '\\'])
            while process.poll() is None:
                sys.stdout.write(f"\r{next(spinner)} Pulling images...")
                sys.stdout.flush()
                time.sleep(0.1)

            stdout_thread.join()
            stderr_thread.join()
            
            sys.stdout.write("\r" + " " * 20 + "\r") # Clear spinner line
            sys.stdout.flush()

            return_code = process.returncode
            stdout = "".join(stdout_output)
            stderr = "".join(stderr_output)
            # --- End of Correction ---

            if return_code != 0:
                print(f"❌ Docker-compose pull failed in {compose_path} with exit code {return_code}")
                if stdout:
                    print("STDOUT:", stdout)
                if stderr:
                    print("STDERR:", stderr)
                overall_success = False
            else:
                # Compare image IDs after pull to find what actually changed
                try:
                    images_result = subprocess.run(
                        ['docker', 'images', '--format', '{{.Repository}}:{{.Tag}}=={{.ID}}'],
                        capture_output=True, text=True, check=False
                    )
                    post_pull_digests = {}
                    for line in images_result.stdout.splitlines():
                        if '==' not in line:
                            continue
                        name, digest = line.split('==', 1)
                        name = name.strip().replace('docker.io/library/', 'docker.io/')
                        if name.endswith(':latest'):
                            name = name[:-7]  # strip :latest to match compose file references
                        digest = digest.strip()
                        if '<none>' in name:
                            name = name.split(':')[0]
                        post_pull_digests[name] = digest

                    for name, digest in post_pull_digests.items():
                        if '<none>' not in name: # Only consider named images
                            if name in pre_pull_digests and pre_pull_digests[name] != digest:
                                # Only add if not already in list (avoid duplicates from repo-only matching)
                                if name not in updated_images:
                                    updated_images.append(name)
                            elif name not in pre_pull_digests: # Newly pulled image
                                # Only add if not already in list (avoid duplicates)
                                if name not in updated_images:
                                    updated_images.append(name)


                except Exception as e:
                    print(f"⚠️  Could not compare image digests: {e}")

                updates_found = len(updated_images) > 0
                print(f"✅ Docker-compose pull completed successfully in {compose_path}")

                if updates_found:
                    # Get only the network-dependent sidecar(s) that need explicit stopping
                    containers_to_stop_explicitly = build_restart_targets(updated_images, compose_path)

                    if containers_to_stop_explicitly:
                        print(f"🔄 Network-dependent sidecar(s) detected. Stopping {len(containers_to_stop_explicitly)} container(s): {', '.join(containers_to_stop_explicitly)}")
                        # Stop in the order returned by build_restart_targets (consumers first)
                        for container in containers_to_stop_explicitly:
                            print(f"  ⏹️  Stopping {container}...")
                            # Get the container ID before stopping
                            id_result = subprocess.run(['docker', 'ps', '-a', '--filter', f'name={container}', '--format', '{{.ID}}'],
                                                      check=False, capture_output=True, text=True)
                            if id_result.stdout.strip():
                                container_id = id_result.stdout.strip().split()[0]
                                print(f"       Container ID: {container_id}")
                            stop_result = subprocess.run(['docker', 'stop', container], check=False, capture_output=True, text=True)
                            if stop_result.returncode != 0:
                                print(f"       ⚠️  Failed to stop: {stop_result.stderr.strip() if stop_result.stderr else 'unknown error'}")
                            else:
                                # Remove the stopped container to allow recreation
                                rm_result = subprocess.run(['docker', 'rm', container], check=False, capture_output=True, text=True)
                                if rm_result.returncode != 0:
                                    print(f"       ⚠️  Failed to remove: {rm_result.stderr.strip() if rm_result.stderr else 'unknown error'}")
                                else:
                                    print(f"       🗑️  Removed {container}")
                    else:
                        print(f"ℹ️  No network-dependent sidecars detected for updated images")

                    # Now, run docker-compose up -d.
                    # This will:
                    # 1. Recreate any updated services (providers).
                    # 2. Start any services that were explicitly stopped (consumers).
                    # 3. Handle 'depends_on' dependencies automatically.
                    print("🔄 Applying updates with docker-compose up -d...")

                    # Retry docker-compose up in case of transient container dependency issues
                    max_retries = 3
                    retry_count = 0
                    up_success = False
                    up_result = None

                    while retry_count < max_retries and not up_success:
                        # Use Popen for spinner
                        process = subprocess.Popen(
                            ['docker-compose', 'up', '-d'],
                            stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE,
                            text=True
                        )
                        
                        spinner = itertools.cycle(['-', '/', '|', '\\'])
                        while process.poll() is None:
                            sys.stdout.write(f"\r{next(spinner)} Applying updates...")
                            sys.stdout.flush()
                            time.sleep(0.1)
                        
                        sys.stdout.write("\r" + " " * 25 + "\r")  # Clear spinner line
                        sys.stdout.flush()
                        
                        return_code = process.returncode
                        stdout, stderr = process.communicate()
                        
                        if return_code == 0:
                            print("✅ Containers updated and restarted successfully")
                            up_success = True
                        else:
                            retry_count += 1
                            if retry_count < max_retries:
                                print(f"⚠️  docker-compose up attempt {retry_count} failed (exit code {return_code}), retrying...")
                                time.sleep(2)  # Wait before retry
                            else:
                                print(f"❌ docker-compose up failed after {max_retries} attempts with exit code {return_code}")
                                if stderr:
                                    print(f"Error: {stderr.strip()}")
                                failures.append(f"docker-compose up failed in {compose_path} with exit code {return_code}")
                                overall_success = False
                else:
                    print("ℹ️  No updates found, containers not restarted")

        except FileNotFoundError:
            print("❌ docker-compose command not found")
            overall_success = False
        except Exception as e:
            print(f"An error occurred: {e}")
            overall_success = False
            
        finally:
            os.chdir(original_cwd)

        # Print summary of updated images
        if updated_images:
            print(f"\n{'='*50}")
            print("🐳 UPDATED CONTAINERS")
            print(f"{'='*50}")
            for image in dict.fromkeys(updated_images):  # deduplicate preserving order
                print(f"  - {image}")

    return overall_success if ran_compose_pull else None

def docker_system_prune(auto_yes=False):
    """Run docker system prune to clean up unused resources"""
    # Check if docker is installed
    try:
        subprocess.run(['docker', '--version'], check=True, capture_output=True)
    except (subprocess.CalledProcessError, FileNotFoundError):
        return None  # Skip if Docker is not installed

    try:
        docker_prefix = ['docker']

        def run_docker(*args):
            return subprocess.run(docker_prefix + list(args),
                                  check=False, capture_output=True, text=True)

        def permission_denied(result):
            output = f"{result.stdout}\n{result.stderr}".lower()
            return any(message in output for message in (
                "permission denied",
                "cannot connect to the docker daemon at unix:///var/run/docker.sock",
            ))

        def failure_message(result):
            msg = f"Docker system prune failed with exit code {result.returncode}"
            if permission_denied(result):
                msg += "; Docker requires access to a root-owned socket. Add the user to the docker group or run with passwordless sudo"
            detail = (result.stderr or result.stdout).strip()
            if detail:
                msg += f": {detail}"
            return msg

        print(f"\n{'='*50}")
        print("Running: Cleaning up Docker system (prune)")
        print("Command: docker system prune -f")
        print(f"{'='*50}")

        # Root-owned Docker daemons commonly expose a socket that is only
        # accessible to root or members of the docker group.
        result = run_docker('system', 'prune', '-f')
        if result.returncode != 0 and permission_denied(result) and getattr(os, 'geteuid', lambda: 1)() != 0:
            print("⚠️  Docker socket access was denied; retrying with sudo...")
            try:
                docker_prefix = ['sudo', '-n', 'docker']
                elevated_result = run_docker('system', 'prune', '-f')
                if elevated_result.returncode == 0:
                    print("✅ Docker system prune completed successfully with sudo")
                    return True
                result = elevated_result
            except FileNotFoundError:
                pass

        if result.returncode == 0:
            print("✅ Docker system prune completed successfully")
            return True
        elif "dependent containers" in result.stderr or "dependent containers" in result.stdout:
            # Dependent container issue - need more aggressive cleanup
            print("⚠️  Detected dependent container issues, attempting more aggressive cleanup...")

            # Remove stopped containers
            run_docker('container', 'prune', '-f')

            # Remove dangling images
            run_docker('image', 'prune', '-f')

            # Remove unused volumes
            run_docker('volume', 'prune', '-f')

            # Try system prune again
            result = run_docker('system', 'prune', '-f')

            if result.returncode == 0:
                print("✅ Docker system cleanup completed after retry")
                return True
            else:
                msg = failure_message(result)
                print(f"⚠️  {msg}")
                failures.append(msg)
                return False
        else:
            msg = failure_message(result)
            print(f"❌ {msg}")
            failures.append(msg)
            return False

    except Exception as e:
        msg = f"Error during docker system prune: {e}"
        print(f"❌ {msg}")
        failures.append(msg)
        return False

def config_get_bool(config, *keys, default=False):
    """Return a boolean from the config for any of the provided keys.
    Keys may be provided with hyphen or underscore (e.g. 'skip-docker-prune' or 'skip_docker_prune').
    Handles string values like 'true'/'yes' as well as booleans.
    """
    for key in keys:
        if key in config:
            val = config[key]
            if isinstance(val, bool):
                return val
            if isinstance(val, str):
                return val.strip().lower() in ('1', 'true', 'yes', 'y')
            try:
                return bool(val)
            except Exception:
                continue
    return default


def interactive_configure(config, os_type):
    """Interactive configuration writer. Prompts the user for common flags and saves them to config file."""
    print(f"\n{'='*60}")
    print("🛠  Interactive configuration for system-updater")
    print(f"{'='*60}\n")

    def ask_bool(prompt, current=False):
        default_hint = 'Y/n' if current else 'y/N'
        resp = input(f"{prompt} ({default_hint}): ").strip().lower()
        if not resp:
            return bool(current)
        return resp[0] in ('y', '1', 't')

    # Build new config starting from existing config
    new_config = dict(config)

    def set_config_val(key, value):
        # Preserve string representation if original config used strings
        if key in config and isinstance(config[key], str):
            new_config[key] = 'true' if bool(value) else 'false'
        else:
            new_config[key] = value

    # Common options
    set_config_val('no-emoji', ask_bool('Disable emoji icons in output by default?', config_get_bool(config, 'no-emoji', 'no_emoji', False)))
    set_config_val('skip-os-updates', ask_bool('Skip OS updates by default?', config_get_bool(config, 'skip-os-updates', 'skip_os_updates', False)))
    set_config_val('skip-vscode', ask_bool('Skip VS Code extension updates by default?', config_get_bool(config, 'skip-vscode', 'skip_vscode', False)))
    set_config_val('skip-ai-agents', ask_bool('Skip local AI agent CLI updates by default?', config_get_bool(config, 'skip-ai-agents', 'skip_ai_agents', False)))
    set_config_val('skip-vim', ask_bool('Skip vim plugin updates by default?', config_get_bool(config, 'skip-vim', 'skip_vim', False)))
    set_config_val('skip-tmux', ask_bool('Skip tmux plugin updates (TPM) by default?', config_get_bool(config, 'skip-tmux', 'skip_tmux', False)))
    set_config_val('skip-pip', ask_bool('Skip pip package updates by default?', config_get_bool(config, 'skip-pip', 'skip_pip', False)))
    set_config_val('skip-docker-pull', ask_bool('Skip docker-compose pull by default?', config_get_bool(config, 'skip-docker-pull', 'skip_docker_pull', False)))
    set_config_val('skip-docker-prune', ask_bool('Skip docker system prune by default?', config_get_bool(config, 'skip-docker-prune', 'skip_docker_prune', False)))
    set_config_val('skip-tmux', ask_bool('Skip tmux plugin updates (TPM) by default?', config_get_bool(config, 'skip-tmux', 'skip_tmux', False)))
    set_config_val('skip-pip', ask_bool('Skip pip package updates by default?', config_get_bool(config, 'skip-pip', 'skip_pip', False)))
    set_config_val('skip-docker-pull', ask_bool('Skip docker-compose pull by default?', config_get_bool(config, 'skip-docker-pull', 'skip_docker_pull', False)))
    set_config_val('skip-docker-prune', ask_bool('Skip docker system prune by default?', config_get_bool(config, 'skip-docker-prune', 'skip_docker_prune', False)))

    # Platform specific
    if os_type == 'macos':
        set_config_val('skip-homebrew', ask_bool('Skip Homebrew updates by default?', config_get_bool(config, 'skip-homebrew', 'skip_homebrew', False)))
        set_config_val('skip-mas', ask_bool('Skip Mac App Store updates by default?', config_get_bool(config, 'skip-mas', 'skip_mas', False)))
        set_config_val('skip-omz', ask_bool('Skip Oh My Zsh updates by default?', config_get_bool(config, 'skip-omz', 'skip_omz', False)))
    else:
        set_config_val('skip-snap', ask_bool('Skip snap refresh by default?', config_get_bool(config, 'skip-snap', 'skip_snap', False)))
        set_config_val('skip-flatpak', ask_bool('Skip Flatpak updates by default?', config_get_bool(config, 'skip-flatpak', 'skip_flatpak', False)))
        set_config_val('skip-firmware', ask_bool('Skip firmware updates by default?', config_get_bool(config, 'skip-firmware', 'skip_firmware', False)))
        set_config_val('apply-firmware', ask_bool('Automatically apply firmware updates when detected?', config_get_bool(config, 'apply-firmware', 'apply_firmware', False)))
        set_config_val('skip-omz', ask_bool('Skip Oh My Zsh updates by default?', config_get_bool(config, 'skip-omz', 'skip_omz', False)))
        set_config_val('service-restart', ask_bool('Automatically restart services detected by dnf needs-restarting?', config_get_bool(config, 'service-restart', 'service_restart', False)))

    # Docker compose setup question
    enable_docker = ask_bool('Enable docker-compose operations by default?', config.get('docker_compose_enabled', False))
    set_config_val('docker_compose_enabled', enable_docker)

    if enable_docker:
        # Offer to discover compose paths
        if ask_bool('Auto-discover docker-compose paths now and save them in config?', False):
            discovered = [str(p) for p in find_docker_compose_files()]
            print(f"Found {len(discovered)} docker-compose directory(ies)")
            # Preserve list type
            new_config['docker_compose_paths'] = discovered

    # Save the new config
    if save_config(new_config):
        cfg_path = get_config_file()
        print(f"\n✅ Configuration saved to: {cfg_path}")
    else:
        print("\n❌ Failed to save configuration")

    print("\nYou can always edit the file manually or run `system-updater --print-config` to see the effective settings.")
    sys.exit(0)

def main():
    # Detect OS before building the CLI parser so we can expose only relevant flags in --help
    os_type = detect_os()

    # Load user config early so config values can be used as defaults for CLI flags
    config = load_config()

    epilog = """
Example config file (~/.config/system-updater/config.json):

  {
    "skip-docker-prune": true,
    "skip-tmux": true
  }

Keys accept hyphen or underscore styles (e.g. `skip-docker-prune` or `skip_docker_prune`).
Command-line flags override config when provided. Run `--help` to see platform-specific flags.
"""

    parser = argparse.ArgumentParser(
        description='Cross-platform system update script for Linux/macOS with Docker maintenance',
        epilog=epilog,
        formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument('--version', action='version', version=f'%(prog)s {__version__}')
    parser.add_argument('-i', '--interactive', action='store_true', default=config_get_bool(config, 'interactive', 'interactive_mode', False),
                        help='Interactive mode - prompt for user input (default is auto-yes)')

    # Common flags for all platforms (defaults pulled from config)
    parser.add_argument('--skip-os-updates', action='store_true', default=config_get_bool(config, 'skip-os-updates', 'skip_os_updates', False),
                        help='Skip operating system updates (e.g., macOS softwareupdate, apt/dnf upgrade)')
    parser.add_argument('--skip-vscode', action='store_true', default=config_get_bool(config, 'skip-vscode', 'skip_vscode', False),
                        help='Skip Visual Studio Code extension updates')
    parser.add_argument('--skip-ai-agents', action='store_true', default=config_get_bool(config, 'skip-ai-agents', 'skip_ai_agents', False),
                        help='Skip local AI agent CLI updates (e.g., agy, claude, codex, gemini, opencode)')
    parser.add_argument('--skip-vim', action='store_true', default=config_get_bool(config, 'skip-vim', 'skip_vim', False),
                        help='Skip vim plugin updates')
    parser.add_argument('--skip-pip', action='store_true', default=config_get_bool(config, 'skip-pip', 'skip_pip', False),
                        help='Skip pip package updates')
    parser.add_argument('--skip-docker-pull', action='store_true', default=config_get_bool(config, 'skip-docker-pull', 'skip_docker_pull', False),
                        help='Skip docker-compose pull')
    parser.add_argument('--skip-docker-prune', action='store_true', default=config_get_bool(config, 'skip-docker-prune', 'skip_docker_prune', False),
                        help='Skip docker system prune')
    parser.add_argument('--skip-tmux', action='store_true', default=config_get_bool(config, 'skip-tmux', 'skip_tmux', False),
                        help='Skip tmux plugin updates (TPM)')
    parser.add_argument('--no-emoji', action='store_true', default=config_get_bool(config, 'no-emoji', 'no_emoji', False),
                        help='Disable emoji icons in output and use plain ASCII labels instead')
    parser.add_argument('--print-config', action='store_true', default=False,
                        help='Print the effective configuration (config file merged with CLI flags) and exit')
    parser.add_argument('--configure', action='store_true', default=False,
                        help='Run interactive configuration wizard and exit')

    # Platform-specific flags (defaults pulled from config)
    if os_type == 'macos':
        parser.add_argument('--skip-homebrew', action='store_true', default=config_get_bool(config, 'skip-homebrew', 'skip_homebrew', False),
                            help='Skip Homebrew updates (macOS only)')
        parser.add_argument('--skip-mas', action='store_true', default=config_get_bool(config, 'skip-mas', 'skip_mas', False),
                            help='Skip Mac App Store updates (macOS only)')
        parser.add_argument('--skip-omz', action='store_true', default=config_get_bool(config, 'skip-omz', 'skip_omz', False),
                            help='Skip Oh My Zsh update')
    elif os_type in ['omarchy', 'arch', 'ubuntu', 'fedora', 'rhel']:
        parser.add_argument('--skip-snap', action='store_true', default=config_get_bool(config, 'skip-snap', 'skip_snap', False),
                            help='Skip snap refresh (Linux only)')
        parser.add_argument('--skip-flatpak', action='store_true', default=config_get_bool(config, 'skip-flatpak', 'skip_flatpak', False),
                            help='Skip Flatpak updates (Linux only)')
        parser.add_argument('--skip-firmware', action='store_true', default=config_get_bool(config, 'skip-firmware', 'skip_firmware', False),
                            help='Skip firmware updates (Linux only)')
        parser.add_argument('--apply-firmware', action='store_true', default=config_get_bool(config, 'apply-firmware', 'apply_firmware', False),
                            help='Automatically apply firmware updates when detected (runs a forced refresh and applies updates)')
        parser.add_argument('--skip-omz', action='store_true', default=config_get_bool(config, 'skip-omz', 'skip_omz', False),
                            help='Skip Oh My Zsh update')
        parser.add_argument('--service-restart', action='store_true', default=config_get_bool(config, 'service-restart', 'service_restart', False),
                            help='Automatically restart services detected by dnf needs-restarting without confirmation')

    args = parser.parse_args()

    global USE_EMOJI
    USE_EMOJI = not args.no_emoji

    # Print effective config and exit if --print-config is set
    if args.print_config:
        # Reload config to ensure latest values are used
        config = load_config()

        # Compute effective config: start with defaults, override with config file, then CLI flags
        effective_config = {
            'no_emoji': args.no_emoji,
            'skip_os_updates': config_get_bool(config, 'skip-os-updates', 'skip_os_updates', False),
            'skip_vscode': config_get_bool(config, 'skip-vscode', 'skip_vscode', False),
            'skip_ai_agents': config_get_bool(config, 'skip-ai-agents', 'skip_ai_agents', False),
            'skip_vim': config_get_bool(config, 'skip-vim', 'skip_vim', False),
            'skip_pip': config_get_bool(config, 'skip-pip', 'skip_pip', False),
            'skip_docker_pull': config_get_bool(config, 'skip-docker-pull', 'skip_docker_pull', False),
            'skip_docker_prune': config_get_bool(config, 'skip-docker-prune', 'skip_docker_prune', False),
            'skip_tmux': config_get_bool(config, 'skip-tmux', 'skip_tmux', False),
            'interactive': config_get_bool(config, 'interactive', 'interactive_mode', False),
            # Linux-specific options
            'skip_firmware': config_get_bool(config, 'skip-firmware', 'skip_firmware', False),
            'apply_firmware': config_get_bool(config, 'apply-firmware', 'apply_firmware', False),
            'service_restart': config_get_bool(config, 'service-restart', 'service_restart', False),
            'skip_snap': config_get_bool(config, 'skip-snap', 'skip_snap', False),
            'skip_flatpak': config_get_bool(config, 'skip-flatpak', 'skip_flatpak', False),
             # Add any other flags you want to include in the config printout
        }

        # Print the effective config
        print(json.dumps(effective_config, indent=2))
        sys.exit(0)

    # Run interactive configuration wizard and exit if --configure is set
    if args.configure:
        interactive_configure(config, os_type)


    # Default to auto-yes unless interactive flag is set
    auto_yes = not args.interactive

    print("🚀 Starting system update process...")
    print(f"Mode: {'Interactive' if args.interactive else 'Auto-yes'}")
    print(f"Detected OS: {os_type}")

    success_count = 0
    total_tasks = 0
    skipped_tasks = []
    disabled_tasks = []
    completed_tasks = []

    def record_task_result(task_name, result):
        nonlocal success_count, total_tasks
        if result is None:
            skipped_tasks.append(task_name)
            return
        total_tasks += 1
        if result:
            success_count += 1
            completed_tasks.append(task_name)

    if os_type == 'macos':
        # Define macOS tasks
        macos_tasks = [
            (update_macos_system_software, not args.skip_os_updates), # Modified: Removed auto_yes
            (update_homebrew_packages, not args.skip_homebrew), # Modified: Removed auto_yes
            (update_mas_apps, not args.skip_mas), # Modified: Removed auto_yes
            (update_ruby_gems, not args.skip_pip), # Modified: Removed auto_yes
            (update_npm_packages, not args.skip_pip), # Modified: Removed auto_yes
            (update_vim_plugins_vundle, not args.skip_vim), # Modified: Removed auto_yes
            (update_vim_plugins_vimplug, not args.skip_vim), # Added: vim-plug support
            (update_oh_my_zsh, not args.skip_omz), # Modified: Removed auto_yes
            (update_tmux_plugins, not args.skip_tmux), # Modified: Removed auto_yes
        ]

        for task, should_run, *task_args in macos_tasks:
            task_name = task.__name__.replace('_', ' ')
            if should_run:
                record_task_result(task_name, task(*task_args))
            else:
                disabled_tasks.append(task_name)

    elif os_type in ['omarchy', 'arch', 'ubuntu', 'fedora', 'rhel']:
        # System packages
        if args.skip_os_updates:
            disabled_tasks.append(f"{os_type} system package updates")
        else:
            if os_type == 'omarchy':
                record_task_result("Update Omarchy packages", update_omarchy_packages(auto_yes))
            elif os_type == 'arch':
                record_task_result("Update Arch packages", update_arch_packages(auto_yes))
            elif os_type == 'ubuntu':
                package_lists_updated = run_command(['sudo', 'apt', 'update'], "Updating package lists", auto_yes)
                packages_upgraded = run_command(['sudo', 'apt', 'upgrade'], "Upgrading packages", auto_yes)
                record_task_result("Update Ubuntu packages", package_lists_updated and packages_upgraded)
            elif os_type in ['fedora', 'rhel']:
                record_task_result(
                    f"Update {os_type.capitalize()} packages",
                    run_command(['sudo', 'dnf', 'upgrade', '--refresh'], f"Updating {os_type.capitalize()} packages", auto_yes),
                )
        # Other Linux tasks
        linux_tasks = [
            (refresh_snaps, not args.skip_snap), # Modified: Removed auto_yes
            (update_flatpaks, not args.skip_flatpak), # Modified: Removed auto_yes
            (update_pip_packages, not args.skip_pip), # Modified: Removed auto_yes
            (update_vim_plugins_vundle, not args.skip_vim), # Added: Vundle (Linux)
            (update_vim_plugins_vimplug, not args.skip_vim), # Added: vim-plug (Linux)
            (update_tmux_plugins, not args.skip_tmux), # Modified: Removed auto_yes
            (update_firmware, not args.skip_firmware, auto_yes, args.apply_firmware),
        ]
        for task, should_run, *task_args in linux_tasks:
            task_name = task.__name__.replace('_', ' ')
            if should_run:
                record_task_result(task_name, task(*task_args))
            else:
                disabled_tasks.append(task_name)
    else:
        print(f"❌ Unsupported OS: {os_type}")

    if os_type in ['macos', 'omarchy', 'arch', 'ubuntu', 'fedora', 'rhel']:
        if args.skip_vscode:
            disabled_tasks.append("VS Code extension updates")
        else:
            record_task_result("VS Code extension updates", update_vscode_extensions())

        if args.skip_ai_agents:
            disabled_tasks.append("Local AI agent CLI updates")
        else:
            record_task_result("Local AI agent CLI updates", update_ai_agents())

    # Docker operations (cross-platform)
    docker_available = False
    try:
        subprocess.run(['docker', '--version'], check=True, capture_output=True)
        docker_available = True
    except (subprocess.CalledProcessError, FileNotFoundError):
        pass

    if docker_available:
        if args.skip_docker_pull:
            disabled_tasks.append("Docker Compose pull")
        else:
            compose_paths = setup_docker_compose_config(auto_yes)
            if compose_paths or load_config().get('docker_compose_enabled', False):
                record_task_result("Docker Compose pull", docker_compose_pull(auto_yes))
            else:
                skipped_tasks.append("Docker Compose pull (not configured)")
        
        if args.skip_docker_prune:
            disabled_tasks.append("Docker system prune")
        else:
            record_task_result("Docker system prune", docker_system_prune(auto_yes))
    else:
        if not args.skip_docker_pull:
            skipped_tasks.append("Docker Compose pull (Docker not installed)")
        if not args.skip_docker_prune:
            skipped_tasks.append("Docker system prune (Docker not installed)")

    # Check for service restarts at the very end
    if os_type in ['fedora', 'rhel']:
        record_task_result(
            "Check Fedora restart requirements",
            check_fedora_restart_needs(auto_yes, service_restart=args.service_restart),
        )

    # Pending actions summary
    if pending_actions:
        print(f"\n{'='*50}")
        print("🔔 PENDING ACTIONS")
        print(f"{'='*50}")
        for action in pending_actions:
            print(f"  - {action}")

    # Issues / failures summary
    if failures:
        print(f"\n{'='*50}")
        print("🔧 ISSUES / FAILURES")
        print(f"{'='*50}")
        for issue in failures:
            print(f"  - {issue}")

    # Final summary
    print(f"\n{'='*50}")
    print("📊 SUMMARY")
    print(f"{'='*50}")
    print(f"Tasks completed successfully: {success_count}/{total_tasks}")
    if completed_tasks:
        print(f"Tasks completed ({len(completed_tasks)}):")
        for task_name in completed_tasks:
            print(f"  - {task_name}")
    if skipped_tasks:
        print(f"Tasks skipped (not installed or no work configured): {len(skipped_tasks)}")
        for task_name in skipped_tasks:
            print(f"  - {task_name}")
    if disabled_tasks:
        print(f"Tasks disabled by options: {len(disabled_tasks)}")
        for task_name in disabled_tasks:
            print(f"  - {task_name}")

    if total_tasks == 0 and not failures:
        print("ℹ️  No update tasks were run.")
        sys.exit(0)
    elif success_count == total_tasks and not failures:
        print("🎉 All tasks completed successfully!")
        sys.exit(0)
    else:
        print("⚠️  Some tasks failed or need attention. Check the 'ISSUES / FAILURES' and output above for details.")
        sys.exit(1)

if __name__ == "__main__":
    main()
