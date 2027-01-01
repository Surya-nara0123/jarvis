"""Approval prompts: the assistant asks before it does anything risky.

Routine actions (reading files, searching, Jarvis's own screen, music, task and reminder tools) run at once.
Risky ones (deleting or overwriting files, sudo, installing packages, services, sending email, changing
things in connected services...) wait for the user: a prompt on the dashboard and above the orb, and a
spoken "Yes or no?". The answer is allow, deny or always; "always" stores a rule in
~/.config/jarvis/approvals.json so similar actions stop asking. No answer in two minutes counts as deny.

Files:
  ~/.local/state/jarvis/approval.json             the waiting requests, oldest first (shown one at a time)
  ~/.local/state/jarvis/approval-answers/ID.json  an answer from the dashboard or the orb: {"answer": "allow"}
  ~/.config/jarvis/approvals.json                 the "always allow" rules; edit or empty it freely

Turn it off with [approvals] enabled = false in config.toml (the agent then uses [agent] permission_mode alone).
"""
import asyncio, os, re, shlex, threading, time, uuid
from pathlib import Path

import jarvis as J

RULES = J.APPROVAL_RULES
HOME = str(Path.home())

# ---------------------------------------------------------------- what counts as risky

# Tools that only look at things.
SAFE_TOOLS = {"Read", "Grep", "Glob", "WebSearch", "WebFetch", "ToolSearch", "TodoWrite", "Task", "Agent",
              "BashOutput", "KillShell", "KillBash", "ListMcpResourcesTool", "ReadMcpResourceTool",
              "ReadMcpResourceDirTool", "AskUserQuestion", "ExitPlanMode", "Skill", "McpTaskCheck", "TaskGet"}
FILE_TOOLS = {"Write", "Edit", "MultiEdit", "NotebookEdit"}

# Shell programs that only read, or whose changes are harmless (mkdir, touch, the volume).
SAFE_PROGRAMS = set("""
ls cat head tail less more grep egrep fgrep rg du df free ps pgrep pidof uptime whoami id groups date cal echo printf
pwd which whereis type file stat wc sort uniq cut tr awk jq diff cmp column xxd hexdump od strings basename dirname
realpath readlink tree find sed sleep true false test [ nproc lscpu lsblk lsusb lspci lsmod uname hostname env printenv
locale journalctl sensors upower acpi ip ss ping dig nslookup host curl wget mkdir touch cd export nvidia-smi fc-list
playerctl pactl wpctl amixer brightnessctl notify-send xdg-open md5sum sha1sum sha256sum b2sum man seq base64 ffprobe
pdfinfo pdftotext mediainfo read printf local return exit break continue bc expr tac nl fold fmt paste comm checkupdates zcat zgrep xdg-mime fastfetch neofetch
open say afplay pbpaste pbcopy sw_vers system_profiler mdfind mdls vm_stat ioreg sips textutil caffeinate
""".split())   # the last line is macOS

# Programs that are safe only with these subcommands (the first word that is not a flag).
SAFE_SUBCOMMANDS = {
    "git": {"status", "log", "diff", "show", "branch", "remote", "rev-parse", "ls-files", "blame", "describe",
            "shortlog", "reflog", "grep", "fetch", "tag"},
    "systemctl": {"status", "is-active", "is-enabled", "is-failed", "list-units", "list-unit-files", "list-timers",
                  "show", "cat", "list-dependencies"},
    "pip": {"list", "show", "freeze", "check", "search"}, "pip3": {"list", "show", "freeze", "check", "search"},
    "npm": {"ls", "list", "view", "info", "search", "outdated", "root", "prefix", "help"},
    "docker": {"ps", "images", "logs", "inspect", "version", "info", "stats"},
    "podman": {"ps", "images", "logs", "inspect", "version", "info", "stats"},
    "flatpak": {"list", "info", "search", "remote-ls"},
    "gio": {"info", "list", "mime", "open"},
    "gsettings": {"get", "list-keys", "list-schemas", "list-recursively", "range", "describe"},
    # macOS
    "brew": {"list", "ls", "info", "search", "outdated", "deps", "uses", "leaves", "config", "doctor", "home",
             "desc", "commands", "tap-info", "cat", "log"},
    "launchctl": {"list", "print", "print-disabled", "print-cache", "blame", "dumpstate", "managerpid", "manageruid",
                  "managername", "error", "version", "hostinfo"},
    "defaults": {"read", "read-type", "domains", "find", "export", "help"},
    "diskutil": {"list", "info", "activity", "listFilesystems"},
    "mas": {"list", "search", "info", "outdated", "account", "version"},
    "port": {"installed", "list", "search", "info", "outdated", "deps", "contents", "version", "echo"},
    "tmutil": {"listbackups", "latestbackup", "status", "destinationinfo", "machinedirectory", "version"},
    "security": {"find-certificate", "list-keychains", "default-keychain", "show-keychain-info"},
}
PACKAGE_MANAGERS = {"pacman", "yay", "paru"}
# macOS commands that only read when they get one of these options (anything else changes settings).
READ_ONLY_FLAGS = {"pmset": ("-g",), "softwareupdate": ("-l", "--list", "--history"),
                   "xattr": ("-l", "-p"), "networksetup": ("-list", "-get", "-print", "-version", "-help"),
                   "csrutil": ("status",), "spctl": ("--status", "-a", "--assess"), "nvram": ("-p", "-x"),
                   "scutil": ("--get", "--dns", "--proxy", "--nwi", "-r")}
# In front of the real program: skip over them.
SHELL_WORDS = {"then", "do", "else", "if", "elif", "while", "until", "!", "{"}
WRAPPERS = {"env", "nohup", "time", "nice", "ionice", "timeout", "stdbuf", "command", "builtin", "exec", "xargs"}

# MCP tools: judged by the words in their name.
RISKY_WORDS = set("""
send reply forward delete trash share update create purchase buy pay order post publish remove move rename upload
transfer cancel book add set write edit modify change put patch insert invite approve submit place execute run sell
archive label unlabel mark apply untrash copy request batch toggle enable disable clear reset sync import merge close
reopen assign comment like follow subscribe unsubscribe schedule restore save draft
""".split())
SAFE_WORDS = set("list get read search fetch query find view show describe download export check status guide lookup "
                 "count preview info".split())


def where(path):
    """A path as a person would say it: relative to home, or absolute elsewhere."""
    p = os.path.normpath(os.path.join(HOME, os.path.expandvars(os.path.expanduser(str(path).strip("'\"")))))
    return p[len(HOME) + 1:] if p.startswith(HOME + "/") else ("your home folder" if p == HOME else p)


def abspath(path):
    return os.path.normpath(os.path.join(HOME, os.path.expandvars(os.path.expanduser(str(path).strip("'\"")))))


# Scratch space: /tmp, plus macOS's /private/tmp and per-user $TMPDIR (/var/folders/...).
_tmpdir = os.environ.get("TMPDIR", "").rstrip("/")
TMP_DIRS = ("/tmp", "/private/tmp") + ((_tmpdir,) if _tmpdir.startswith(("/var/folders/", "/private/var/folders/")) else ())


def in_tmp(path):
    p = abspath(path)
    return any(p == d or p.startswith(d + "/") for d in TMP_DIRS) or p in ("/dev/null", "/dev/stdout", "/dev/stderr")


def a_file(path):
    p = abspath(path)
    return f"the folder {where(p)}" if os.path.isdir(p) else f"{where(p)}"


def words_of(name):
    return [w.lower() for w in re.findall(r"[A-Z]?[a-z]+|[A-Z]+(?![a-z])|\d+", name)]


def reason(rule, summary):
    """One thing that needs an OK: what "always" would remember, and what to tell the user."""
    return {"rule": rule, "summary": summary}


def file_reasons(tool, inp):
    path = str(inp.get("file_path") or inp.get("notebook_path") or "")
    if not path or in_tmp(path):
        return []
    p = abspath(path)
    if tool == "Write":
        verb = "Overwrite" if os.path.exists(p) else "Create"
    else:
        verb = "Edit"
    return [reason({"tool": "files", "dir": os.path.dirname(p)}, f"{verb} the file {where(p)}")]


def mcp_reasons(tool, inp):
    parts = tool.split("__")
    server, name = (parts[1], parts[-1]) if len(parts) >= 3 else ("", tool)
    if server == "jarvis":                               # Jarvis's own screen, media, task and job tools
        return []
    ws = words_of(name)
    if not any(w in RISKY_WORDS for w in ws) and any(w in SAFE_WORDS for w in ws):
        return []
    where_ = re.sub(r"^claude_ai_", "", server).replace("_", " ").strip() or "a connected service"
    to = inp.get("to") or inp.get("recipients") or inp.get("email")
    to = ", ".join(map(str, to[:3])) if isinstance(to, list) else str(to or "")
    subject = str(inp.get("subject") or "")
    if "send" in ws and ("message" in ws or "email" in ws or "mail" in where_.lower()):
        s = "Send an email" + (f" to {to}" if to else "") + (f" with the subject “{subject}”" if subject else "")
    elif "reply" in ws:
        s = "Send a reply to an email" + (f" ({to})" if to else "")
    elif "forward" in ws:
        s = "Forward an email" + (f" to {to}" if to else "")
    else:
        what = str(inp.get("title") or inp.get("name") or subject or inp.get("query") or "")[:60]
        s = f"{' '.join(ws).capitalize()} in {where_}" + (f": {what}" if what else "")
    return [reason({"tool": tool}, s)]


# ---- shell commands

def _strip_heredocs(cmd):
    """Drop here-document bodies: their lines are text, not commands."""
    out, lines, i = [], cmd.split("\n"), 0
    while i < len(lines):
        out.append(lines[i])
        m = re.search(r"<<-?\s*['\"]?(\w+)['\"]?", lines[i])
        i += 1
        if m:
            while i < len(lines) and lines[i].strip() != m.group(1):
                i += 1
            i += 1
    return "\n".join(out)


REDIRECT = re.compile(r"(?:\d|&)?>>?\|?\s*(&\d*-?|\"[^\"]*\"|'[^']*'|[^\s;&|<>()]+)")
SEPARATORS = ("&&", "||", "$(", ";", "|", "&", "\n", "`", "(", ")")


def split_commands(cmd):
    """Split a shell line into simple commands (at ; && || | & newlines, subshells and $(...)), minding quotes."""
    parts, cur, q, i = [], "", None, 0
    while i < len(cmd):
        c = cmd[i]
        if q == "'":
            q = None if c == "'" else q
        elif q == '"':
            if c == "\\":
                cur, i = cur + cmd[i:i + 2], i + 2
                continue
            if c == '"':
                q = None
            elif cmd.startswith("$(", i) or c == "`":      # a command inside double quotes is still a command
                parts.append(cur)
                cur, i = "", i + (2 if c == "$" else 1)
                continue
        elif c == "\\":
            cur, i = cur + cmd[i:i + 2], i + 2
            continue
        elif c in "'\"":
            q = c
        else:
            sep = next((s for s in SEPARATORS if cmd.startswith(s, i)), None)
            if sep == "&" and (cur.endswith(">") or cmd.startswith("&>", i)):
                sep = None                                   # 2>&1 and &> file are redirections
            if sep:
                parts.append(cur)
                cur, i = "", i + len(sep)
                continue
        cur, i = cur + c, i + 1
    parts.append(cur)
    return [p.strip() for p in parts if p.strip()]


def bash_reasons(cmd):
    cmd = _strip_heredocs(str(cmd))
    out = []
    if re.search(r"\b(curl|wget)\b[^|;&]*\|\s*(sudo\s+)?(ba|z|da|fi)?sh\b", cmd):
        out.append(reason({"tool": "Bash", "command": "curl | sh"}, "Download a script from the internet and run it"))
    for seg in split_commands(cmd):
        out += segment_reasons(seg)
    seen, uniq = set(), []
    for r in out:
        key = str(sorted(r["rule"].items()))
        if key not in seen:
            seen.add(key)
            uniq.append(r)
    return uniq


def segment_reasons(seg):
    """Why one simple command needs an OK: files it writes with > or >>, and the program itself."""
    out = []
    masked = re.sub(r"'[^']*'|\"[^\"]*\"", lambda m: m.group(0)[0] + "\0" * (len(m.group(0)) - 2) + m.group(0)[-1], seg)
    keep, last = [], 0
    for m in REDIRECT.finditer(masked):
        target = seg[m.start(1):m.end(1)]
        keep.append(seg[last:m.start()])
        last = m.end()
        if not target.startswith("&") and not in_tmp(target):
            out.append(reason({"tool": "Bash", "command": f"write to {os.path.dirname(abspath(target))}"},
                              f"Write to the file {where(target)}"))
    seg = "".join(keep) + seg[last:]
    try:
        args = shlex.split(seg, comments=True)
    except ValueError:
        args = seg.split()
    r = command_reason(args)
    return out + ([r] if r else [])


def first_word(args):
    return next((a for a in args if not a.startswith("-")), "")


def command_reason(args):
    """Why one program with its arguments needs an OK, or None if it is safe."""
    while args:
        if re.match(r"^\w+=", args[0]) or args[0] in SHELL_WORDS:      # FOO=bar cmd, then cmd, ! cmd
            args = args[1:]
        elif os.path.basename(args[0]) in WRAPPERS:                      # nohup cmd, timeout 5 cmd, xargs cmd
            w, args = os.path.basename(args[0]), args[1:]
            while args and args[0].startswith("-"):
                args = args[1:]
            if w == "timeout" and args:
                args = args[1:]
        else:
            break
    if not args or args[0] in ("}", "done", "fi", "esac", "for", "case", "function", "select"):
        return None
    prog, rest = os.path.basename(args[0]), args[1:]
    line = " ".join(args)
    R = lambda key, summary: reason({"tool": "Bash", "command": key}, summary)

    if prog in ("sudo", "doas", "pkexec", "su"):
        inner = first_word(rest) or "a command"
        return R(f"sudo {os.path.basename(inner)}", f"Run as administrator: {' '.join(rest)[:80]}")
    if prog in ("rm", "rmdir", "shred", "unlink", "trash", "srm"):
        paths = [a for a in rest if not a.startswith("-")]
        if paths and all(in_tmp(p) for p in paths):
            return None
        names = [a_file(p) for p in paths[:3]] + ([f"{len(paths) - 3} more"] if len(paths) > 3 else [])
        return R(prog, "Delete " + (", ".join(names) if names else "files"))
    if prog in ("mv", "cp", "ln", "install", "rsync", "scp", "tee", "truncate", "dd"):
        paths = [a for a in rest if not a.startswith("-") and "=" not in a]
        if prog == "dd":
            paths = [a.split("=", 1)[1] for a in rest if a.startswith("of=")]
        written = paths if prog in ("mv", "tee", "truncate", "dd") else paths[-1:]
        if written and all(in_tmp(p) for p in written):
            return None
        verb = {"mv": "Move", "cp": "Copy", "ln": "Link", "rsync": "Copy", "scp": "Copy", "install": "Install"}.get(prog)
        if verb and len(paths) >= 2:
            return R(prog, f"{verb} {where(paths[0])} to {where(paths[-1])}")
        return R(prog, f"Write to {where(paths[-1])}" if paths else f"Run: {line[:80]}")
    if prog in ("kill", "pkill", "killall", "xkill"):
        return R(prog, f"Stop the program {first_word(rest) or ''}".strip())
    if prog in ("chmod", "chown", "chgrp"):
        paths = [a for a in rest if not a.startswith("-")][1:]
        return R(prog, f"Change who may use {where(paths[0])}" if paths else f"Run: {line[:80]}")
    if prog in ("reboot", "poweroff", "shutdown", "halt"):
        return R(prog, "Restart the computer" if prog == "reboot" else "Shut down the computer")
    if prog in PACKAGE_MANAGERS:
        op = next((a for a in rest if a.startswith("-") and not a.startswith("--")), "")
        if re.match(r"^-(Q|S[sil]|F|T)[a-z]*$", op):
            return None
        pkgs = " ".join(a for a in rest if not a.startswith("-"))
        if op.startswith("-R"):
            return R(f"{prog} {op[:2]}", f"Uninstall {pkgs or 'packages'}")
        if op.startswith("-S") and pkgs:
            return R(f"{prog} -S", f"Install {pkgs}")
        if op.startswith("-S") or op.startswith("-U") or not rest:
            return R(f"{prog} -S", "Update the system's packages")
        return R(f"{prog} {op[:2]}", f"Run: {line[:80]}")
    if prog in READ_ONLY_FLAGS:
        safe = READ_ONLY_FLAGS[prog]
        reads = lambda a: any(a == f or (f.startswith("-") and a.startswith(f)) for f in safe)
        if any(reads(a) for a in rest) and all(reads(a) for a in rest if a.startswith("-")):
            return None                              # pmset -g batt, xattr -l file, csrutil status
        nice = {"pmset": "Change power settings", "softwareupdate": "Install macOS updates",
                "xattr": "Change file attributes (xattr)", "networksetup": "Change network settings",
                "csrutil": "Change System Integrity Protection", "spctl": "Change Gatekeeper settings",
                "nvram": "Change firmware (NVRAM) settings", "scutil": "Change system configuration"}[prog]
        return R(f"{prog} change", f"{nice}: {line[:80]}")
    if prog == "find":
        if "-delete" in rest:
            return R("find -delete", f"Delete files found by: {line[:80]}")
        for i, a in enumerate(rest):
            if a in ("-exec", "-execdir", "-ok", "-okdir") and i + 1 < len(rest):
                inner = command_reason([x for x in rest[i + 1:] if x not in (";", "+", "{}")])
                if inner:
                    return inner
        return None
    if prog == "sed":
        if any(a == "-i" or a.startswith("-i") or a == "--in-place" for a in rest):
            files = [a for a in rest if not a.startswith("-")][1:]
            if files and all(in_tmp(f) for f in files):
                return None
            return R("sed -i", f"Edit {where(files[0])} in place" if files else f"Run: {line[:80]}")
        return None
    if prog == "curl":
        sends = any(a in ("-d", "-F", "-T", "-X", "--form", "--upload-file", "--request") or a.startswith("--data")
                    for a in rest)
        outs = [rest[i + 1] for i, a in enumerate(rest[:-1]) if a in ("-o", "--output")]
        if sends:
            return R("curl send", f"Send data to a website: {line[:80]}")
        if ("-O" in rest or "--remote-name" in rest) or any(not in_tmp(o) and o != "-" for o in outs):
            return R("curl download", "Download a file" + (f" to {where(outs[0])}" if outs else ""))
        return None
    if prog == "wget":
        if any(a.startswith("--post") or a == "--method" for a in rest):
            return R("wget send", f"Send data to a website: {line[:80]}")
        joined = " ".join(rest)
        outs = re.findall(r"(?:-\w*O|--output-document)[= ]?(\S+)", joined)
        if "--spider" in rest or (outs and all(o == "-" or in_tmp(o) for o in outs)):
            return None
        return R("wget download", "Download a file" + (f" to {where(outs[0])}" if outs else " into your home folder"))
    if prog in SAFE_SUBCOMMANDS:
        args2 = list(rest)
        if prog == "git":                                  # git -C DIR / -c key=val take a value
            while args2 and args2[0] in ("-C", "-c"):
                args2 = args2[2:]
        sub = first_word(args2)
        if sub in SAFE_SUBCOMMANDS[prog] and not (prog == "git" and sub in ("branch", "tag") and
                                                   any(a in ("-d", "-D", "--delete", "-m", "-M", "-f") for a in args2)):
            return None
        nice = {"git push": "Push code to a remote repository", "git reset": "Reset git changes (may lose work)",
                "git clean": "Delete untracked files in a git repository"}.get(f"{prog} {sub}")
        if prog == "systemctl" and sub:
            unit = next((a for a in args2[args2.index(sub) + 1:] if not a.startswith("-")), "")
            nice = f"{sub.capitalize()} the service {unit}".strip()
        after = [a for a in args2[args2.index(sub) + 1:] if not a.startswith("-")] if sub in args2 else []
        if prog in ("brew", "mas", "port") and sub:
            what = " ".join(after) or "packages"
            tool_name = {"brew": "Homebrew", "mas": "the App Store", "port": "MacPorts"}[prog]
            if sub in ("install", "reinstall"):
                nice = f"Install {what} with {tool_name}"
            elif sub in ("uninstall", "remove", "rm", "zap", "purge"):
                nice = f"Uninstall {what} with {tool_name}"
            elif sub in ("upgrade", "update", "selfupdate"):
                nice = f"Update {what if after else 'installed packages'} with {tool_name}"
            elif sub in ("services",):
                nice = f"Change Homebrew services: {line[:80]}"
        if prog == "launchctl" and sub:
            nice = f"Change background services (launchctl {sub}" + (f" {after[-1]}" if after else "") + ")"
        if prog == "defaults" and sub:
            domain = after[0] if after else "a domain"
            nice = f"Change the setting {' '.join(after[:2]) or domain} (defaults {sub})"
        if prog == "diskutil" and sub:
            nice = f"Change disks (diskutil {sub}): {line[:80]}"
        if prog == "tmutil" and sub:
            nice = f"Change Time Machine (tmutil {sub})"
        if prog in ("pip", "pip3", "npm") and sub in ("install", "i", "uninstall", "remove", "rm", "update"):
            pkgs = " ".join(a for a in args2[args2.index(sub) + 1:] if not a.startswith("-"))
            nice = ("Uninstall " if sub in ("uninstall", "remove", "rm") else "Install ") + (pkgs or "packages") + \
                   f" with {prog}"
        return R(f"{prog} {sub}".strip(), nice or f"Run {prog} {sub}: {line[:80]}")
    if prog in SAFE_PROGRAMS:
        return None
    return R(prog, f"Run: {line[:100]}")


# ---------------------------------------------------------------- putting it together

def reasons(tool, inp):
    """Everything about this tool call that needs the user's OK. Empty means it is safe."""
    inp = inp if isinstance(inp, dict) else {}
    if tool in SAFE_TOOLS:
        return []
    if tool in FILE_TOOLS:
        return file_reasons(tool, inp)
    if tool == "Bash":
        return bash_reasons(inp.get("command", ""))
    if tool.startswith("mcp__"):
        return mcp_reasons(tool, inp)
    return []                                  # other built-in tools (planning, scheduling...) are routine


def covered(r, rules):
    """Has an earlier "always" already allowed this?"""
    rule = r["rule"]
    for x in rules:
        if x.get("tool") != rule["tool"]:
            continue
        if rule["tool"] == "files":
            d = str(x.get("dir") or "")
            if d and (rule["dir"] == d or rule["dir"].startswith(d.rstrip("/") + "/")):
                return True
        elif rule["tool"] == "Bash":
            if x.get("command") == rule["command"]:
                return True
        else:
            return True
    return False


# Changing the mode: `jarvis mode NAME` (plain `jarvis mode` only reports it), or writing / moving / deleting the
# mode file. Merely reading it (cat, grep) is fine.
MODE_SWITCH = re.compile(r"\bjarvis(\.py)?\s+mode\s+[\w-]"
                         r"|(>>?|\btee\b|\bcp\b|\bmv\b|\brm\b|\bln\b|\bsed\s+-i|\bpython3?\b|\bperl\b|\btruncate\b)"
                         r"[^;&|\n]*approval-mode\.json")


def mode_reasons(mode, tool, inp):
    """What needs an OK in this approval mode (before saved rules).
    manual: anything that changes things.  accept_edits: like manual, but file edits go ahead.
    auto: only risky things.  bypass: nothing."""
    inp = inp if isinstance(inp, dict) else {}
    if mode == "bypass":
        return []
    cmd = str(inp.get("command", "")) if tool == "Bash" else ""
    if MODE_SWITCH.search(cmd) or (tool in FILE_TOOLS and "approval-mode" in str(inp.get("file_path", ""))):
        # the assistant may not loosen its own leash without an OK
        return [reason({"tool": "Bash", "command": "change approval mode"}, "Change the approval mode")]
    risky = reasons(tool, inp)
    if mode == "auto" or tool in SAFE_TOOLS:
        return risky
    if tool in FILE_TOOLS:
        if mode == "accept_edits":
            return []
        return risky or file_reasons(tool, {**inp, "file_path": inp.get("file_path") or inp.get("notebook_path") or "a file"})
    if tool == "Bash":
        if risky:
            return risky
        try:
            args = shlex.split(split_commands(_strip_heredocs(cmd))[0], comments=True)
        except (ValueError, IndexError):
            args = cmd.split()
        prog = os.path.basename(first_word(args) or "a command")
        return [reason({"tool": "Bash", "command": prog}, f"Run the command {prog}")]
    if tool.startswith("mcp__"):
        if risky or tool.split("__")[1:2] == ["jarvis"]:
            return risky
        ws = words_of(tool.split("__")[-1])
        if any(w in SAFE_WORDS for w in ws) and not any(w in RISKY_WORDS for w in ws):
            return []
        return [reason({"tool": tool}, f"Use {' '.join(ws)} in {tool.split('__')[1].replace('claude_ai_', '').replace('_', ' ')}")]
    return risky


def needs_ok(tool, inp, rules=None, mode="auto"):
    """The reasons still needing an OK once the saved rules are applied."""
    rules = load_rules() if rules is None else rules
    return [r for r in mode_reasons(mode, tool, inp) if not covered(r, rules)]


def load_rules():
    d = J.read_json(RULES, {})
    return [x for x in (d.get("rules") if isinstance(d, dict) else []) or [] if isinstance(x, dict)]


def add_rules(new, label=""):
    with J.locked("approvals"):
        rules = load_rules()
        for r in new:
            if not covered({"rule": r}, rules):
                rules.append({**r, "label": label[:120], "added": time.strftime("%Y-%m-%d %H:%M")})
        J.write_json(RULES, {"about": "Actions Jarvis may do without asking (from 'Always allow'). "
                                      "Delete an entry to be asked again.", "rules": rules})


def describe(tool, inp):
    """The detail line: the exact command, file or request."""
    inp = inp if isinstance(inp, dict) else {}
    if tool == "Bash":
        return str(inp.get("command", ""))[:1500]
    if tool in FILE_TOOLS:
        p = str(inp.get("file_path") or inp.get("notebook_path") or "")
        if tool == "Write":
            return f"{p}\n\n{str(inp.get('content', ''))[:800]}"
        if inp.get("old_string") is not None:
            return f"{p}\n\n− {str(inp.get('old_string'))[:400]}\n+ {str(inp.get('new_string', ''))[:400]}"
        return p
    import json
    return f"{tool}\n{json.dumps(inp, ensure_ascii=False, indent=1)[:1200]}"


def spoken(summary):
    s = summary[0].lower() + summary[1:] if summary else "do something"
    if s.startswith("run: "):
        prog = os.path.basename(s[5:].split()[0]) if s[5:].split() else ""
        s = f"run the command {prog}".strip()
    elif s.startswith("run as administrator: "):
        s = "run a command as administrator"
    s = re.sub(r"(/[\w.\-]+){3,}", lambda m: m.group(0).rsplit("/", 1)[-1], s)   # long paths: just the last part
    return s[:160]


YES = re.compile(r"\b(yes|yeah|yep|yup|sure|ok|okay|allow|allowed|go ahead|go for it|do it|approve|approved|fine|"
                 r"proceed|affirmative|please do|of course|absolutely|alright|all right|correct|confirm|accept|accepted|"
                 r"permit|permitted|granted|go on|carry on|sounds good|let'?s do it|right|yes please)\b", re.I)
NO = re.compile(r"\b(no|nope|nah|don'?t|do not|stop|cancel|deny|denied|never|negative|wait|hold on|abort|not|reject|rejected|decline|declined|refuse|skip)\b", re.I)
ALWAYS = re.compile(r"\balways\b", re.I)


def parse_answer(text):
    """"yes" / "go ahead" -> allow, "always allow" -> always, "no" / "cancel" -> deny, anything else -> None."""
    t = str(text or "").lower().replace("’", "'")
    if ALWAYS.search(t) and not re.search(r"\b(no|don'?t|never|not)\b", t):
        return "always"
    if NO.search(t):
        return "deny"
    if YES.search(t):
        return "allow"
    return None


# ---------------------------------------------------------------- the queue of waiting requests

class Approvals:
    """Requests waiting for an answer. The agents' callbacks run on the agent's asyncio loop; the voice thread
    and the dashboard / orb (through answer files) answer them."""

    def __init__(self, cfg):
        self.cfg = cfg
        self.timeout = float(cfg.get("approvals", {}).get("timeout_seconds", 120))
        self.pending, self.answers, self.spoken_ids = [], {}, set()
        self.lock = threading.Lock()
        J.APPROVAL_ANSWERS.mkdir(parents=True, exist_ok=True, mode=0o700)
        for f in J.APPROVAL_ANSWERS.glob("*.json"):       # leftovers from before a restart
            f.unlink(missing_ok=True)
        self._save()

    def _save(self):
        with self.lock:
            pub = [{k: v for k, v in r.items() if not k.startswith("_")} for r in self.pending]
        J.write_json(J.APPROVAL, {"pending": pub})

    # ---- for the voice thread
    def current(self):
        with self.lock:
            return dict(self.pending[0]) if self.pending else None

    def next_to_speak(self):
        """The request being shown, if it has not been spoken yet (each is spoken once)."""
        with self.lock:
            if not self.pending or self.pending[0]["id"] in self.spoken_ids:
                return None
            self.spoken_ids.add(self.pending[0]["id"])
            return dict(self.pending[0])

    def is_pending(self, rid):
        with self.lock:
            return any(r["id"] == rid for r in self.pending)

    def answer(self, rid, answer):
        if answer in ("allow", "deny", "always"):
            with self.lock:
                self.answers[rid] = answer

    # ---- for the agents
    def callback(self, who):
        """A can_use_tool callback for one agent; who labels its requests ("Conversation", "Job: ...")."""
        async def can_use_tool(tool, inp, ctx):
            from claude_agent_sdk import PermissionResultAllow, PermissionResultDeny
            try:
                todo = needs_ok(tool, inp, mode=J.approval_mode(self.cfg))
            except Exception as e:                       # never let a bug in the check wave things through
                J.log("approval check failed:", e)
                todo = [reason({"tool": tool}, f"Use {tool}")]
            if not todo:
                return PermissionResultAllow(updated_input=inp)
            answer = await self.ask(tool, inp, who, todo)
            if answer in ("allow", "always"):
                if answer == "always":
                    add_rules([r["rule"] for r in todo], todo[0]["summary"])
                J.log(f"approval: {answer} {tool} ({who})")
                return PermissionResultAllow(updated_input=inp)
            J.log(f"approval: {answer or 'no answer'} {tool} ({who})")
            if answer is None:
                return PermissionResultDeny(message="The user did not answer the permission prompt within "
                                                    f"{int(self.timeout)} seconds, so this was not done. Tell them, "
                                                    "and do not retry it unless they ask.")
            return PermissionResultDeny(message="The user said no to this action, so it was not done. Do not try "
                                                "it another way; tell them and ask what they would like instead.")
        return can_use_tool

    async def ask(self, tool, inp, who, todo):
        """Queue the request, wait for allow / deny / always. None on timeout (counts as deny)."""
        rid = uuid.uuid4().hex[:12]
        summary = todo[0]["summary"] + (f" (and {len(todo) - 1} more)" if len(todo) > 1 else "")
        job = who.startswith("Job: ")
        say = (f"The job {who[5:]} needs your OK to " if job else "I need your OK to ") + spoken(todo[0]["summary"]) + \
              ". Yes or no?"
        now = time.time()
        req = {"id": rid, "tool": tool, "summary": summary, "detail": describe(tool, inp), "say": say,
               "who": who, "ts": now, "expires": now + self.timeout}
        with self.lock:
            self.pending.append(req)
        self._save()
        answer_file = J.APPROVAL_ANSWERS / f"{rid}.json"
        try:
            while time.time() < req["expires"]:
                with self.lock:
                    a = self.answers.pop(rid, None)
                if a is None and answer_file.exists():
                    a = (J.read_json(answer_file, {}) or {}).get("answer")
                if a in ("allow", "deny", "always"):
                    return a
                await asyncio.sleep(0.25)
            return None
        finally:                                        # answered, timed out, or the agent gave up (cancelled)
            with self.lock:
                self.pending = [r for r in self.pending if r["id"] != rid]
                self.answers.pop(rid, None)
                self.spoken_ids.discard(rid)
            answer_file.unlink(missing_ok=True)
            self._save()
