# macscan: a malware scanner for macOS

A single-file malware scanner for macOS. It uses only the Python standard library, so it needs nothing beyond the `python3` that comes with Apple's Command Line Tools.

It adds to **XProtect**, the malware protection built into macOS, but doesn't replace it. It is not a commercial antivirus: it has no real-time protection or kernel or Endpoint Security hooks, and it only knows the hash signatures you give it. It's good for checking a Mac for common threats: info stealers, adware, backdoors that start at login, and settings that have been tampered with.

## What it checks

| Area | Details |
|---|---|
| **Hash signatures** | Compares the SHA-256 of each file with `signatures/hashes.txt`, `~/.macscan/hashes.txt` and any `--signatures FILE` you pass. |
| **Heuristic rules** (18) | Looks inside files for things malware does: `curl … \| bash`, base64-decode-and-run, reverse shells, fake AppleScript password prompts, Keychain dumping, theft of browser cookies or crypto wallets, stripping the Gatekeeper quarantine flag, tampering with the privacy (TCC) database, crypto miners, and the names of known stealers (AMOS/Atomic, Poseidon, Banshee, Cuckoo…). |
| **Persistence** (programs that start themselves) | LaunchAgents and LaunchDaemons: fake `com.apple.*` labels, programs running from hidden or temp folders, inline download commands, unsigned or ad-hoc-signed programs, and missing targets. Also checks the crontab, login hooks, `rc.local` and `launchd.conf`, and your shell startup files (`.zshrc` etc.). |
| **Security settings** | Gatekeeper, SIP, FileVault, the firewall, automatic updates, and how old the XProtect definitions are. |
| **Configuration** | Configuration profiles that are installed, system proxy or PAC settings (adware often changes these), and known adware or PUP folders. |
| **Other** | Unsigned executables in hidden or temp locations, hidden executables in drop folders, Chrome extensions with broad permissions, and how many files were downloaded in the last 30 days. |
| **ClamAV** (optional) | With `--clamav`, it also runs `clamscan` if it is installed (`brew install clamav && freshclam`). |

## Install

### Installer package (.pkg)

1. Download `macscan-<version>.pkg`. It's on the repo's **Releases** page, or under **Actions → macscan installer → latest run → Artifacts** (that download is a ZIP; unzip it).
2. Double-click the `.pkg`. The package isn't signed with an Apple Developer ID, so macOS will refuse to open it the first time. Go to **System Settings → Privacy & Security**, scroll down, click **Open Anyway** and then follow the installer.
3. Open Terminal and run `macscan`.

This installs the `macscan` command into `/usr/local/bin`. To remove it, run `sudo /usr/local/lib/macscan/uninstall.sh`.

To build the package yourself on a Mac, run `macscan/packaging/build-pkg.sh`. The output goes to `macscan/dist/`. If you have a "Developer ID Installer" certificate, set `SIGN_IDENTITY` to sign the package.

### Run from the folder (no install)

```bash
# Get the folder onto the Mac (git clone, or download the repo as a ZIP), then:
cd macscan
chmod +x macscan.py
xcode-select --install   # only if python3 isn't available yet
```

## Usage

```bash
macscan                       # quick scan of common locations + system audit
macscan scan ~/Downloads      # scan a specific folder
macscan scan --deep ~/        # every file in your home folder, not just risky types
sudo macscan scan --full      # the whole disk (slow)
macscan scan --audit-only     # only the settings and persistence audit
macscan scan --clamav         # also run ClamAV
macscan scan --json report.json
macscan scan --min-severity medium   # hide low and info findings
```

The quick scan covers Downloads, Desktop, Documents, Application Support, `/Applications`, the LaunchAgent and LaunchDaemon folders, `/Users/Shared` and the temp folders.

**Full Disk Access:** some folders (Mail, Safari, other apps' containers) can only be read if the app running the scan has permission. Go to **System Settings → Privacy & Security → Full Disk Access** and add Terminal (or iTerm), then scan again.

### Severities and exit codes

`critical` / `high` mean investigate now. `medium` means worth a look. `low` / `info` are for your information. The exit code is `2` if anything high or critical was found, `1` for medium, and `0` otherwise, so you can use it in scripts.

### Quarantine

```bash
macscan scan --quarantine     # asks before moving high/critical file detections
macscan quarantine list
macscan quarantine restore <id>
macscan quarantine delete <id>
macscan quarantine add /path/to/file
```

Quarantined files go to `~/.macscan/quarantine/<id>/`. They are made read-only and non-executable, and their original path, permissions and SHA-256 are saved so they can be restored.

Findings about persistence and settings are never removed automatically. Read the finding first. To remove a LaunchAgent you don't recognise, run `launchctl bootout gui/$(id -u) ~/Library/LaunchAgents/<file>.plist` and then delete the plist.

### Testing that detection works

The EICAR test file is a harmless string that antivirus programs agree to detect:

```bash
printf '%s' 'X5O!P%@AP[4\PZX54(P^)7CC)7}$EICAR-STANDARD-ANTIVIRUS-TEST-FILE!$H+H*' > /tmp/eicar.com
macscan scan /tmp/eicar.com    # should report CRITICAL (hash + heuristic)
rm /tmp/eicar.com
```

## Adding signatures

Add lines of `sha256  Name` to `~/.macscan/hashes.txt`. Good sources of macOS malware hashes are [MalwareBazaar](https://bazaar.abuse.ch/browse/) (tags `macos`, `dmg`, `AMOS`) and [Objective-See's malware collection](https://objective-see.org/malware.html).

## Scheduled weekly scan (optional)

Save this as `~/Library/LaunchAgents/local.macscan.weekly.plist`, changing the path to where you put `macscan.py`. Then run `launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/local.macscan.weekly.plist`.

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>local.macscan.weekly</string>
  <key>ProgramArguments</key><array>
    <string>/usr/bin/python3</string><string>/Users/YOU/macscan/macscan.py</string>
    <string>scan</string><string>--no-color</string>
    <string>--json</string><string>/Users/YOU/.macscan/last-report.json</string>
  </array>
  <key>StartCalendarInterval</key><dict>
    <key>Weekday</key><integer>0</integer><key>Hour</key><integer>11</integer>
  </dict>
  <key>StandardOutPath</key><string>/Users/YOU/.macscan/last-report.txt</string>
</dict></plist>
```

macscan will list this agent as an `info` finding when it audits persistence. That is expected.

## Tests

```bash
python3 -m unittest discover -s tests -v
```

## If something is found

1. Don't type your password into any prompt you didn't expect.
2. Quarantine the flagged files, and remove any LaunchAgents you don't recognise (see above).
3. If a stealer was found, assume your passwords and browser sessions were taken. From a *different*, clean device, change your important passwords, starting with email and banking. Sign out of all sessions, move any crypto to new wallets, and turn on two-factor authentication.
4. For serious infections, back up your documents, wipe the Mac and reinstall macOS.
