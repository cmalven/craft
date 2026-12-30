#!/usr/bin/env python3
"""PreToolUse hook: auto-approve read-only (GET/HEAD) curl requests to hosts in curl-allowlist.txt.

Anything it isn't sure about prints nothing, so the normal permission flow
decides. It never denies.
"""
import json
import os
import shlex
import sys
from urllib.parse import urlsplit

ALLOWLIST = os.environ.get(
    "CURL_ALLOWLIST_FILE",
    os.path.join(os.environ.get("CLAUDE_CONFIG_DIR", os.path.expanduser("~/.claude")), "curl-allowlist.txt"),
)

# Commands curl output may be piped into. None of them write files.
PIPE_TARGETS = {"jq", "head", "tail", "grep", "wc"}

# curl options that are safe on their own (no file writes, no rerouting).
FLAGS = {
    "-s", "--silent", "-S", "--show-error", "-L", "--location", "-I", "--head",
    "-i", "--include", "-f", "--fail", "--fail-with-body", "-v", "--verbose",
    "-k", "--insecure", "-g", "--globoff", "-G", "--get", "--compressed",
    "-4", "--ipv4", "-6", "--ipv6", "-N", "--no-buffer", "--http1.1", "--http2",
}
# Short flags that may be clustered, e.g. -sSL.
SHORT_FLAGS = {f[1] for f in FLAGS if len(f) == 2}
# curl options that take a value and are safe, checked further in arg_ok().
VALUE_OPTS = {
    "-H": "--header", "-X": "--request", "-d": "--data", "-u": "--user",
    "-A": "--user-agent", "-e": "--referer", "-w": "--write-out", "-m": "--max-time",
    "-b": "--cookie", "-r": "--range",
}
LONG_VALUE_OPTS = set(VALUE_OPTS.values()) | {
    "--data-raw", "--data-binary", "--data-urlencode", "--url",
    "--connect-timeout", "--retry", "--max-redirs", "--oauth2-bearer",
}
# Without -G, curl POSTs these.
DATA_OPTS = {"-d", "--data", "--data-raw", "--data-binary", "--data-urlencode"}


def load_allowlist():
    try:
        with open(ALLOWLIST) as f:
            return {line.strip().lower() for line in f if line.strip() and not line.lstrip().startswith("#")}
    except OSError:
        return set()


def host_allowed(host, allowlist):
    host = host.rstrip(".")
    if host in allowlist:
        return True
    return any(p.startswith("*.") and host.endswith(p[1:]) for p in allowlist)


def url_host(url):
    if any(c in url for c in "{}[]\\"):  # curl URL globbing / parser differentials
        return None
    if "://" not in url:
        url = "http://" + url
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https"):
        return None
    return parts.hostname


def arg_ok(opt, value):
    # Refuse anything that reads a local file into the request.
    if opt in DATA_OPTS and value.startswith("@"):
        return False
    if opt in ("-X", "--request") and value.upper() not in ("GET", "HEAD"):
        return False
    if opt in ("-b", "--cookie") and "=" not in value:  # no '=' means a cookie file
        return False
    if opt in ("-H", "--header") and value.startswith("@"):
        return False
    return True


def curl_urls(args):
    """Return the URLs of a curl invocation, or None if any option isn't known safe."""
    urls, seen = [], set()
    i = 0
    while i < len(args):
        a = args[i]
        if a.startswith("--"):
            seen.add(a)
            # curl has no --opt=value form; such a token is an unknown option.
            if a in FLAGS:
                pass
            elif a in LONG_VALUE_OPTS:
                i += 1
                if i >= len(args):
                    return None
                value = args[i]
                if not arg_ok(a, value):
                    return None
                if a == "--url":
                    urls.append(value)
            else:
                return None
        elif a.startswith("-") and len(a) > 1:
            # Short cluster: flags, optionally ending in one value option (-sSH 'x: y').
            for j, c in enumerate(a[1:], start=1):
                opt = "-" + c
                seen.add(opt)
                if c in SHORT_FLAGS:
                    continue
                if opt not in VALUE_OPTS:
                    return None
                value = a[j + 1:]
                if not value:
                    i += 1
                    if i >= len(args):
                        return None
                    value = args[i]
                if not arg_ok(opt, value):
                    return None
                break
        else:
            urls.append(a)
        i += 1
    if seen & DATA_OPTS and not seen & {"-G", "--get"}:
        return None
    return urls


def approved_hosts(command, allowlist):
    if not allowlist or "curl" not in command:
        return None
    if any(c in command for c in "$`\n\r"):
        return None
    lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    lexer.commenters = ""
    try:
        tokens = list(lexer)
    except ValueError:
        return None

    segments, current = [], []
    for t in tokens:
        if t == "|":
            segments.append(current)
            current = []
        elif t and all(c in lexer.punctuation_chars for c in t):
            return None  # ; && || > < ( ) & etc.
        else:
            current.append(t)
    segments.append(current)

    first, rest = segments[0], segments[1:]
    if not first or first[0] != "curl" or any(not s or s[0] not in PIPE_TARGETS for s in rest):
        return None
    urls = curl_urls(first[1:])
    if not urls:
        return None
    hosts = [url_host(u) for u in urls]
    if not all(h and host_allowed(h, allowlist) for h in hosts):
        return None
    return sorted(set(hosts))


def main():
    try:
        payload = json.load(sys.stdin)
    except ValueError:
        return
    if payload.get("tool_name") != "Bash":
        return
    hosts = approved_hosts(payload.get("tool_input", {}).get("command", ""), load_allowlist())
    if hosts:
        print(json.dumps({
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "allow",
                "permissionDecisionReason": "curl to allowlisted host(s): " + ", ".join(hosts),
            }
        }))


if __name__ == "__main__":
    main()
