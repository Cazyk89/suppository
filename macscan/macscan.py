#!/usr/bin/env python3
"""
macscan - a lightweight malware scanner for macOS.

Uses only the Python standard library (works with the python3 that ships
with Apple's Command Line Tools, Python 3.9+).

What it does:
  * File scan   - SHA-256 hash matching against a signature database and
                  heuristic content rules for scripts, plists and binaries.
  * System audit- Gatekeeper, SIP, FileVault, firewall, XProtect, persistence
                  locations (LaunchAgents/Daemons, cron, login hooks),
                  configuration profiles and known adware paths.
  * Quarantine  - moves flagged files into ~/.macscan/quarantine (no exec
                  permissions) with metadata so they can be restored.
  * ClamAV      - if `clamscan` is installed, it is used as an extra engine.

It complements, and does not replace, Apple's built-in XProtect.
"""
from __future__ import annotations

import argparse
import datetime as _dt
import hashlib
import json
import os
import platform
import plistlib
import re
import shutil
import stat
import subprocess
import sys
import uuid
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Iterable, Iterator

VERSION = "1.0.0"

HERE = Path(__file__).resolve().parent
DEFAULT_SIG_FILE = HERE / "signatures" / "hashes.txt"
HOME = Path.home()
STATE_DIR = Path(os.environ.get("MACSCAN_HOME", HOME / ".macscan"))
QUARANTINE_DIR = STATE_DIR / "quarantine"

MAX_CONTENT_BYTES = 8 * 1024 * 1024      # heuristics read at most this much
MAX_HASH_BYTES = 512 * 1024 * 1024       # skip hashing files larger than this

SEVERITY_ORDER = {"info": 0, "low": 1, "medium": 2, "high": 3, "critical": 4}

# Directories that are noisy, huge, or protected and not worth walking.
SKIP_DIRS = {
    ".git", "node_modules", ".Trash", "Caches", "CoreSimulator",
    ".npm", ".cargo", ".rustup", "DerivedData", ".venv", "__pycache__",
    "Photos Library.photoslibrary", "Music", "Containers",
}
SKIP_PREFIXES = ("/System/Volumes", "/dev", "/private/var/vm", "/Volumes/Recovery")

# Extensions considered "interesting" by the default (quick) file scan.
INTERESTING_EXT = {
    "", ".sh", ".bash", ".zsh", ".command", ".tool", ".py", ".pl", ".rb",
    ".js", ".jxa", ".scpt", ".applescript", ".plist", ".dylib", ".so",
    ".app", ".pkg", ".dmg", ".jar", ".php", ".bin", ".macho", ".exe",
}

MACHO_MAGICS = {
    b"\xfe\xed\xfa\xce", b"\xce\xfa\xed\xfe",   # 32-bit
    b"\xfe\xed\xfa\xcf", b"\xcf\xfa\xed\xfe",   # 64-bit
    b"\xca\xfe\xba\xbe", b"\xbe\xba\xfe\xca",   # fat / universal
}


# --------------------------------------------------------------------------
# Data model
# --------------------------------------------------------------------------
@dataclass
class Finding:
    severity: str
    category: str
    title: str
    path: str = ""
    detail: str = ""
    rule: str = ""

    def sort_key(self):
        return (-SEVERITY_ORDER.get(self.severity, 0), self.category, self.path)


@dataclass
class Report:
    started: str
    host: str
    macos: str
    findings: list = field(default_factory=list)
    files_scanned: int = 0
    files_skipped: int = 0
    errors: int = 0
    finished: str = ""

    def add(self, f: Finding):
        self.findings.append(f)


# --------------------------------------------------------------------------
# Heuristic rules
# --------------------------------------------------------------------------
@dataclass
class Rule:
    id: str
    severity: str
    description: str
    pattern: re.Pattern
    # Only apply to text-like files (scripts/plists) rather than binaries.
    text_only: bool = True


def _r(p: str) -> re.Pattern:
    return re.compile(p.encode(), re.IGNORECASE)


RULES: list[Rule] = [
    Rule("EICAR", "critical", "EICAR antivirus test file",
         re.compile(rb"X5O!P%@AP\[4\\PZX54\(P\^\)7CC\)7\}\$EICAR-STANDARD-ANTIVIRUS-TEST-FILE!\$H\+H\*"),
         text_only=False),
    Rule("DOWNLOAD_PIPE_SHELL", "high",
         "Downloads code and pipes it straight into a shell/interpreter",
         _r(r"(curl|wget)\s[^|\n]{0,300}\|\s*(sudo\s+)?(ba|z|k)?sh\b|"
            r"(curl|wget)\s[^|\n]{0,300}\|\s*(python3?|perl|ruby|osascript)\b")),
    Rule("BASE64_EXEC", "high",
         "Decodes base64 and executes the result",
         _r(r"base64\s+(-d|-D|--decode)[^\n]{0,200}\|\s*(ba|z)?sh\b|"
            r"exec\(\s*(base64\.)?b64decode|eval\(\s*(atob|base64_decode)\(")),
    Rule("REVERSE_SHELL", "critical", "Reverse shell pattern",
         _r(r"/dev/tcp/\d{1,3}(\.\d{1,3}){3}/\d+|"
            r"\bnc(at)?\s+(-e|-c)\s|"
            r"socket\.socket\([^)]*\)[\s\S]{0,400}(os\.dup2|subprocess\.call\(\s*\[\s*['\"]/bin/(ba|z)?sh)|"
            r"bash\s+-i\s+>&\s*/dev/tcp")),
    Rule("FAKE_PASSWORD_PROMPT", "high",
         "AppleScript dialog that asks for a password (common stealer trick)",
         _r(r"display dialog[^\n]{0,300}(password|passwort|mot de passe)[^\n]{0,300}hidden answer")),
    Rule("KEYCHAIN_DUMP", "high", "Dumps or reads Keychain secrets",
         _r(r"security\s+(dump-keychain|find-generic-password\s+[^\n]*-w|find-internet-password\s+[^\n]*-w)|"
            r"login\.keychain(-db)?[^\n]{0,100}(curl|zip|ditto|cp)\b")),
    Rule("BROWSER_DATA_THEFT", "high",
         "Collects browser cookies/login databases alongside network exfiltration",
         _r(r"(Login Data|Cookies\.binarycookies|cookies\.sqlite|logins\.json|Local State)"
            r"[\s\S]{0,2000}(curl|https?://|requests\.post|urllib)")),
    Rule("CRYPTO_WALLET_THEFT", "high", "Targets cryptocurrency wallet files",
         _r(r"(Exodus/exodus\.wallet|Electrum/wallets|Ledger Live|atomic/Local Storage|"
            r"nkbihfbeogaeaoehlefnkodbefgpgknn)[\s\S]{0,2000}(curl|zip|ditto|https?://)")),
    Rule("GATEKEEPER_BYPASS", "medium",
         "Strips the quarantine attribute or disables Gatekeeper",
         _r(r"xattr\s+(-[a-z]*d[a-z]*|-c)\s[^\n]{0,80}com\.apple\.quarantine|"
            r"xattr\s+-c?r?c\b|spctl\s+--master-disable|spctl\s+--global-disable")),
    Rule("SECURITY_DISABLE", "high", "Tries to disable macOS security features",
         _r(r"csrutil\s+disable|defaults\s+write\s+[^\n]*com\.apple\.(alf|LaunchServices)[^\n]*(0|false)|"
            r"tccutil\s+reset\s+All|launchctl\s+(unload|bootout)[^\n]*com\.apple\.(XProtect|MRT)")),
    Rule("TCC_TAMPER", "high", "Modifies the privacy (TCC) database directly",
         _r(r"TCC\.db[^\n]{0,200}(INSERT|UPDATE|REPLACE)|sqlite3[^\n]*TCC\.db")),
    Rule("PERSISTENCE_INSTALL", "medium",
         "Script installs a LaunchAgent/LaunchDaemon or login hook",
         _r(r"(cp|mv|tee|cat\s*>|>)\s*[^\n]{0,200}Library/Launch(Agents|Daemons)/|"
            r"launchctl\s+(load|bootstrap)\s|defaults\s+write\s+com\.apple\.loginwindow\s+LoginHook")),
    Rule("HIDDEN_EXEC_TMP", "medium", "Drops and executes hidden files in temp dirs",
         _r(r"(/tmp|/private/tmp|/var/tmp|/Users/Shared)/\.[\w.-]+[^\n]{0,80}(chmod\s+\+x|&&\s*\./|nohup)")),
    Rule("MINER", "high", "Cryptocurrency miner indicators",
         _r(r"stratum\+tcp://|\bxmrig\b|--donate-level|cryptonight|minexmr|nanopool\.org"),
         text_only=False),
    Rule("OBFUSCATED_SHELL", "medium", "Heavily obfuscated shell/eval payload",
         _r(r"eval\s*\"?\$\(\s*echo\s+[A-Za-z0-9+/=]{200,}|"
            r"(\\x[0-9a-f]{2}){60,}")),
    Rule("PYTHON_IN_MEMORY", "medium", "Python exec of remote content",
         _r(r"exec\(\s*(urllib\.request\.)?urlopen\(|exec\(\s*requests\.get\(")),
    Rule("SCREEN_CAPTURE_EXFIL", "medium", "Silent screen capture combined with upload",
         _r(r"screencapture\s+-x[\s\S]{0,500}(curl|https?://)")),
    Rule("KNOWN_STEALER_STRINGS", "critical",
         "Strings associated with known macOS stealers (AMOS/Atomic, Poseidon, Banshee, Cuckoo, MetaStealer)",
         _r(r"(Atomic\s?Stealer|AMOS\s?Stealer|PoseidonStealer|BansheeStealer|CuckooStealer|"
            r"MetaStealer|RealstStealer|/joinsystem|FileGrabber.*Notes.*Keychain)"),
         text_only=False),
]


def is_macho(head: bytes) -> bool:
    return head[:4] in MACHO_MAGICS


def looks_text(data: bytes) -> bool:
    if not data:
        return True
    sample = data[:4096]
    if b"\x00" in sample:
        return False
    nontext = sum(1 for b in sample if b < 9 or (13 < b < 32))
    return nontext / len(sample) < 0.05


# Cheap literal pre-filter: a rule's regex only runs if one of its keywords
# appears in the (lower-cased) file. Case-insensitive byte regexes are slow,
# and almost all files contain none of these words.
KEYWORDS: dict[str, tuple[bytes, ...]] = {
    "EICAR": (b"eicar",),
    "DOWNLOAD_PIPE_SHELL": (b"curl", b"wget"),
    "BASE64_EXEC": (b"base64", b"b64decode", b"atob"),
    "REVERSE_SHELL": (b"/dev/tcp", b"nc ", b"ncat ", b"socket.socket"),
    "FAKE_PASSWORD_PROMPT": (b"display dialog",),
    "KEYCHAIN_DUMP": (b"keychain", b"security "),
    "BROWSER_DATA_THEFT": (b"login data", b"cookies", b"logins.json", b"local state"),
    "CRYPTO_WALLET_THEFT": (b"exodus", b"electrum", b"ledger live", b"atomic", b"nkbihfbeog"),
    "GATEKEEPER_BYPASS": (b"xattr", b"spctl"),
    "SECURITY_DISABLE": (b"csrutil", b"defaults", b"tccutil", b"launchctl"),
    "TCC_TAMPER": (b"tcc.db",),
    "PERSISTENCE_INSTALL": (b"launchagents", b"launchdaemons", b"launchctl", b"loginhook"),
    "HIDDEN_EXEC_TMP": (b"/tmp/.", b"/users/shared/."),
    "MINER": (b"stratum", b"xmrig", b"donate-level", b"cryptonight", b"minexmr", b"nanopool"),
    "OBFUSCATED_SHELL": (b"eval", b"\\x"),
    "PYTHON_IN_MEMORY": (b"exec(",),
    "SCREEN_CAPTURE_EXFIL": (b"screencapture",),
    "KNOWN_STEALER_STRINGS": (b"stealer", b"/joinsystem", b"filegrabber"),
}

# Documentation commonly *describes* risky commands (e.g. "curl ... | bash"
# install instructions), so hits in these files are reported as low.
DOC_EXT = {".md", ".markdown", ".rst", ".txt", ".html", ".htm", ".adoc", ".1", ".man"}
DOC_NAMES = {"readme", "metadata", "pkg-info", "changelog", "changes", "news", "install", "license"}


def is_doc_file(path: Path) -> bool:
    return path.suffix.lower() in DOC_EXT or path.stem.lower() in DOC_NAMES


def apply_rules(data: bytes) -> list[Rule]:
    text = looks_text(data)
    lowered = data.lower()
    hits = []
    for rule in RULES:
        if rule.text_only and not text:
            continue
        kws = KEYWORDS.get(rule.id)
        if kws and not any(k in lowered for k in kws):
            continue
        if rule.pattern.search(data):
            hits.append(rule)
    return hits


# --------------------------------------------------------------------------
# Signatures
# --------------------------------------------------------------------------
def load_signatures(paths: Iterable[Path]) -> dict[str, str]:
    """Load 'sha256  name' lines. '#' starts a comment."""
    sigs: dict[str, str] = {}
    for p in paths:
        if not _exists(p):
            continue
        for line in p.read_text(errors="replace").splitlines():
            line = line.split("#", 1)[0].strip()
            if not line:
                continue
            parts = line.split(None, 1)
            h = parts[0].lower()
            if re.fullmatch(r"[0-9a-f]{64}", h):
                sigs[h] = parts[1].strip() if len(parts) > 1 else "Known malware"
    return sigs


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


# --------------------------------------------------------------------------
# Helpers for calling macOS tools
# --------------------------------------------------------------------------
def run(cmd: list[str], timeout: int = 30) -> tuple[int, str]:
    if not shutil.which(cmd[0]):
        return 127, ""
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return p.returncode, (p.stdout or "") + (p.stderr or "")
    except (subprocess.TimeoutExpired, OSError) as e:
        return 1, str(e)


def _safe(fn, p) -> bool:
    """Path checks raise PermissionError on protected paths in Python < 3.12."""
    try:
        return fn(p)
    except OSError:
        return False


def _exists(p) -> bool:
    return _safe(lambda x: Path(x).exists(), p)


def _is_dir(p) -> bool:
    return _safe(lambda x: Path(x).is_dir(), p)


def _is_file(p) -> bool:
    return _safe(lambda x: Path(x).is_file(), p)


def is_macos() -> bool:
    return sys.platform == "darwin"


def codesign_info(path: Path) -> tuple[bool, str]:
    """Return (signed_and_valid, authority/teamid summary)."""
    code, out = run(["codesign", "-dv", "--verbose=2", str(path)], timeout=20)
    if code == 127:
        return True, "codesign unavailable"
    if code != 0:
        return False, "unsigned or invalid signature"
    authority = re.findall(r"Authority=(.+)", out)
    team = re.search(r"TeamIdentifier=(.+)", out)
    vcode, _ = run(["codesign", "--verify", "--deep", "--strict", str(path)], timeout=30)
    summary = (authority[0] if authority else "ad-hoc") + (f" (team {team.group(1)})" if team else "")
    if "Signature=adhoc" in out:
        return False, "ad-hoc signed (no developer identity)"
    return vcode == 0, summary


# --------------------------------------------------------------------------
# File scanning
# --------------------------------------------------------------------------
def iter_files(roots: list[Path], deep: bool, follow_symlinks: bool = False) -> Iterator[Path]:
    for root in roots:
        root = root.expanduser()
        if _is_file(root):
            yield root
            continue
        for dirpath, dirnames, filenames in os.walk(root, followlinks=follow_symlinks, onerror=lambda e: None):
            if dirpath.startswith(SKIP_PREFIXES):
                dirnames[:] = []
                continue
            dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
            for name in filenames:
                p = Path(dirpath) / name
                if not deep and p.suffix.lower() not in INTERESTING_EXT:
                    continue
                yield p


def scan_file(path: Path, sigs: dict[str, str], report: Report):
    try:
        st = path.lstat()
    except OSError:
        report.errors += 1
        return
    if not stat.S_ISREG(st.st_mode) or st.st_size == 0:
        report.files_skipped += 1
        return
    try:
        if st.st_size <= MAX_HASH_BYTES:
            digest = sha256_file(path)
            if digest in sigs:
                report.add(Finding("critical", "signature", f"Known malware: {sigs[digest]}",
                                   str(path), f"sha256 {digest}", "HASH"))
        with open(path, "rb") as fh:
            data = fh.read(MAX_CONTENT_BYTES)
    except (OSError, PermissionError):
        report.errors += 1
        return
    report.files_scanned += 1

    doc = is_doc_file(path)
    for rule in apply_rules(data):
        sev = rule.severity
        detail = ""
        if doc and rule.id != "EICAR":
            sev, detail = "low", "found in a documentation file (likely describes, not runs, the command)"
        report.add(Finding(sev, "heuristic", rule.description, str(path), detail, rule.id))

    # Executable Mach-O files sitting in odd, user-writable places.
    if is_macho(data[:4]) and (st.st_mode & 0o111):
        sp = str(path)
        if re.match(r"^(/private)?/(tmp|var/tmp)/|^/Users/Shared/|/\.[^/]+/[^/]+$", sp) and \
                "/.git/" not in sp:
            signed, info = codesign_info(path) if is_macos() else (True, "")
            if not signed:
                report.add(Finding("medium", "heuristic",
                                   "Unsigned executable in a hidden or temporary location",
                                   sp, info, "SUSPICIOUS_LOCATION"))


def clamav_scan(roots: list[Path], report: Report):
    binary = shutil.which("clamscan")
    if not binary:
        return False
    cmd = [binary, "-r", "--infected", "--no-summary"] + [str(r.expanduser()) for r in roots]
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=6 * 3600)
    except (subprocess.TimeoutExpired, OSError):
        report.errors += 1
        return True
    for line in p.stdout.splitlines():
        m = re.match(r"(.+): (.+) FOUND$", line)
        if m:
            report.add(Finding("critical", "clamav", f"ClamAV: {m.group(2)}", m.group(1), "", "CLAMAV"))
    return True


# --------------------------------------------------------------------------
# System audit
# --------------------------------------------------------------------------
PERSISTENCE_DIRS = [
    HOME / "Library/LaunchAgents",
    Path("/Library/LaunchAgents"),
    Path("/Library/LaunchDaemons"),
    Path("/Library/StartupItems"),
]

# Paths dropped by common macOS adware/malware families.
KNOWN_BAD_PATHS = [
    ("~/Library/Application Support/.com.apple.updates", "Hidden fake Apple updater"),
    ("~/Library/Application Support/com.pcv.hlpramc", "Adware helper"),
    ("~/Library/Application Support/amc", "Advanced Mac Cleaner (PUP)"),
    ("~/Library/Application Support/MacKeeper Helper", "MacKeeper helper (PUP)"),
    ("/Library/Application Support/VSearch", "VSearch adware"),
    ("/Library/Application Support/Genieo", "Genieo adware"),
    ("~/Library/Application Support/Genieo", "Genieo adware"),
    ("/Library/Application Support/macAutoFixer", "Mac Auto Fixer (PUP)"),
    ("~/Library/Application Support/.helper", "Hidden helper (Shlayer/Bundlore pattern)"),
    ("/Library/Application Support/Spigot", "Spigot adware"),
    ("~/Library/Safari/Extensions/Searchme.safariextz", "Searchme adware"),
    ("/var/root/.mitmproxy", "Traffic interception proxy (verify you installed this)"),
    ("~/.local/share/.updater", "Hidden updater dropper"),
    ("/Users/Shared/.local", "Hidden payload directory in Shared"),
]

SUSPICIOUS_LABEL = re.compile(
    r"(com\.apple\.[a-z]{6,}\d|^com\.[a-z]{8,}\.[a-z]{8,}$|"
    r"^[a-z0-9]{20,}$|update(r|s)?\.(agent|helper)$|mitmproxy|"
    r"search(mine|baron|marquis)|genieo|pcv|amc|bundlore|shlayer)", re.I)


def _program_of(plist: dict) -> str:
    prog = plist.get("Program")
    if not prog:
        args = plist.get("ProgramArguments") or []
        prog = args[0] if args else ""
    return str(prog)


def audit_launch_items(report: Report, sigs: dict[str, str]):
    for d in PERSISTENCE_DIRS:
        if not _is_dir(d):
            continue
        try:
            entries = sorted(d.iterdir())
        except OSError:
            report.errors += 1
            continue
        for p in entries:
            if p.suffix != ".plist":
                if d.name == "StartupItems":
                    report.add(Finding("medium", "persistence",
                                       "Legacy StartupItem present (deprecated mechanism)", str(p)))
                continue
            try:
                with open(p, "rb") as fh:
                    pl = plistlib.load(fh)
            except Exception:
                report.add(Finding("low", "persistence", "Unreadable/malformed launch plist", str(p)))
                continue
            label = str(pl.get("Label", p.stem))
            prog = _program_of(pl)
            args = " ".join(map(str, pl.get("ProgramArguments") or []))
            reasons = []
            sev = "info"

            if label.startswith("com.apple.") and not str(p).startswith("/System"):
                reasons.append("uses an Apple label outside /System")
                sev = "high"
            if SUSPICIOUS_LABEL.search(label):
                reasons.append("label matches a known adware/malware naming pattern")
                sev = max(sev, "medium", key=SEVERITY_ORDER.get)
            if re.search(r"(/tmp/|/private/tmp/|/Users/Shared/|/\.[^/]+/)", prog):
                reasons.append(f"runs from a hidden or temporary location: {prog}")
                sev = max(sev, "high", key=SEVERITY_ORDER.get)
            if re.search(r"(curl|wget|base64|osascript\s+-e|python[\d.]*\s+-c|bash\s+-c|sh\s+-c)", args):
                reasons.append("runs an inline script/download command")
                sev = max(sev, "high", key=SEVERITY_ORDER.get)

            if prog:
                target = Path(prog)
                if not _exists(target):
                    reasons.append(f"target program is missing: {prog}")
                    sev = max(sev, "low", key=SEVERITY_ORDER.get)
                else:
                    if _is_file(target):
                        scan_file(target, sigs, report)
                        if is_macos():
                            signed, info = codesign_info(target)
                            if not signed:
                                reasons.append(f"program is {info}")
                                sev = max(sev, "medium", key=SEVERITY_ORDER.get)

            title = f"Launch item '{label}'"
            if reasons:
                report.add(Finding(sev, "persistence", title, str(p), "; ".join(reasons), "LAUNCH_ITEM"))
            else:
                report.add(Finding("info", "persistence", title, str(p), f"program: {prog or '(none)'}",
                                   "LAUNCH_ITEM"))


def audit_cron_and_hooks(report: Report):
    code, out = run(["crontab", "-l"])
    if code == 0 and out.strip() and "no crontab" not in out:
        jobs = [l for l in out.splitlines() if l.strip() and not l.startswith("#")]
        if jobs:
            sev = "high" if re.search(r"curl|wget|base64|/tmp/|osascript", out) else "low"
            report.add(Finding(sev, "persistence", f"User crontab has {len(jobs)} job(s)", "crontab",
                               " | ".join(jobs)[:500], "CRON"))
    code, out = run(["defaults", "read", "com.apple.loginwindow", "LoginHook"])
    if code == 0 and out.strip():
        report.add(Finding("high", "persistence", "Login hook configured", "com.apple.loginwindow",
                           out.strip(), "LOGIN_HOOK"))
    for rc in ("/etc/rc.local", "/etc/launchd.conf"):
        if _exists(Path(rc)):
            report.add(Finding("medium", "persistence", f"{rc} exists (rarely legitimate)", rc,
                               "", "RC_FILE"))
    for shellrc in (".zshrc", ".zprofile", ".bash_profile", ".bashrc", ".zshenv", ".profile"):
        p = HOME / shellrc
        if _is_file(p):
            try:
                data = p.read_bytes()[:MAX_CONTENT_BYTES]
            except OSError:
                continue
            for rule in apply_rules(data):
                report.add(Finding(rule.severity, "persistence",
                                   f"Shell startup file: {rule.description}", str(p), "", rule.id))


def audit_security_settings(report: Report):
    checks = []
    code, out = run(["spctl", "--status"])
    if code != 127:
        ok = "enabled" in out and "disabled" not in out
        checks.append(("Gatekeeper", ok, out.strip(), "high"))
    code, out = run(["csrutil", "status"])
    if code != 127:
        ok = "enabled" in out.lower() and "disabled" not in out.lower()
        checks.append(("System Integrity Protection", ok, out.strip(), "high"))
    code, out = run(["fdesetup", "status"])
    if code != 127:
        checks.append(("FileVault disk encryption", "On" in out, out.strip(), "medium"))
    fw = "/usr/libexec/ApplicationFirewall/socketfilterfw"
    if _exists(Path(fw)):
        code, out = run([fw, "--getglobalstate"])
        checks.append(("Application firewall", "enabled" in out.lower() or "state = 1" in out.lower(),
                       out.strip(), "low"))
    code, out = run(["defaults", "read", "/Library/Preferences/com.apple.SoftwareUpdate",
                     "AutomaticallyInstallMacOSUpdates"])
    if code == 0:
        checks.append(("Automatic macOS updates", out.strip() == "1", out.strip(), "low"))
    code, out = run(["defaults", "read", "/Library/Preferences/com.apple.SoftwareUpdate",
                     "ConfigDataInstall"])
    if code == 0:
        checks.append(("Automatic XProtect/security data updates", out.strip() == "1", out.strip(), "medium"))

    for name, ok, detail, sev in checks:
        report.add(Finding("info" if ok else sev, "security-setting",
                           f"{name}: {'OK' if ok else 'NOT ENABLED'}", "", detail, "SETTING"))

    # XProtect version info
    for xp in (Path("/Library/Apple/System/Library/CoreServices/XProtect.bundle/Contents/Info.plist"),
               Path("/System/Library/CoreServices/XProtect.bundle/Contents/Info.plist")):
        if _exists(xp):
            try:
                with open(xp, "rb") as fh:
                    v = plistlib.load(fh).get("CFBundleShortVersionString", "?")
                mtime = _dt.datetime.fromtimestamp(xp.stat().st_mtime).date()
                age = (_dt.date.today() - mtime).days
                sev = "medium" if age > 90 else "info"
                report.add(Finding(sev, "security-setting", f"XProtect definitions version {v}",
                                   str(xp), f"last updated {mtime} ({age} days ago)", "XPROTECT"))
            except Exception:
                pass
            break


def audit_profiles_and_misc(report: Report):
    code, out = run(["profiles", "list"])
    if code == 0 and "There are no configuration profiles" not in out and out.strip():
        n = len(re.findall(r"profileIdentifier", out))
        if n:
            report.add(Finding("medium", "configuration",
                               f"{n} configuration profile(s) installed - verify you recognise them",
                               "profiles", out.strip()[:800], "PROFILES"))
    for raw, name in KNOWN_BAD_PATHS:
        p = Path(os.path.expanduser(raw))
        if _exists(p):
            report.add(Finding("high", "known-bad-path", name, str(p), "", "KNOWN_PATH"))

    # Proxy settings hijacked by adware
    code, out = run(["scutil", "--proxy"])
    if code == 0 and re.search(r"(HTTPEnable|HTTPSEnable|ProxyAutoConfigEnable)\s*:\s*1", out):
        report.add(Finding("medium", "configuration", "System web proxy / PAC is enabled",
                           "scutil --proxy", out.strip()[:600], "PROXY"))

    # Suspicious hidden executables in common drop locations
    for d in (Path("/tmp"), Path("/private/var/tmp"), Path("/Users/Shared"), HOME / "Library"):
        try:
            for p in d.iterdir():
                if p.name.startswith(".") and _is_file(p) and os.access(p, os.X_OK):
                    report.add(Finding("medium", "heuristic", "Hidden executable file in drop location",
                                       str(p), "", "HIDDEN_EXEC"))
        except OSError:
            continue

    # Browser extensions (listed for review)
    chrome = HOME / "Library/Application Support/Google/Chrome"
    try:
        ext_dirs = list(chrome.glob("*/Extensions/*"))
    except OSError:
        ext_dirs = []
    for ext_dir in ext_dirs:
        try:
            manifests = list(ext_dir.glob("*/manifest.json"))
        except OSError:
            continue
        if not manifests:
            continue
        try:
            m = json.loads(manifests[0].read_text(errors="replace"))
        except Exception:
            continue
        perms = set(map(str, m.get("permissions", []) + m.get("host_permissions", [])))
        risky = perms & {"<all_urls>", "webRequest", "proxy", "nativeMessaging", "debugger",
                         "cookies", "http://*/*", "https://*/*"}
        if len(risky) >= 3:
            report.add(Finding("low", "browser-extension",
                               f"Chrome extension with broad permissions: {m.get('name', ext_dir.name)}",
                               str(ext_dir), ", ".join(sorted(risky)), "BROWSER_EXT"))


def audit_quarantine_history(report: Report):
    """Count recent downloads that originated from the internet (informational)."""
    db = HOME / "Library/Preferences/com.apple.LaunchServices.QuarantineEventsV2"
    if _exists(db) and shutil.which("sqlite3"):
        code, out = run(["sqlite3", str(db),
                         "SELECT COUNT(*) FROM LSQuarantineEvent WHERE "
                         "LSQuarantineTimeStamp > (strftime('%s','now') - 978307200 - 30*86400);"])
        if code == 0 and out.strip().isdigit():
            report.add(Finding("info", "activity", f"{out.strip()} files downloaded in the last 30 days",
                               str(db), "", "QUARANTINE_EVENTS"))


def system_audit(report: Report, sigs: dict[str, str]):
    checks = [
        ("security settings", lambda: audit_security_settings(report)),
        ("launch items", lambda: audit_launch_items(report, sigs)),
        ("cron and login hooks", lambda: audit_cron_and_hooks(report)),
        ("profiles and known paths", lambda: audit_profiles_and_misc(report)),
        ("download history", lambda: audit_quarantine_history(report)),
    ]
    # One failing check must not stop the rest of the audit.
    for name, check in checks:
        try:
            check()
        except Exception as e:  # noqa: BLE001
            report.errors += 1
            report.add(Finding("low", "audit-error", f"Could not complete check: {name}", "",
                               f"{type(e).__name__}: {e}", "AUDIT_ERROR"))


# --------------------------------------------------------------------------
# Quarantine
# --------------------------------------------------------------------------
def quarantine(path: Path) -> str:
    QUARANTINE_DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(STATE_DIR, 0o700)
    qid = _dt.datetime.now().strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:6]
    dest = QUARANTINE_DIR / qid
    dest.mkdir()
    st = path.stat()
    meta = {"original_path": str(path.resolve()), "mode": st.st_mode, "quarantined": qid,
            "sha256": sha256_file(path) if path.is_file() else ""}
    shutil.move(str(path), str(dest / "payload"))
    payload = dest / "payload"
    if payload.is_file():
        os.chmod(payload, 0o400)
    (dest / "meta.json").write_text(json.dumps(meta, indent=2))
    return qid


def list_quarantine() -> list[dict]:
    items = []
    if QUARANTINE_DIR.is_dir():
        for d in sorted(QUARANTINE_DIR.iterdir()):
            mf = d / "meta.json"
            if mf.exists():
                m = json.loads(mf.read_text())
                m["id"] = d.name
                items.append(m)
    return items


def restore(qid: str) -> str:
    d = QUARANTINE_DIR / qid
    meta = json.loads((d / "meta.json").read_text())
    target = Path(meta["original_path"])
    if target.exists():
        raise FileExistsError(f"{target} already exists; refusing to overwrite")
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(d / "payload"), str(target))
    os.chmod(target, stat.S_IMODE(meta["mode"]))
    shutil.rmtree(d)
    return str(target)


def delete_quarantined(qid: str):
    d = QUARANTINE_DIR / qid
    if not (d / "meta.json").exists():
        raise FileNotFoundError(qid)
    payload = d / "payload"
    if payload.exists() and payload.is_file():
        os.chmod(payload, 0o600)
    shutil.rmtree(d)


# --------------------------------------------------------------------------
# Output
# --------------------------------------------------------------------------
COLORS = {"critical": "\033[1;97;41m", "high": "\033[1;31m", "medium": "\033[33m",
          "low": "\033[36m", "info": "\033[2m"}
RESET = "\033[0m"


def print_report(report: Report, min_sev: str, color: bool):
    threshold = SEVERITY_ORDER[min_sev]
    shown = [f for f in sorted(report.findings, key=Finding.sort_key)
             if SEVERITY_ORDER[f.severity] >= threshold]
    print()
    print(f"macscan {VERSION}  |  {report.host}  |  macOS {report.macos}")
    print(f"Files scanned: {report.files_scanned}  skipped: {report.files_skipped}  "
          f"unreadable: {report.errors}")
    print("-" * 78)
    if not shown:
        print("No findings at or above severity '%s'." % min_sev)
    for f in shown:
        tag = f"[{f.severity.upper():8}]"
        if color:
            tag = COLORS.get(f.severity, "") + tag + RESET
        print(f"{tag} {f.category}: {f.title}")
        if f.path:
            print(f"           path:   {f.path}")
        if f.detail:
            print(f"           detail: {f.detail}")
        if f.rule:
            print(f"           rule:   {f.rule}")
    counts = {}
    for f in report.findings:
        counts[f.severity] = counts.get(f.severity, 0) + 1
    print("-" * 78)
    print("Summary: " + ", ".join(f"{k}={counts.get(k, 0)}" for k in
                                  ("critical", "high", "medium", "low", "info")))


def threats(report: Report) -> list[Finding]:
    """File findings that are safe candidates for quarantine."""
    seen = set()
    out = []
    for f in report.findings:
        if f.category in ("signature", "heuristic", "clamav") and \
                SEVERITY_ORDER[f.severity] >= SEVERITY_ORDER["high"] and f.path and f.path not in seen:
            seen.add(f.path)
            out.append(f)
    return out


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------
def default_roots() -> list[Path]:
    return [HOME / "Downloads", HOME / "Desktop", HOME / "Documents",
            HOME / "Library/LaunchAgents", HOME / "Library/Application Support",
            Path("/Applications"), Path("/Library/LaunchAgents"), Path("/Library/LaunchDaemons"),
            Path("/Users/Shared"), Path("/tmp"), Path("/private/var/tmp")]


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="macscan", description="Malware scanner for macOS")
    p.add_argument("--version", action="version", version=f"macscan {VERSION}")
    sub = p.add_subparsers(dest="cmd")

    s = sub.add_parser("scan", help="scan files and (optionally) audit the system")
    s.add_argument("paths", nargs="*", type=Path,
                   help="files/folders to scan (default: common user and system locations)")
    s.add_argument("--full", action="store_true", help="scan the whole disk (slow; run with sudo)")
    s.add_argument("--deep", action="store_true", help="scan every file, not just risky types")
    s.add_argument("--no-audit", action="store_true", help="skip the system audit")
    s.add_argument("--audit-only", action="store_true", help="only run the system audit")
    s.add_argument("--clamav", action="store_true", help="also run ClamAV if installed")
    s.add_argument("--signatures", type=Path, action="append", default=[],
                   help="extra signature file(s) of 'sha256 name' lines")
    s.add_argument("--min-severity", default="low", choices=list(SEVERITY_ORDER),
                   help="hide findings below this level (default: low)")
    s.add_argument("--json", type=Path, help="write the full report as JSON to this file")
    s.add_argument("--quarantine", action="store_true",
                   help="move high/critical file detections into quarantine (asks first)")
    s.add_argument("--yes", action="store_true", help="don't ask before quarantining")
    s.add_argument("--no-color", action="store_true")

    q = sub.add_parser("quarantine", help="manage quarantined files")
    qs = q.add_subparsers(dest="qcmd")
    qs.add_parser("list")
    r = qs.add_parser("restore"); r.add_argument("id")
    d = qs.add_parser("delete"); d.add_argument("id")
    a = qs.add_parser("add"); a.add_argument("path", type=Path)
    return p


def cmd_scan(args) -> int:
    report = Report(started=_dt.datetime.now().isoformat(timespec="seconds"),
                    host=platform.node(), macos=platform.mac_ver()[0] or platform.platform())
    sigs = load_signatures([DEFAULT_SIG_FILE, STATE_DIR / "hashes.txt", *args.signatures])

    if args.full:
        roots = [Path("/")]
    elif args.paths:
        roots = args.paths
    else:
        roots = [r for r in default_roots() if _exists(r)]

    if not args.audit_only:
        print(f"Scanning {len(roots)} location(s) with {len(sigs)} hash signatures and "
              f"{len(RULES)} heuristic rules...", file=sys.stderr)
        for i, f in enumerate(iter_files(roots, deep=args.deep or args.full), 1):
            scan_file(f, sigs, report)
            if i % 500 == 0 and sys.stderr.isatty():
                print(f"\r  {i} files checked...", end="", file=sys.stderr, flush=True)
        if sys.stderr.isatty():
            print("\r" + " " * 40 + "\r", end="", file=sys.stderr)
        if args.clamav and not clamav_scan(roots, report):
            print("ClamAV not found (install with: brew install clamav)", file=sys.stderr)

    if not args.no_audit and (is_macos() or args.audit_only):
        print("Auditing system configuration and persistence...", file=sys.stderr)
        system_audit(report, sigs)

    report.finished = _dt.datetime.now().isoformat(timespec="seconds")
    print_report(report, args.min_severity, color=sys.stdout.isatty() and not args.no_color)

    if args.json:
        args.json.write_text(json.dumps(asdict(report), indent=2))
        print(f"\nJSON report written to {args.json}")

    found = threats(report)
    if args.quarantine and found:
        print(f"\n{len(found)} file(s) eligible for quarantine:")
        for f in found:
            print(f"  - {f.path}  ({f.title})")
        ok = args.yes or input("Move them to quarantine? [y/N] ").strip().lower() == "y"
        if ok:
            for f in found:
                try:
                    qid = quarantine(Path(f.path))
                    print(f"  quarantined {f.path} -> {qid}")
                except Exception as e:
                    print(f"  could not quarantine {f.path}: {e}")
    elif found:
        print("\nRe-run with --quarantine to isolate the high/critical file detections.")

    worst = max((SEVERITY_ORDER[f.severity] for f in report.findings), default=0)
    return 2 if worst >= SEVERITY_ORDER["high"] else (1 if worst >= SEVERITY_ORDER["medium"] else 0)


def cmd_quarantine(args) -> int:
    if args.qcmd == "list" or args.qcmd is None:
        items = list_quarantine()
        if not items:
            print("Quarantine is empty.")
        for m in items:
            print(f"{m['id']}  {m['original_path']}  sha256={m.get('sha256', '')[:16]}...")
    elif args.qcmd == "restore":
        print("Restored to", restore(args.id))
    elif args.qcmd == "delete":
        delete_quarantined(args.id)
        print("Deleted", args.id)
    elif args.qcmd == "add":
        print("Quarantined as", quarantine(args.path))
    return 0


def main(argv=None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.cmd is None:
        args = parser.parse_args(["scan"] + (argv or sys.argv[1:]))
    if args.cmd == "scan":
        return cmd_scan(args)
    if args.cmd == "quarantine":
        return cmd_quarantine(args)
    parser.print_help()
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\nInterrupted.", file=sys.stderr)
        sys.exit(130)
