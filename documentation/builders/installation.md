# Installing Phoniebox future3

Welcome! This guide walks you through installing Phoniebox future3 on a Raspberry Pi running **Raspberry Pi OS Lite**.

There are two ways to run the installation:

* **Interactive** — the classic one-line installer that asks its questions in dialogs during setup (see [Install Phoniebox software](#install-phoniebox-software)).
* **Non-interactive (headless)** — the same installer, driven by an answer file or environment variables, without any prompts. Ideal for automated and scripted installations (see [Install without questions](#install-without-questions) and [Non-Interactive Installation](#non-interactive-installation)).

Both modes install the same software; they only differ in how the installation options are supplied.

## Install Raspberry Pi OS Lite

> [!IMPORTANT]
> All Raspberry Pi models are supported. For sufficient performance, **we recommend Pi 2, 3 or Zero 2** (`ARMv7` models). Because Pi 1 or Zero 1 (`ARMv6` models) have limited resources, they are slower (during installation and start up procedure) and might require a bit more work! Pi 4 and 5 are an excess ;-)

Before you can install the Phoniebox software, you need to prepare your Raspberry Pi.

This instruction uses the official [Raspberry Pi Imager](https://www.raspberrypi.com/software/). We recommend using the latest **Raspberry Pi OS Lite** image - Trixie.

### Raspberry Pi Imager

1. Connect a Micro SD card to your computer (preferable an SD card with high read throughput)
1. Start the Raspberry Pi Imager
1. Model: select "No filtering"
1. OS: select **Raspberry Pi OS (other)** and then **Raspberry Pi OS Lite** (64 bit, 32 bit should also work) - the version without Desktop environment
1. Storage: Select your Micro SD card (your card will be formatted)
1. Customize:
    * Hostname: choose hostname for the network (e.g. "phoniebox")
    * Localization: choose according to your location
    * User: choose a username and a password
    * Wifi: provide your wifi settings
    * Remote: enable SSH with "Use password authentication"
1. Click `Write`
1. Confirm the next warning about erasing the SD card with `Yes`
1. Wait for the imaging process to be finished (it'll take a few minutes)
1. Plug the SD into your Pi and optionally connect keyboard, monitor and mouse.

## Install Phoniebox software

Choose the Phoniebox version you want to install. Every version can be installed either **interactively** (the installer asks its questions in dialogs) or **non-interactively** (an answer file or environment variables supply all options). Both modes install the same software and differ only in how the installation options are provided.

* [Stable Release](#stable-release)
* [Pre-Release](#pre-release)
* [Development](#development)
* [Install without questions](#install-without-questions)

Each version below shows the interactive one-liner and the non-interactive variant. All non-interactive details are described under [Non-Interactive Installation](#non-interactive-installation).

After a successful installation, [configure your Phoniebox](configuration.md).

### The installation questions

The installer first checks your system and then asks its questions in
dialogs. Use the arrow keys to move, Space to select a line in a list with
boxes and Enter to continue. **Back** returns to the previous question.
Nothing is installed before you confirm the summary.

* **Recommended** asks where the sound comes from and which RFID reader is
  connected. It installs the Web App and leaves Bluetooth off, unless you
  chose a Bluetooth speaker.
* **Custom** also asks for network options (Wi-Fi hotspot, fixed IP address)
  and extras: kiosk mode, Spotify, Jellyfin, MCP23017 buttons, Samba,
  USB storage,
  Bluetooth and an operating system update.

The summary shows all answers. Select a line to change it or **Install** to
start. The installation then runs on its own. Only the RFID reader asks for
its pins or ports at the end, and Enter keeps the defaults. When Jellyfin is
selected, the installer asks for the server address, an optional fallback
server address and the login after the installation.

The answers are saved in `~/INSTALL-<id>.conf`; see
[Install without questions](#install-without-questions).

Spotify is an optional extra. It needs a Soloist API key and a Spotify
developer app. The installer shows where to get both, see the
[Spotify setup guide](spotify.md#physical-phoniebox-setup).

The Web App can upload files or complete folder trees, organize the audio
library, and delete files or folders, so Samba is off by default. Choose
Samba when you also want direct network access to the complete `shared`
directory, including configuration files. See [Samba](samba.md) for details.

Current Raspberry Pi OS images normally do not need a full operating system
upgrade immediately after imaging, so the operating system update is off by
default. Select it in the extras to run `apt-get full-upgrade` and
`autoremove` first.

> [!TIP]
> Depending on your hardware, this installation might last around 60 minutes (usually it's faster, 20-30 min). It refreshes the package index, installs Phoniebox dependencies and applies settings. Be patient and don't let your computer go to sleep. It might disconnect your SSH connection causing the interruption of the installation process. Consider starting the installation in a terminal multiplexer like 'screen' or 'tmux' to avoid this.

### Stable Release

This will install the latest **stable release** from the *future3/main* branch.

Run it **interactively** — the installer asks its questions in dialogs during setup:

```bash
cd; bash <(wget -qO- https://raw.githubusercontent.com/MiczFlor/RPi-Jukebox-RFID/future3/main/installation/install-jukebox.sh)
```

Or **non-interactively** — pass an answer file:

```bash
cd; bash <(wget -qO- https://raw.githubusercontent.com/MiczFlor/RPi-Jukebox-RFID/future3/main/installation/install-jukebox.sh) --config "$HOME/install_config.env"
```

### Pre-Release

This will install the latest **pre-release** from the *future3/develop* branch.

Run it **interactively**:

```bash
cd; GIT_BRANCH='future3/develop' bash <(wget -qO- https://raw.githubusercontent.com/MiczFlor/RPi-Jukebox-RFID/future3/develop/installation/install-jukebox.sh)
```

Or **non-interactively** — the branch is supplied as an environment variable alongside the answer file:

```bash
cd; GIT_BRANCH='future3/develop' bash <(wget -qO- https://raw.githubusercontent.com/MiczFlor/RPi-Jukebox-RFID/future3/develop/installation/install-jukebox.sh) --config "$HOME/install_config.env"
```

### Development

You can also install a specific branch and/or a fork repository. Update the variables to refer to your desired location. (The URL must not necessarily be updated, unless you have actually updated the file being downloaded.)

> [!IMPORTANT]
> A fork repository must be named '*RPi-Jukebox-RFID*' like the official
> repository.

Run it **interactively**:

```bash
cd; GIT_USER='your-github-user' GIT_BRANCH='feature/my-change' bash <(wget -qO- https://raw.githubusercontent.com/MiczFlor/RPi-Jukebox-RFID/future3/develop/installation/install-jukebox.sh)
```

Or **non-interactively** — the branch and fork variables work in both modes:

```bash
cd; GIT_USER='your-github-user' GIT_BRANCH='feature/my-change' bash <(wget -qO- https://raw.githubusercontent.com/MiczFlor/RPi-Jukebox-RFID/future3/develop/installation/install-jukebox.sh) --config "$HOME/install_config.env"
```

The installer uses HTTPS and fetches only the selected branch with shallow history. Set `GIT_USE_SSH=true` to opt in to SSH access. The installed checkout remains a normal tracking branch, so `git pull` works as usual.

Developers who later need all branches, history and tags can fetch them explicitly:

```bash
git fetch --unshallow origin
git fetch origin --tags
```

> [!NOTE]
> The installer deploys a pre-built Web App bundle matching the exact checked-out commit.
> It never compiles the Web App on the Raspberry Pi and never falls back to a bundle from another commit. If a bundle is unavailable, publish or rerun the Web App CI workflow for that commit before retrying the installation. See the developers [Web App](../developers/webapp.md) documentation for details.

### Install without questions

Every interactive installation saves its answers next to the log as
`~/INSTALL-<id>.conf`. To set up another Phoniebox the same way, copy the
file to it and pass it with `--config`. The installer then asks no questions
and does not reboot on its own:

```bash
cd; bash <(wget -qO- https://raw.githubusercontent.com/MiczFlor/RPi-Jukebox-RFID/future3/main/installation/install-jukebox.sh) --config INSTALL-<id>.conf
```

An answer file has one `KEY=value` per line. Lines starting with `#` are
comments. Values are plain text and are never executed; matching outer quotes
are stripped. Settings that are missing keep their defaults. The installer
stops before installing anything if a setting is unknown or invalid.

The same options can be supplied as environment variables with
`--non-interactive`. See
[Non-Interactive Installation](#non-interactive-installation) for the available
settings and examples.

Behavior without questions:

* An existing installation does **not** abort the installer. It is backed up
  (`EXISTING_INSTALL_ACTION=backup`, the default) or removed
  (`EXISTING_INSTALL_ACTION=remove`) first.
* The welcome and the final reboot prompts are skipped. The calling process is
  responsible for rebooting the Pi afterwards (e.g. `sudo reboot`).
* In `--non-interactive` mode, `ENABLE_RFID_READER=true` (the default) requires
  `RFID_READER_MODULE`; otherwise the installer aborts.
* An answer file with `ENABLE_RFID_READER=true` and `RFID_READER_MODULE`
  configures the reader during the installation. Without a module, the reader
  setup is postponed and the final message shows the commands to run after the
  reboot.
* Readers that normally ask for device/pin selection (e.g. `generic_usb`,
  `generic_nfcpy`, `rc522_spi`) are configured **without any prompts** in
  non-interactive mode: `rc522_spi` uses the default wiring and
  `generic_usb`/`generic_nfcpy` auto-detect a uniquely connected device. If no
  unique device can be determined, the installer aborts with a clear message —
  provide the missing values with `RFID_READER_PARAMS` (e.g. `device_name=...` or
  `spi_ce=0;pin_irq=24`).

The answer file can contain the hotspot password and the Jellyfin password, so
the installer saves it readable for your user only. The Soloist API key is
never saved in it; point to a file that contains the key through
`SPOTIFY_SOLOIST_API_KEY_FILE`. The Jellyfin password is written to the
owner-only secret store `shared/secrets/jellyfin.json`, not to `jukebox.yaml`.

### Non-Interactive Installation

This section describes the non-interactive mode in detail. All options are
supplied either with an answer file passed via `--config <file>` (the format
is described under [Install without questions](#install-without-questions)) or
as environment variables together with `--non-interactive`. The installer then
runs **without any interactive prompts**. This is ideal for automated and
scripted installations.

The commands in the [Stable Release](#stable-release),
[Pre-Release](#pre-release) and [Development](#development) sections show the
non-interactive variant for every version.

#### Config file

Create an answer file on your computer and copy it to the Pi, or create it
directly in your SSH session. The file is a flat `KEY=value` file; no YAML
parser is needed on the Pi:

```bash
cd
cat > install_config.env <<'EOF'
GIT_USER=MiczFlor
GIT_BRANCH=future3/main
ENABLE_STATIC_IP=false
ENABLE_AUTOHOTSPOT=false
DISABLE_BLUETOOTH=true
DISABLE_ONBOARD_AUDIO=true
ENABLE_RFID_READER=true
RFID_READER_MODULE=pn532_i2c_py532
ENABLE_SAMBA=false
ENABLE_WEBAPP=true
ENABLE_KIOSK_MODE=false
UPDATE_RASPI_OS=false
EXISTING_INSTALL_ACTION=backup
EOF
```

Run the installer with the answer file (`--config` implies non-interactive
mode):

```bash
cd; bash <(wget -qO- https://raw.githubusercontent.com/MiczFlor/RPi-Jukebox-RFID/future3/main/installation/install-jukebox.sh) --config "$HOME/install_config.env"
```

Alternatively, pass the options as environment variables and enable
non-interactive mode with the `--non-interactive` flag:

```bash
cd; ENABLE_RFID_READER=false bash <(wget -qO- https://raw.githubusercontent.com/MiczFlor/RPi-Jukebox-RFID/future3/main/installation/install-jukebox.sh) --non-interactive
```

Either way, the Pi does not reboot on its own; run `sudo reboot` when the
installation has finished.

#### RFID reader with configuration values

Readers that need device or pin values (e.g. `generic_nfcpy`, `generic_usb`, `rc522_spi`) receive them through `RFID_READER_PARAMS` — a `;`-separated list of `key=value` pairs. These values are written directly into the reader's `config` section of the generated `shared/settings/rfid.yaml`.

Besides the values, the non-interactive installer also takes care of each reader's **dependencies**: many reader modules ship their own Python packages (`requirements.txt`) and/or driver & system setup (`setup.inc.sh`). By default (`RFID_READER_DEPS=auto`) the installer installs them automatically, exactly like the interactive flow would after confirmation — e.g. for `generic_nfcpy` it installs the `nfcpy` Python package and applies the kernel/udev driver handling (so the reader is accessible without root), and for `rc522_spi` it installs the `pi-rc522` library and enables SPI. Set `RFID_READER_DEPS=no` to skip the dependency installation (e.g. because you manage them yourself). `RFID_READER_DEPS=query` is not allowed in non-interactive mode, because it would prompt for confirmation.

For example, a USB NFC reader (`generic_nfcpy`) identified by the vendor/product ID `usb:072f:2200`:

```bash
cd
cat > install_config.env <<'EOF'
GIT_USER=MiczFlor
GIT_BRANCH=future3/main
ENABLE_RFID_READER=true
RFID_READER_MODULE=generic_nfcpy
RFID_READER_PARAMS="device_path=usb:072f:2200"
ENABLE_SAMBA=false
ENABLE_WEBAPP=true
ENABLE_KIOSK_MODE=false
EXISTING_INSTALL_ACTION=backup
EOF

cd; bash <(wget -qO- https://raw.githubusercontent.com/MiczFlor/RPi-Jukebox-RFID/future3/main/installation/install-jukebox.sh) --config "$HOME/install_config.env"
```

This writes the following reader configuration to `shared/settings/rfid.yaml`:

```yaml
rfid:
  readers:
    read_00:
      module: generic_nfcpy
      config:
        device_path: usb:072f:2200
      same_id_delay: 1.0
      log_ignored_cards: false
      place_not_swipe:
        enabled: false
        card_removal_action:
          alias: pause
```

Other readers use the same mechanism, e.g. `generic_usb` with `RFID_READER_PARAMS="device_name=KKMoon USB Keyboard"` or `rc522_spi` with `RFID_READER_PARAMS="spi_ce=0;pin_irq=24"`.

> [!NOTE]
> Quote the value whenever it contains `;` or spaces (e.g. `RFID_READER_PARAMS="spi_ce=0;pin_irq=24"`). The answer file is read as plain text; matching outer quotes are stripped.

#### Run from a local checkout

Developers who have the repository checked out can start the installer directly from the local copy instead of piping it from GitHub:

```bash
cd ~/RPi-Jukebox-RFID
bash installation/install-jukebox.sh --config ~/install_config.env
```

Environment-variable only variant:

```bash
cd ~/RPi-Jukebox-RFID
ENABLE_RFID_READER=false bash installation/install-jukebox.sh --non-interactive
```

Install your own fork or feature branch:

```bash
cd ~/RPi-Jukebox-RFID
GIT_USER='your-github-user' GIT_BRANCH='feature/my-change' ENABLE_RFID_READER=false bash installation/install-jukebox.sh --non-interactive
```

> [!NOTE]
> The installer always downloads the installation source from GitHub for the configured `GIT_USER`/`GIT_BRANCH` and installs it to `~/RPi-Jukebox-RFID` — running the script from a local checkout does not change that. To test your own fork or feature branch, set `GIT_USER`/`GIT_BRANCH` accordingly (the changes must be pushed). This is the same flow the CI uses in `ci/installation/run_install_common.sh`.

#### Available options

Every option below is a plain shell variable. Values set via the answer file or the environment are kept; anything unset falls back to the listed default. The `Answer file` column marks the settings an answer file accepts; the others are available as environment variables only.

| Variable | Default | Answer file | Description |
| --- | --- | --- | --- |
| `GIT_USER` | `MiczFlor` | yes | GitHub user/organisation the source is downloaded from |
| `GIT_BRANCH` | `future3/main` | yes | Branch to install |
| `GIT_USE_SSH` | `false` | yes | Use SSH instead of HTTPS to fetch the source |
| `EXISTING_INSTALL_ACTION` | `backup` | yes | Handling of an existing installation: `backup` or `remove` |
| `ENABLE_STATIC_IP` | `false` | yes | Configure a static IP address |
| `ENABLE_AUTOHOTSPOT` | `false` | yes | Enable the WiFi autohotspot fallback service |
| `AUTOHOTSPOT_PROFILE` | `Phoniebox_Hotspot` | no | Autohotspot profile name |
| `AUTOHOTSPOT_SSID` | generated | yes | Autohotspot SSID, 1-32 characters |
| `AUTOHOTSPOT_PASSWORD` | generated | yes | Autohotspot password, 8-63 characters |
| `AUTOHOTSPOT_IP` | `10.0.0.1` | no | Autohotspot IP address |
| `AUTOHOTSPOT_COUNTRYCODE` | raspi-config value, otherwise `DE` | yes | Autohotspot WiFi country code, 2 capital letters |
| `DISABLE_BLUETOOTH` | `true` | yes | Disable Bluetooth |
| `DISABLE_BOOT_SCREEN` | `true` | yes | Disable the boot splash screen |
| `DISABLE_BOOT_LOGS_PRINT` | `true` | yes | Disable boot log output |
| `SETUP_MPD` | `true` | no | Set up MPD (Music Player Daemon) |
| `ENABLE_MPD_OVERWRITE_INSTALL` | `true` | yes | Overwrite an existing MPD configuration |
| `UPDATE_RASPI_OS` | `false` | yes | Run `apt-get full-upgrade` and `autoremove` |
| `ENABLE_RFID_READER` | `true` | yes | Set up an RFID reader |
| `RFID_READER_MODULE` | – | yes | Reader module: `rc522_spi`, `generic_usb`, `pn532_i2c_py532`, `mfrc522_i2c`, `rdm6300_serial` or `generic_nfcpy`. Required for `--non-interactive` when a reader is enabled; an answer file without a module postpones the reader setup. |
| `RFID_READER_PARAMS` | – | yes | Reader parameters for non-interactive configuration, `key=value` pairs separated by `;` (e.g. `device_path=usb:072f:2200` for `generic_nfcpy`). Only needed for readers that cannot determine a unique default automatically — see [RFID reader with configuration values](#rfid-reader-with-configuration-values). |
| `RFID_READER_DEPS` | `auto` | yes | Install the reader's Python packages (`requirements.txt`) and driver/system setup (`setup.inc.sh`): `auto` installs them, `no` skips them. `query` is not allowed in non-interactive mode (it would prompt). |
| `ENABLE_MCP23017` | `false` | yes | Enable MCP23017 buttons |
| `MCP23017_ADDRESS` | `0x20` | yes | MCP23017 I2C address, `0x20` to `0x27` |
| `MCP23017_I2C_BUS` | `1` | yes | MCP23017 I2C bus, 0 to 6 |
| `ENABLE_SAMBA` | `false` | yes | Enable Samba network shares |
| `ENABLE_USB_STORAGE` | `true` | yes | Install and enable the USB storage service |
| `ENABLE_JELLYFIN` | `false` | yes | Configure the Jellyfin player backend and its secret-backed login |
| `JELLYFIN_HOST` | – | yes | Jellyfin server URL, e.g. `http://jellyfin.local:8096` |
| `JELLYFIN_FALLBACK_HOST` | – | no | Optional fallback URL for the same Jellyfin server; an empty value keeps an existing entry |
| `JELLYFIN_USERNAME` | – | yes | Jellyfin username |
| `JELLYFIN_PASSWORD` | – | yes | Jellyfin password |
| `ENABLE_WEBAPP` | `true` | yes | Install the Web App |
| `ENABLE_WEBAPP_PROD_DOWNLOAD` | `release-only` | yes | Web App bundle download mode: `release-only` or `true`; `false` is unsupported |
| `ENABLE_KIOSK_MODE` | `false` | yes | Launch the Web App in kiosk mode on boot |
| `DISABLE_ONBOARD_AUDIO` | `false` | yes | Disable the Pi's on-chip audio (recommended with external sound cards) |
| `HIFIBERRY_BOARD` | – | yes | HiFiBerry HAT overlay: `hifiberry-dac`, `hifiberry-dacplus`, `hifiberry-dacplushd`, `hifiberry-dacplusadc`, `hifiberry-dacplusadcpro`, `hifiberry-digi`, `hifiberry-digi-pro`, `hifiberry-amp` or `hifiberry-amp3` |
| `SETUP_SPOTIFY` | `false` | yes | Install Spotify playback support (Soloist + Web App OAuth) |
| `SPOTIFY_CLIENT_ID` | – | yes | Spotify developer app client ID |
| `SPOTIFY_REDIRECT_URI` | `http://127.0.0.1:3000/api/v1/spotify/oauth/callback` | yes | Exact OAuth redirect URI of the Spotify developer app |
| `SPOTIFY_DEVICE_NAME` | `Phoniebox` | yes | Name under which the Phoniebox appears in Spotify apps |
| `SPOTIFY_SOLOIST_API_KEY_FILE` | – | yes | Path to a file that contains the Soloist API key |
| `SPOTIFY_SOLOIST_API_KEY` | – | no | Soloist API key for `--non-interactive`; prefer `SPOTIFY_SOLOIST_API_KEY_FILE` |

`ENABLE_STATIC_IP` and `ENABLE_AUTOHOTSPOT` cannot both be `true`. Enabling
`ENABLE_AUTOHOTSPOT` leaves the IP address dynamic. `ENABLE_KIOSK_MODE` and
`SETUP_SPOTIFY` require `ENABLE_WEBAPP=true`.

The Spotify and Jellyfin options supply the values that the interactive
installation asks for. Jellyfin needs the server URL plus a username and
password; the login token inherits the library permissions of that user. The
optional fallback address names a second URL for the same server and is used
when the preferred address cannot be reached; see the
[Jellyfin guide](jellyfin.md#server-address-fallback). In interactive mode,
Jellyfin asks for the server address, the optional fallback address and the
login after the installation.

The installer prepares the shared runtime directories `shared/cache/covers`,
`shared/cache/jellyfin`, and `shared/secrets` for the installation user. The
secret store directory is readable only by that user, and secret files are
created with owner-only permissions.

The installer prints the log file path to the console (e.g. `INSTALLATION_LOGFILE=/home/pi/INSTALL-1234567890.log`) so a calling process can follow the installation live — see [Logs](#logs) below.

### Logs

To follow the installation closely, use this command in another terminal.

```bash
cd; tail -f INSTALL-<fullname>.log
```

## USB storage

The installer enables USB storage by default. The
`phoniebox-usb-storage.service` mounts supported USB filesystems below the MPD
music directory:

```text
shared/audiofolders/usb/<UUID>
```

Supported filesystems are vfat/FAT32, exFAT, ext4 and NTFS. Mounts use
`nosuid,nodev,noexec`; the service never formats, repairs or force-unmounts.
Root, boot and swap disks and the disk of a USB boot system are never mounted
automatically. Local media appear in the library as `usb/<UUID>`; reserved
`.phoniebox` paths are hidden and locked for file management.

The Web App's **USB Storage** settings section lists the connected media,
shows read-only state and offers safe eject. A medium that is busy is not
removed. Set `ENABLE_USB_STORAGE=false` to leave the service uninstalled.

An ext4 medium with foreign ownership is not writable by the jukebox user. In
interactive installations the installer asks once per connected ext4 medium
whether to take ownership; the default is No. Non-interactive installations
never ask and never change ownership. Run the interactive installer again
with the medium attached to adopt it.

Check the service on the Pi:

```bash
systemctl status phoniebox-usb-storage.service
cat /run/phoniebox-usb-storage.json
```

Docker does not support USB passthrough; the storage manager reports the
service as unavailable there.
