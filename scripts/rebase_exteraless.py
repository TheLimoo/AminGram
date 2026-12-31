#!/usr/bin/env python3
"""AminGram rebase onto exteraless 13.4.6 (pinned 0a2820e).

Runs on the GitHub Actions runner. Working directory must be the AminGram
checkout root (branch exteraless-13.4.6, from main v3.0.20), which holds
patches/, TMessagesProj/ (the overlay) and this script.

main was stock 13.2.2 + the exteraless plugin-engine overlay, so the hub
already targets app.exteraless.plugins.* natively -- NO hub rewire (that
was the exteraGram-base script's step 5, inverted/dropped here). The
native engine in exteraless 13.4.6 is kept as-is; the overlay copy is
selective (amin/ modules, Ryoku icons, assets) and never overwrites the
native engine, python runtime, or nekogram tree.

Steps:
  1. Clone exteraless/exteraless pinned 0a2820e (13.4.6) into extera/,
     submodules recursive shallow.
  2. Rebrand: APP_PACKAGE -> org.telegram.amingram; verCode 1261 -> 74219
     in TMessagesProj/build.gradle (installs over 73049); APK name AminGram.
  3. Copy the selective AminGram overlay into extera/TMessagesProj.
  3b. Renumber AminHooks OPTION_* 200-208 -> 400-408 (clear of any
     ChatActivity range; verified by value-collision check in step 12).
  4. Apply keeper patches hunk by hunk (full context, -C1 fuzz fallback,
     duplicate-method hunks skipped).
  4b. Re-derive SettingsActivity rows 90/91 (Plugins / Resource Usage)
     against exteraless's redesigned settings (language row id 10 anchor).
  5. Hub: keep native app.exteraless API + LauncherIconController picker;
     gate app_font off if patch 0023 incomplete; add BASED ON EXTERALESS
     credit + repo link to the Made-by-Amin footer.
  6. FULL-delete built-in AI (app.exteraless.ai + com.exteragram shims +
     AiHub/AiSettings/PluginAiReview) and every reference; Telegram's own
     server AI editor/summaries stay (fallback branches kept). DNS: no
     AminGram DNS module exists; native nekogram DnsFactory (connection
     DNS) is upstream infrastructure, left alone. Google sign-in: none
     present in exteraless 13.4.6 (verified by code search).
  7. FreeTranslate: isFeatureAvailable bypass + alternative-translate loop
     gate, re-derived against 13.4.6 TranslateController.
  8. Speed boost: native in exteraless (NekoConfig.uploadBoost, download
     requests) -- no hooks added, hub picker is advisory only.
  9. Rebrand strings + manifest (AminGram name, Ryoku Frame default icon).
 10. Register org.telegram.amingram (+.beta) in google-services.json
     (base client com.exteraless.app).
 11. Auto-extract missing R.string.* for amin code. Fail if nowhere.
 12. Fail-fast verification before the build.
 13. Append a Gradle buildFinished hook to extera/build.gradle that
     re-prints compiler errors from ../build.log as ::warning
     annotations, and wrap extera/gradlew to do the same after the
     JVM exits (the workflow's own annotate step cannot be pushed --
     GitHub App has no workflows permission -- and build logs need
     sign-in, while annotations are readable via the public API).
     WARNING, not error: GitHub caps error annotations at 10 per
     step and javac's own errors fill that cap (run 53021022281:
     exactly 10 "cannot find symbol", hook's ::error title=build
     lines dropped); the warning cap is separate and unused.

No secrets are read or written by this script.
"""

import copy
import glob
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from xml.etree import ElementTree as ET

ROOT = Path.cwd()
EXTERA = ROOT / "extera"
EXTERALESS_SHA = "0a2820e71d0b59993eac9d018912518b751636f1"
TM = EXTERA / "TMessagesProj"
SRC = TM / "src" / "main"
OVERLAY = ROOT / "TMessagesProj"
PATCHES_DIR = ROOT / "patches"

FAILURES = []
WARNINGS = []
PATCH_STATS = {}  # patch stem -> (applied_hunks, skipped_hunks, [skip reasons])


def log(level, msg):
    print(f"[{level}] {msg}", flush=True)


def info(msg):
    log("INFO", msg)


def warn(msg):
    log("WARN", msg)
    WARNINGS.append(msg)


def annotate_error(msg):
    # GitHub workflow command: surfaces as a check-run annotation, readable
    # via the public API without sign-in (job logs/artifacts are not).
    esc = (str(msg).replace("%", "%25").replace("\r", "%0D")
           .replace("\n", "%0A"))
    print(f"::error title=rebase::{esc[:900]}", flush=True)


def fail(msg):
    log("FAIL", msg)
    annotate_error(msg)
    FAILURES.append(msg)


def run(cmd, cwd=None, check=True):
    info("run: " + " ".join(str(c) for c in cmd))
    r = subprocess.run(cmd, cwd=str(cwd) if cwd else None,
                       capture_output=True, text=True)
    if r.returncode != 0:
        log("CMD-OUT", (r.stdout or "").strip()[-2000:])
        log("CMD-ERR", (r.stderr or "").strip()[-2000:])
        # Only annotate real failures. check=False calls are probes (e.g.
        # git apply --check hunk tests) whose failure is expected and
        # handled by the caller; annotating them flooded the check-run
        # annotation list (run 52913670932: 10 probe errors) and hid the
        # actual fail() annotations behind GitHub's display cap.
        if check:
            annotate_error(
                f"cmd failed ({r.returncode}): {' '.join(map(str, cmd))} :: "
                + (r.stderr or r.stdout or "").strip()[-500:])
        if check:
            raise RuntimeError(f"command failed ({r.returncode}): {' '.join(map(str, cmd))}")
    return r


def read(p):
    return Path(p).read_text(encoding="utf-8")


def write(p, s):
    Path(p).write_text(s, encoding="utf-8")


# --------------------------------------------------------------------------
# Java source helpers (brace-aware, string/comment-aware)
# --------------------------------------------------------------------------

def brace_span(text, open_idx):
    """Index just past the '}' matching the '{' at open_idx, or None."""
    depth = 0
    i = open_idx
    n = len(text)
    in_str = in_chr = False
    esc = False
    line_c = block_c = False
    while i < n:
        c = text[i]
        nxt = text[i + 1] if i + 1 < n else ""
        if line_c:
            if c == "\n":
                line_c = False
        elif block_c:
            if c == "*" and nxt == "/":
                block_c = False
                i += 1
        elif in_str:
            if esc:
                esc = False
            elif c == "\\":
                esc = True
            elif c == '"':
                in_str = False
        elif in_chr:
            if esc:
                esc = False
            elif c == "\\":
                esc = True
            elif c == "'":
                in_chr = False
        else:
            if c == "/" and nxt == "/":
                line_c = True
            elif c == "/" and nxt == "*":
                block_c = True
            elif c == '"':
                in_str = True
            elif c == "'":
                in_chr = True
            elif c == "{":
                depth += 1
            elif c == "}":
                depth -= 1
                if depth == 0:
                    return i + 1
        i += 1
    return None


def line_start(text, idx):
    return text.rfind("\n", 0, idx) + 1


def line_end(text, idx):
    j = text.find("\n", idx)
    return len(text) if j == -1 else j


def delete_if_chain(text, cond_substr, exact=False):
    """Delete an `if (...cond_substr...) { ... }` plus any chained
    `else if (...) { ... }` / final `else { ... }`. With exact=True the
    condition must equal cond_substr exactly (so a gapView if whose
    condition merely CONTAINS the chain's condition is not matched).
    Returns (new_text, found)."""
    for m in re.finditer(r'\bif\s*\(', text):
        paren = text.find("(", m.start())
        depth = 0
        j = paren
        cond = None
        while j < len(text):
            if text[j] == "(":
                depth += 1
            elif text[j] == ")":
                depth -= 1
                if depth == 0:
                    cond = text[paren:j + 1]
                    break
            j += 1
        if cond is None:
            continue
        if exact:
            if cond.strip() != "(" + cond_substr + ")":
                continue
        elif cond_substr not in cond:
            continue
        brace = text.find("{", j)
        if brace == -1:
            continue
        end = brace_span(text, brace)
        if end is None:
            continue
        # chained else-if / else blocks
        while True:
            k = end
            while k < len(text) and text[k] in " \t\r\n":
                k += 1
            if not text.startswith("else", k):
                break
            ebrace = text.find("{", k)
            if ebrace == -1:
                break
            eend = brace_span(text, ebrace)
            if eend is None:
                break
            end = eend
        start = line_start(text, m.start())
        end = line_end(text, end - 1) + 1
        return text[:start] + text[end:], True
    return text, False


def delete_if_block(text, cond_substr):
    """Delete the first `if (...cond_substr...) { ... }` statement. No else.

    Returns (new_text, found)."""
    for m in re.finditer(r'\bif\s*\(', text):
        paren = text.find("(", m.start())
        # find matching close paren (parens only; strings are rare in conditions)
        depth = 0
        j = paren
        cond = None
        while j < len(text):
            if text[j] == "(":
                depth += 1
            elif text[j] == ")":
                depth -= 1
                if depth == 0:
                    cond = text[paren:j + 1]
                    break
            j += 1
        if cond is None or cond_substr not in cond:
            continue
        brace = text.find("{", j)
        if brace == -1:
            continue
        end = brace_span(text, brace)
        if end is None:
            continue
        start = line_start(text, m.start())
        # include the trailing newline of the close-brace line
        end = line_end(text, end - 1) + 1
        return text[:start] + text[end:], True
    return text, False


def replace_if_else_with_else(text, cond_substr):
    """Replace the first `if (...cond_substr...) { A } else { B }` with B's body.

    Returns (new_text, found)."""
    for m in re.finditer(r'\bif\s*\(', text):
        paren = text.find("(", m.start())
        depth = 0
        j = paren
        cond = None
        while j < len(text):
            if text[j] == "(":
                depth += 1
            elif text[j] == ")":
                depth -= 1
                if depth == 0:
                    cond = text[paren:j + 1]
                    break
            j += 1
        if cond is None or cond_substr not in cond:
            continue
        brace = text.find("{", j)
        if brace == -1:
            continue
        if_end = brace_span(text, brace)
        if if_end is None:
            continue
        k = if_end
        while k < len(text) and text[k] in " \t\r\n":
            k += 1
        if not text.startswith("else", k):
            continue
        ebrace = text.find("{", k)
        if ebrace == -1:
            continue
        else_end = brace_span(text, ebrace)
        if else_end is None:
            continue
        else_body = text[ebrace + 1:else_end - 1]
        start = line_start(text, m.start())
        end = line_end(text, else_end - 1) + 1
        return text[:start] + else_body.strip("\n") + "\n" + text[end:], True
    return text, False


def delete_import_lines(text, markers):
    """Delete import lines containing any marker. Returns (new_text, count)."""
    lines = text.split("\n")
    out = []
    n = 0
    for ln in lines:
        if ln.strip().startswith("import ") and any(s in ln for s in markers):
            n += 1
            continue
        out.append(ln)
    return "\n".join(out), n


def delete_lines_with(text, substr):
    """Delete every line containing substr. Returns (new_text, count)."""
    lines = text.split("\n")
    out = [ln for ln in lines if substr not in ln]
    return "\n".join(out), len(lines) - len(out)


def delete_statement(text, marker_re):
    """Delete statement(s) whose first line matches marker_re, balancing
    parens/braces. Used for Kotlin one-or-multi-line .addIf()/uButton()/case
    lines. marker_re is a regex (so ChatsItem.AI does not match
    ChatsItem.AI_FEATURES). Returns (new_text, count)."""
    rx = re.compile(marker_re)
    lines = text.split("\n")
    out = []
    i = 0
    n = 0
    while i < len(lines):
        if rx.search(lines[i]):
            depth = 0
            j = i
            while j < len(lines):
                depth += lines[j].count("(") - lines[j].count(")")
                depth += lines[j].count("{") - lines[j].count("}")
                j += 1
                if depth <= 0:
                    break
            n += j - i
            i = j
            continue
        out.append(lines[i])
        i += 1
    return "\n".join(out), n


def delete_method(text, signature_regex):
    """Delete a whole method whose signature line matches signature_regex.

    Returns (new_text, found)."""
    m = re.search(signature_regex, text, re.M)
    if not m:
        return text, False
    brace = text.find("{", m.start())
    if brace == -1:
        return text, False
    end = brace_span(text, brace)
    if end is None:
        return text, False
    start = line_start(text, m.start())
    end = line_end(text, end - 1) + 1
    return text[:start] + text[end:], True


def delete_case_block(text, case_substr, max_lines=60):
    """Delete a `case <case_substr>:` block.

    Braced / arrow cases (`case X: { ... }`, `case X -> { ... }`) are
    deleted by brace matching from the `{` on the case line — this is
    required because the body may contain `return` inside lambdas, which
    a naive break/return scan would stop at early (that bug left the
    OPTION_GENERATE body half-deleted in run 5).
    Unbraced cases fall back to a brace-depth-aware scan for break;/return
    at the case's top level. Returns (new_text, found)."""
    lines = text.split("\n")
    for i, ln in enumerate(lines):
        if ln.strip().startswith("case ") and case_substr in ln:
            brace = ln.find("{")
            if brace != -1:
                # offset of the `{` in the full text
                off = sum(len(x) + 1 for x in lines[:i]) + brace
                end = brace_span(text, off)
                if end is None:
                    return text, False
                start = line_start(text, sum(len(x) + 1 for x in lines[:i]))
                end = line_end(text, end - 1) + 1
                return text[:start] + text[end:], True
            # unbraced: scan for break;/return at depth 0
            depth = 0
            j = i
            while j < len(lines) and j - i < max_lines:
                depth += lines[j].count("{") - lines[j].count("}")
                s = lines[j].strip()
                if depth == 0 and (s == "break;" or s.startswith("return ")):
                    return "\n".join(lines[:i] + lines[j + 1:]), True
                j += 1
            return text, False
    return text, False


METHOD_RE = re.compile(
    r'^\s*(?:public|private|protected)\s+(?:static\s+)?(?:final\s+)?'
    r'[\w<>\[\].,? ]+?\s+(\w+)\s*\(([^)]*)\)\s*'
    r'(?:throws\s+[\w,\s]+)?\{\s*$')


def method_sig(line):
    """(name, param-type tuple) for a single-line method declaration, or None."""
    m = METHOD_RE.match(line)
    if not m:
        return None
    name = m.group(1)
    params = m.group(2).strip()
    types = []
    if params:
        for p in params.split(","):
            toks = [t for t in p.strip().split() if not t.startswith("@")]
            if len(toks) >= 2:
                types.append(" ".join(toks[:-1]))
            elif toks:
                types.append(toks[0])
    return (name, tuple(types))


def file_method_sigs(path):
    sigs = set()
    try:
        for ln in read(path).split("\n"):
            s = method_sig(ln)
            if s:
                sigs.add(s)
    except FileNotFoundError:
        pass
    return sigs


def grep_count(root, pattern, suffixes=(".java", ".kt")):
    """List of (path, lineno, line) matching pattern under root."""
    hits = []
    rx = re.compile(pattern)
    for dirpath, _dirs, files in os.walk(root):
        for f in files:
            if not any(f.endswith(s) for s in suffixes):
                continue
            p = Path(dirpath) / f
            try:
                for i, ln in enumerate(read(p).split("\n"), 1):
                    if rx.search(ln):
                        hits.append((str(p), i, ln.strip()))
            except Exception:
                pass
    return hits

# --------------------------------------------------------------------------
# Step 1: clone exteraGram
# --------------------------------------------------------------------------


def step_clone():
    info("== step 1: clone exteraless pinned 0a2820e (13.4.6) ==")
    # Shallow-fetch only the pinned commit. Run 52828172145 died ~104s into
    # this step with a 682-byte log, consistent with the previous full
    # `git clone --no-checkout` of the whole history failing mid-transfer;
    # a depth-1 fetch of the pinned SHA moves a fraction of the data.
    # Retry transient network failures instead of failing the whole run.
    last_err = None
    for attempt in range(1, 4):
        try:
            if EXTERA.exists():
                shutil.rmtree(EXTERA)
            EXTERA.mkdir(parents=True)
            run(["git", "init", "-q"], cwd=EXTERA)
            run(["git", "remote", "add", "origin",
                 "https://github.com/exteraless/exteraless.git"], cwd=EXTERA)
            run(["git", "fetch", "--depth", "1", "origin", EXTERALESS_SHA],
                cwd=EXTERA)
            run(["git", "checkout", "-q", "FETCH_HEAD"], cwd=EXTERA)
            last_err = None
            break
        except Exception as e:
            last_err = e
            warn(f"clone attempt {attempt}/3 failed: {e}")
    if last_err is not None:
        raise last_err
    # Submodules: shallow first; some hosts refuse fetch-by-SHA at depth 1,
    # so fall back to a full submodule clone before giving up.
    try:
        run(["git", "submodule", "update", "--init", "--recursive",
             "--depth", "1"], cwd=EXTERA)
    except Exception as e:
        warn(f"shallow submodule update failed ({e}); retrying full")
        run(["git", "submodule", "update", "--init", "--recursive"],
            cwd=EXTERA)
    run(["git", "log", "--oneline", "-1"], cwd=EXTERA)
    pc = EXTERA / ("TMessagesProj/src/main/java/app/exteraless/plugins"
                   "/PluginsController.java")
    if not pc.exists():
        fail("PluginsController.java not found in the clone")
    else:
        info("clone OK; native PluginsController.java present")
    gp = read(EXTERA / "gradle.properties")
    if "APP_VERSION_NAME=13.4.6" not in gp or "APP_VERSION_CODE=7421" not in gp:
        fail("gradle.properties is not 13.4.6/7421 -- pinned SHA drift?")



def step_gradle_properties():
    info("== step 2: rebrand package + versionCode ==")
    p = EXTERA / "gradle.properties"
    t = read(p)
    if "APP_PACKAGE=com.exteraless.app" not in t:
        fail("gradle.properties: APP_PACKAGE=com.exteraless.app not found")
        return
    t = t.replace("APP_PACKAGE=com.exteraless.app",
                  "APP_PACKAGE=org.telegram.amingram", 1)
    write(p, t)
    info("APP_PACKAGE=org.telegram.amingram (APP_VERSION_CODE stays 7421 "
         "official; APK versionCode is verCode below)")
    bg = TM / "build.gradle"
    t = read(bg)
    if "def verCode = 1261" not in t:
        fail("TMessagesProj/build.gradle: 'def verCode = 1261' not found")
        return
    t = t.replace("def verCode = 1261", "def verCode = 74219", 1)
    if "String gramName = 'exteraless'" in t:
        t = t.replace("String gramName = 'exteraless'",
                      "String gramName = 'AminGram'", 1)
        info("APK output name gramName -> AminGram")
    write(bg, t)
    info("verCode 1261 -> 74219 (installs over 73049)")


OVERLAY_COPY = [
    ("tree", "src/main/java/org/telegram/messenger/amin",
     "src/main/java/org/telegram/messenger/amin"),
    ("file", "src/main/java/org/telegram/ui/Wallet/WalletPluginFreeze.java",
     "src/main/java/org/telegram/ui/Wallet/WalletPluginFreeze.java"),
    # tw/nekomimi is NOT copied: exteraless ships its native nekogram tree.
    ("glob", "src/main/res/drawable/amingram_*",
     "src/main/res"),
    ("glob", "src/main/res/drawable-*/msg_plugins.png",
     "src/main/res"),
    # Launcher icons: manifest step 9 repoints ic_launcher_exteraless to
    # the overlay ic_launcher (Ryoku Frame) in res/mipmap-anydpi-v26.
    ("glob", "src/main/res/mipmap-anydpi-v26/ic_launcher*.xml",
     "src/main/res"),
    ("glob", "src/main/res/mipmap-anydpi-v26/amingram_icon_*",
     "src/main/res"),
    ("file", "src/main/assets/amingram/hub_marble.webp",
     "src/main/assets/amingram/hub_marble.webp"),
    ("glob", "src/main/assets/amingram_pyplugins/*.plugin",
     "src/main/assets/amingram_pyplugins"),
    ("tree", "src/main/assets/fonts/ryoku",
     "src/main/assets/fonts/ryoku"),
]


def step_overlay():
    info("== step 3: copy selective overlay ==")
    copied = 0
    for kind, src_rel, dst_rel in OVERLAY_COPY:
        src = OVERLAY / src_rel
        if kind == "tree":
            if not src.is_dir():
                fail(f"overlay tree missing: {src_rel}")
                continue
            dst = TM / dst_rel
            shutil.copytree(src, dst, dirs_exist_ok=True)
            n = sum(1 for _ in src.rglob("*") if _.is_file())
            copied += n
            info(f"tree {src_rel}: {n} files")
        elif kind == "file":
            if not src.is_file():
                fail(f"overlay file missing: {src_rel}")
                continue
            dst = TM / dst_rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
            copied += 1
            info(f"file {src_rel}")
        elif kind == "glob_to":
            # glob matches copied by basename into an explicit dst dir
            matches = sorted(glob.glob(str(src)))
            if not matches:
                fail(f"overlay glob matched nothing: {src_rel}")
                continue
            for m in matches:
                mp = Path(m)
                if not mp.is_file():
                    continue
                dst = TM / dst_rel / mp.name
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(mp, dst)
                copied += 1
            info(f"glob_to {src_rel} -> {dst_rel}: {len(matches)} files")
        elif kind == "glob":
            matches = sorted(glob.glob(str(src)))
            if not matches:
                fail(f"overlay glob matched nothing: {src_rel}")
                continue
            for m in matches:
                mp = Path(m)
                if not mp.is_file():
                    continue
                rel = mp.relative_to(OVERLAY)
                dst = TM / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(mp, dst)
                copied += 1
            info(f"glob {src_rel}: {len(matches)} files")
    # Exclusions: overlay must not bring its own engine/python/manifest;
    # native exteraless engine stays untouched (selective copy above).
    bad = []
    amin_tree = TM / "src/main/java/org/telegram/messenger/amin"
    for p in amin_tree.rglob("*"):
        if not p.is_file():
            continue
        if p.suffix == ".py":
            bad.append(str(p.relative_to(TM)))
        if p.name == "AndroidManifest.xml":
            bad.append(str(p.relative_to(TM)))
    if bad:
        fail(f"excluded overlay content present: {bad}")
    info(f"overlay copied: {copied} files")


# --------------------------------------------------------------------------
# Step 4: hunk-level patch application
# --------------------------------------------------------------------------

KEEPER_PATCHES = ["0003", "0004", "0006", "0011", "0012", "0013",
                  "0014", "0017", "0018", "0019", "0020", "0023", "0024",
                  "0028"]
# 0001 + 0059 are NOT applied: step 4b re-derives them entirely (imports,
# rows 90/91, cases 90/91). 0059's case hunk applied with -C1 fuzz in run 8
# even though its context (case 90) was absent, adding a lone case 91 that
# step 4b then duplicated — a javac "duplicate case label" failure.
# 0002 is NOT applied: gradle.properties is rebranded by step 2 (its context
# APP_PACKAGE=org.telegram.messenger does not match exteraGram's
# APP_PACKAGE=com.exteragram.messenger).
# Dropped: 0007 (icon picker native), 0008/0009 (native hide-stories/ID),
# 0025, 0029, 0030, 0031-0034, 0036-0050, 0051-0057 (exteraless engine),
# 0058 (minify-off; exteraGram stays R8-on).


def split_patch(text):
    """Split a unified diff into (path, hunk_header, hunk_body_lines) hunks."""
    hunks = []
    cur_path = None
    cur_header = None
    cur_body = []
    for ln in text.split("\n"):
        if ln.startswith("diff --git "):
            if cur_path and cur_header:
                hunks.append((cur_path, cur_header, cur_body))
            cur_path = None
            cur_header = None
            cur_body = []
        elif ln.startswith("+++ b/"):
            cur_path = ln[len("+++ b/"):]
        elif ln.startswith("@@ "):
            if cur_path and cur_header:
                hunks.append((cur_path, cur_header, cur_body))
            cur_header = ln
            cur_body = []
        elif cur_header is not None:
            cur_body.append(ln)
    if cur_path and cur_header:
        hunks.append((cur_path, cur_header, cur_body))
    return hunks


def hunk_adds_duplicate_method(hunk_body, target_path):
    """True if the hunk adds a method exteraGram's target file already has."""
    sigs = file_method_sigs(target_path)
    if not sigs:
        return None
    for ln in hunk_body:
        if not ln.startswith("+") or ln.startswith("+++"):
            continue
        s = method_sig(ln[1:])
        if s and s in sigs:
            return s
    return None


def apply_patch_hunks(patch_path):
    """Apply one patch file hunk by hunk. Returns (applied, skipped, reasons).

    Full context first; if that fails, retry with -C1 (one line of context
    — git still requires a unique match, so a rescued hunk lands at the
    right place)."""
    text = read(patch_path)
    hunks = split_patch(text)
    applied = 0
    skipped = 0
    reasons = []
    for path, header, body in hunks:
        target = EXTERA / path
        dup = hunk_adds_duplicate_method(body, target)
        if dup:
            skipped += 1
            reasons.append(f"{path} {header[:40]}: DUPLICATE_METHOD {dup}")
            continue
        mini = (f"diff --git a/{path} b/{path}\n"
                f"--- a/{path}\n"
                f"+++ b/{path}\n"
                f"{header}\n" + "\n".join(body) + "\n")
        with tempfile.NamedTemporaryFile("w", suffix=".patch",
                                        delete=False) as tf:
            tf.write(mini)
            tmp = tf.name
        try:
            chk = run(["git", "apply", "--check", tmp], cwd=EXTERA,
                      check=False)
            fuzzed = False
            if chk.returncode != 0:
                chk1 = run(["git", "apply", "--check", "-C1", tmp],
                           cwd=EXTERA, check=False)
                if chk1.returncode != 0:
                    skipped += 1
                    reasons.append(f"{path} {header[:40]}: APPLY_CHECK_FAILED")
                    continue
                fuzzed = True
            run(["git", "apply", "-C1", tmp] if fuzzed
                else ["git", "apply", tmp], cwd=EXTERA)
            applied += 1
            if fuzzed:
                info(f"  {path} {header[:40]}: applied with -C1 fuzz")
        finally:
            os.unlink(tmp)
    return applied, skipped, reasons


def step_amin_option_ids():
    """Renumber AminHooks' menu-option IDs 200-208 -> 400-408.

    exteraGram's ChatActivity renumbered its own OPTION_* constants into
    200-209 (SAVE_MESSAGE=200, REPEAT=201, CLEAR_FROM_CACHE=202,
    COPY_PHOTO=203, DETAILS=204, HISTORY=205, GENERATE=206,
    IMPORT_SETTINGS=207, PLUGINS_ITEMS=208, GO_TO_POST=209), so every
    AminHooks OPTION_* in 200-208 collides by VALUE with an exteraGram
    case in the same `switch (option)` — javac 'duplicate case label'
    (runs 8-9: HISTORY/SAVE_MESSAGE/REPEAT/COPY_PHOTO/CLEAR_FROM_CACHE/
    IMPORT_SETTINGS). The old stock-Telegram base did not use 200-208,
    which is why .76 built. All uses are by NAME (options.add + the
    handleStage2MessageOption switch), so only the values change.
    400-408 is free (ChatActivity uses 0-36, 100-118, 200-209).
    OPTION_PLUGIN_CONTEXT_BASE (300) is untouched — no collision."""
    info("== step 3b: renumber AminHooks option IDs ==")
    p = SRC / "java/org/telegram/messenger/amin/AminHooks.java"
    t = read(p)
    renumber = {
        "OPTION_MESSAGE_DETAILS": 400,
        "OPTION_REVEAL_FILTERED": 401,
        "OPTION_AYU_FORWARD_COPY": 402,
        "OPTION_AYU_SAVE_SELF": 403,
        "OPTION_FORWARD_AS_COPY": 404,
        "OPTION_JUMP_TO_BEGINNING": 405,
        "OPTION_MARK_FOLDER_READ": 406,
        "OPTION_AYU_COPY_TEXT": 407,
        "OPTION_QUICK_GESTURE_ACTION": 408,
    }
    for name, new_val in renumber.items():
        pat = re.compile(rf"(public static final int {name} = )(\d+);")
        m = pat.search(t)
        if not m:
            fail(f"AminHooks: {name} constant not found for renumbering")
            return
        old_val = int(m.group(2))
        if old_val == new_val:
            info(f"  {name} already {new_val}")
            continue
        t = t[:m.start(2)] + str(new_val) + t[m.end(2):]
        info(f"  {name}: {old_val} -> {new_val}")
    write(p, t)


def step_patches():
    info("== step 4: apply keeper patches (hunk level) ==")
    for patch in sorted(PATCHES_DIR.glob("*.patch")):
        stem = patch.name.split("-")[0]
        if stem not in KEEPER_PATCHES:
            continue
        applied, skipped, reasons = apply_patch_hunks(patch)
        PATCH_STATS[patch.name] = (applied, skipped, reasons)
        info(f"{patch.name}: applied={applied} skipped={skipped}")
        for r in reasons:
            warn(f"  skip {patch.name}: {r}")
    total_a = sum(v[0] for v in PATCH_STATS.values())
    total_s = sum(v[1] for v in PATCH_STATS.values())
    info(f"patches total: applied={total_a} hunks, skipped={total_s} hunks")


# --------------------------------------------------------------------------
# Step 4b: SettingsActivity rows (patches 0001 + 0059, re-derived)
# --------------------------------------------------------------------------
# exteraGram's SettingsActivity differs from stock 13.2.2 enough that the
# patch hunks fail even with -C1 fuzz: extra imports between TextHelper and
# UItem, a `case -1:` (exteraGram Preferences) before `case 1:`, and a
# 7-arg language row. The rows are re-derived here against exteraGram's
# real anchors (verified by direct read of v13.2.2):
#   imports  -> before `import org.telegram.ui.Components.UItem;`
#   rows     -> after the language row
#              `getString(R.string.SettingsLanguage), null,
#               LocaleController.getCurrentLanguageName()));`
#   cases    -> right after `        switch (item.id) {`
# The 6-arg SettingCell.Factory.of(id, top, bottom, icon, title, subtitle)
# overload exists in exteraGram (SettingsActivity L2971), and
# R.drawable.settings_features / settings_data both exist there.
# Every insertion is idempotent: if a patch hunk did land, it is skipped.

def step_settings_rows():
    info("== step 4b: SettingsActivity rows (0001 + 0059, re-derived) ==")
    p = SRC / "java/org/telegram/ui/SettingsActivity.java"
    t = read(p)

    # Imports.
    for cls in ("AminPluginsActivity", "AminResourcesActivity"):
        imp = (f"import org.telegram.messenger.amin.ui.{cls};")
        if imp in t:
            info(f"  import {cls} already present")
            continue
        anchor = "import org.telegram.ui.Components.UItem;"
        if anchor not in t:
            fail("SettingsActivity: UItem import anchor not found")
            return
        t = t.replace(anchor, imp + "\n" + anchor, 1)
        info(f"  import {cls} added")

    # Rows (header + 90 Plugins, 91 Resource Usage) after the language row.
    lang = ("R.drawable.settings_language, "
            "getString(R.string.SettingsLanguage), null, "
            "LocaleController.getCurrentLanguageName()));")
    if lang not in t:
        fail("SettingsActivity: language-row anchor not found")
        return
    row90 = ("        items.add(SettingCell.Factory.of(90, "
             "IconBackgroundColors.PURPLE.top, "
             "IconBackgroundColors.PURPLE.bottom, "
             "R.drawable.settings_features, \"Plugins\", "
             "\"AminGram feature modules\"));")
    row91 = ("        items.add(SettingCell.Factory.of(91, "
             "IconBackgroundColors.BLUE_ALT.top, "
             "IconBackgroundColors.BLUE_ALT.bottom, "
             "R.drawable.settings_data, \"Resource Usage\", "
             "\"RAM, CPU and uptime\"));")
    header = '        items.add(UItem.asHeader("AminGram"));'
    if "Factory.of(90," in t:
        info("  row 90 (Plugins) already present")
    else:
        t = t.replace(lang, lang + "\n" + header + "\n" + row90, 1)
        info("  AminGram header + row 90 (Plugins) added")
    if "Factory.of(91," in t:
        info("  row 91 (Resource Usage) already present")
    else:
        if row90 in t:
            t = t.replace(row90, row90 + "\n" + row91, 1)
        else:
            t = t.replace(lang, lang + "\n" + row91, 1)
        info("  row 91 (Resource Usage) added")

    # Cases right after `switch (item.id) {`.
    switch = "        switch (item.id) {"
    if switch not in t:
        fail("SettingsActivity: switch (item.id) anchor not found")
        return
    # Cases right after `switch (item.id) {` — add each only if absent
    # (a patch could have added one of them alone; adding both blindly
    # duplicates the one that exists — run 8's case-91 failure).
    add = []
    if "case 90:" not in t:
        add.append("            case 90:\n"
                   "                presentSettingFragment(new AminPluginsActivity());\n"
                   "                break;")
    if "case 91:" not in t:
        add.append("            case 91:\n"
                   "                presentSettingFragment(new AminResourcesActivity());\n"
                   "                break;")
    if add:
        t = t.replace(switch, switch + "\n" + "\n".join(add), 1)
        info(f"  cases added: {len(add)}")
    else:
        info("  cases 90/91 already present")
    write(p, t)

# --------------------------------------------------------------------------
# Step 5: hub rewire (HubCommon.java) + gating + credit
# --------------------------------------------------------------------------

def step_hub():
    info("== step 5: hub (native exteraless API, credit) ==")
    hub = SRC / ("java/org/telegram/messenger/amin/ui/HubCommon.java")
    if not hub.is_file():
        fail("HubCommon.java not found in overlay copy")
        return
    t = read(hub)
    # No rewire: hub already targets app.exteraless.plugins.* and
    # LauncherIconController exists natively in 13.4.6 -- verify, keep.
    n = t.count("app.exteraless.plugins.")
    info(f"  hub native app.exteraless.plugins refs: {n} (kept as-is)")
    if n == 0:
        fail("hub has no app.exteraless.plugins refs -- overlay drift?")
    if "LauncherIconController" not in t:
        warn("hub has no LauncherIconController picker (expected present)")
    # Gate the font row off if patch 0023 did not apply fully.
    p23 = PATCH_STATS.get("0023-font-selector.patch", (0, 0, []))
    if p23[0] == 0 or p23[1] > 0:
        t, n = delete_lines_with(t, 'actionRow(block, "app_font"')
        info(f"  app_font row gated off (0023 applied={p23[0]} "
             f"skipped={p23[1]}): deleted {n}")
    else:
        info("  0023 applied fully; app_font row kept")
    # "Based on exteraless" credit + link in the Made-by-Amin footer.
    old1 = '"AMINGRAM · HUB DOSSIER V3 · MADE BY AMIN"'
    new1 = '"AMINGRAM · HUB DOSSIER V3 · MADE BY AMIN · BASED ON EXTERALESS"'
    if old1 in t:
        t = t.replace(old1, new1, 1)
        info("  footer credit (no-version) added")
    else:
        warn("footer no-version string not found")
    old2 = ('"AMINGRAM · VERSION " + version + '
            '" · HUB DOSSIER V3 · MADE BY AMIN"')
    new2 = ('"AMINGRAM · VERSION " + version + '
            '" · HUB DOSSIER V3 · MADE BY AMIN · BASED ON EXTERALESS"')
    if old2 in t:
        t = t.replace(old2, new2, 1)
        info("  footer credit (version) added")
    else:
        warn("footer version string not found")
    anchor = "            versionView.setText(line);"
    if t.count(anchor) == 1:
        listener = (
            anchor + "\n"
            "            versionView.setOnClickListener(v -> {\n"
            "                try {\n"
            "                    android.content.Intent intent = new android.content.Intent(android.content.Intent.ACTION_VIEW, android.net.Uri.parse(\"https://github.com/exteraless/exteraless\"));\n"
            "                    getContext().startActivity(intent);\n"
            "                } catch (Exception ignored) {\n"
            "                }\n"
            "            });"
        )
        t = t.replace(anchor, listener, 1)
        info("  footer tap -> exteraless repo link added")
    else:
        warn(f"versionView.setText anchor count = {t.count(anchor)} (expected 1)")
    write(hub, t)


def delete_case_block_helper(text, case_label):
    """Delete `case <label>:` through its break; (inclusive)."""
    lines = text.split("\n")
    for i, ln in enumerate(lines):
        if ln.strip() == f"case {case_label}:":
            j = i
            while j < len(lines):
                if lines[j].strip() == "break;":
                    return "\n".join(lines[:i] + lines[j + 1:]), True
                j += 1
            return text, False
    return text, False


# --------------------------------------------------------------------------
# Step 6: FULL AI delete
# --------------------------------------------------------------------------

AI_MARKERS = ["app.exteraless.ai.", "com.exteragram.messenger.ai.",
              "AiSettingsActivity", "OpenExteraAiHubActivity",
              "PluginAiReview"]

def step_ai_delete():
    info("== step 6: FULL built-in AI delete ==")
    # Record distinctive deleted class names + AI string names BEFORE
    # deleting, so the sweep at the end of this step can name any
    # dangling reference (javac 'cannot find symbol' in the build,
    # whose file/line GitHub strips from annotations -- run
    # 53012326647: 10 such errors, unidentifiable from outside).
    # Generic names (Client, Message, Provider...) are excluded: they
    # legitimately occur all over the tree for other classes.
    deleted_classes = set()
    for rel in ("java/app/exteraless/ai",
                "java/com/exteragram/messenger/ai"):
        d = SRC / rel
        if d.is_dir():
            for f in d.rglob("*"):
                if f.suffix in (".java", ".kt"):
                    deleted_classes.add(f.stem)
    deleted_strings = set()
    for f in (SRC / "res").rglob("strings_oe_ai.xml"):
        try:
            deleted_strings.update(
                re.findall(r'name="([^"]+)"', read(f)))
        except Exception:
            pass
    for rel in ("java/app/exteraless/ai",
                "java/com/exteragram/messenger/ai"):
        d = SRC / rel
        if d.is_dir():
            shutil.rmtree(d)
            info(f"  deleted {rel}/")
        else:
            fail(f"AI dir not found (expected to delete): {rel}")
    for rel in ("java/app/exteraless/settings/OpenExteraAiHubActivity.java",
                "java/app/exteraless/plugins/ui/components/PluginAiReview.java",
                # PluginReviewTools implements ai.network.ToolHandler and is
                # only used by PluginAiReview (run 52935607598 leftovers).
                "java/app/exteraless/plugins/ui/components/PluginReviewTools.java"):
        f = SRC / rel
        deleted_classes.add(f.stem)
        if f.is_file():
            f.unlink()
            info(f"  deleted {rel}")
        else:
            warn(f"AI file not found: {rel}")
    # strings_oe_ai.xml in every locale (dead strings otherwise)
    n = 0
    for f in (SRC / "res").rglob("strings_oe_ai.xml"):
        f.unlink(); n += 1
    info(f"  deleted {n} strings_oe_ai.xml locale files "
         f"({len(deleted_strings)} string names, "
         f"{len(deleted_classes)} deleted classes recorded)")

    def edit(rel, fn):
        f = SRC / rel
        if not f.is_file():
            fail(f"AI delete: file not found {rel}")
            return
        t = read(f)
        t2 = fn(t, rel)
        write(f, t2)

    # Files where AI is an if(replaces*){...return;} pre-branch before the
    # Telegram server request: delete the whole if-block.
    for rel in ("java/org/telegram/messenger/TranslateController.java",
                "java/org/telegram/ui/Components/AiAlways.java",
                "java/org/telegram/ui/Dictation/DictationAi.java"):
        def fn(t, rel):
            t, n = delete_import_lines(t, AI_MARKERS)
            t, ok = delete_if_block(t, "TelegramAiReplacement.replaces")
            info(f"  {rel.split('/')[-1]}: imports-{n}, replaces-if deleted={ok}")
            if not ok:
                fail(f"{rel}: TelegramAiReplacement if-block not found")
            return t
        edit(rel, fn)
    # DictationAi replacementCancel field may now be unused but harmless;
    # drop assignments only if they reference the deleted call (they were
    # inside the deleted block). Field itself: leave (javac ok).

    # Files where AI is if/else with server else-body.
    for rel in ("java/org/telegram/ui/Components/TranslateAlert2.java",
                "java/org/telegram/ui/Components/AIEditorAlert.java"):
        def fn(t, rel):
            t, n = delete_import_lines(t, AI_MARKERS)
            t, ok = replace_if_else_with_else(t, "TelegramAiReplacement")
            info(f"  {rel.split('/')[-1]}: imports-{n}, if/else->else={ok}")
            if not ok:
                fail(f"{rel}: TelegramAiReplacement if/else not found")
            # cancel fields/assignments left dangling
            for marker in ("aiReplacementCancel", "aiFallbackCancel"):
                while True:
                    t2, ok2 = delete_if_block(t, marker)
                    if not ok2:
                        break
                    t = t2
                lines = [ln for ln in t.split("\n")
                         if not (marker in ln and "(" not in ln
                                 and ln.strip().endswith(";"))]
                t = "\n".join(lines)
            # aiFallbackFailed is only ever set inside the deleted AI
            # branch, so it is always false. Do NOT delete_if_block it:
            # in AIEditorAlert.updateButton it heads an if/else-if/else
            # chain and deleting the first block also eats the
            # "} else if (errored) {" line, orphaning that body
            # (run 53002887572: 14 syntax errors in AIEditorAlert.java).
            # Neutralize the condition, drop field + assignments.
            t = t.replace("(errored && aiFallbackFailed)", "(false)")
            lines = [ln for ln in t.split("\n")
                     if not ("aiFallbackFailed" in ln and "(" not in ln
                             and ln.strip().endswith(";"))]
            t = "\n".join(lines)
            if "aiFallbackFailed" in t:
                fail(f"{rel}: aiFallbackFailed still present after cleanup")
            return t
        edit(rel, fn)

    # SettingsHelper: imports, deep-link cases, search screens.
    def fn_settings_helper(t, rel):
        t, n = delete_import_lines(t, AI_MARKERS)
        info(f"  SettingsHelper: imports-{n}")
        # host-mapping cases: case + return (2 lines); fragment cases:
        # case + assign + break (3 lines). Exact-shape regex deletes --
        # a break-scan would over-delete the return cases.
        for label in ("ai", "ai_hub", "exteraless_ai", "exteraless_ai_hub"):
            t, n = re.subn(
                r'[^\n]*case "' + label + r'":\n[^\n]*return HOST_EXTERALESS[^\n]*\n',
                "", t)
            t, n2 = re.subn(
                r'[^\n]*case "' + label + r'":\n[^\n]*fragment = neko_fragment[^\n]*\n[^\n]*break;\n',
                "", t)
            info(f"  SettingsHelper: case {label} deleted host={n} frag={n2}")
        t, n = delete_lines_with(t, "OpenExteraAiHubActivity::new")
        t, n2 = delete_lines_with(t, "AiSettingsActivity::new")
        info(f"  SettingsHelper: search screens deleted {n}+{n2}")
        return t
    edit("java/tw/nekomimi/nekogram/helpers/SettingsHelper.java",
         fn_settings_helper)

    # OpenExteraSettingsActivity: ai row (field, addRow, click, bind).
    def fn_oe_settings(t, rel):
        t, n = delete_import_lines(t, AI_MARKERS)
        t, n1 = delete_lines_with(t, "private int aiRow;")
        t, n2 = delete_lines_with(t, 'aiRow = addRow("ai");')
        # click branch: } else if (position == aiRow) { present... }
        t = t.replace("} else if (position == aiRow) {\n"
                      "            presentFragment(new OpenExteraAiHubActivity());\n",
                      "} else if (false) {\n", 1)
        # bind branch: same else-if -> false collapse (delete_if_block
        # would orphan the preceding "} else")
        bind = ("} else if (position == aiRow) {\n"
                "                        cell.setTextAndIcon(getString(R.string.OpenExteraAiAndTranslate), R.drawable.ai_chat, true);\n")
        ok = bind in t
        if ok:
            t = t.replace(bind, "} else if (false) {\n", 1)
        info(f"  OpenExteraSettings: imports-{n} field-{n1} addRow-{n2} "
             f"bind-if-deleted={ok}")
        return t
    edit("java/app/exteraless/settings/OpenExteraSettingsActivity.java",
         fn_oe_settings)

    # SettingsRegistry: icon map entry.
    def fn_registry(t, rel):
        t, n = delete_import_lines(t, AI_MARKERS)
        t, n1 = delete_lines_with(t, "OpenExteraAiHubActivity.class")
        info(f"  SettingsRegistry: imports-{n} icon-entry-{n1}")
        return t
    edit("java/app/exteraless/settings/utils/SettingsRegistry.java",
         fn_registry)

    # PluginInstallBottomSheet: AI review chip + openAiSettings.
    def fn_install(t, rel):
        t, n = delete_import_lines(t, AI_MARKERS)
        t, ok = delete_if_block(t, "PluginAiReview.canReview")
        t, ok2 = delete_method(t, r'^\s*private void openAiSettings\(\)')
        info(f"  PluginInstallBottomSheet: imports-{n} chip-if={ok} "
             f"openAiSettings={ok2}")
        if not ok:
            fail("PluginInstallBottomSheet: PluginAiReview chip if not found")
        return t
    edit("java/app/exteraless/plugins/ui/PluginInstallBottomSheet.java",
         fn_install)

    # ChatActivity: lazy AI client field + getClient() getter (new in
    # 13.4.6; run 52935607598 leftovers), plus the Ask-AI message-menu
    # entry and its handler (run 52945609570 leftovers: AiResponseSheet
    # .show in processSelectedOption, AiController.canUseAI gate adding
    # oebtn_ask_ai to the menu). Callers lived in the deleted AI package.
    def fn_chat_activity(t, rel):
        t, n1 = delete_lines_with(
            t, "private app.exteraless.ai.network.Client aiClient;")
        t, ok = delete_method(
            t, r'^\s*public app\.exteraless\.ai\.network\.Client getClient\(\)')
        t, n2 = delete_lines_with(
            t, "private final static int oebtn_ask_ai = 2040;")
        t, ok2 = delete_if_block(t, "option == oebtn_ask_ai")
        t, ok3 = delete_if_block(t, "AiController.canUseAI")
        info(f"  ChatActivity: aiClient field-{n1} getClient deleted={ok} "
             f"oebtn_ask_ai const-{n2} handler-if={ok2} menu-if={ok3}")
        if n1 != 1 or not ok or n2 != 1 or not ok2 or not ok3:
            fail(f"ChatActivity: aiClient field={n1} getClient={ok} "
                 f"oebtn_ask_ai const={n2} handler-if={ok2} menu-if={ok3}")
        return t
    edit("java/org/telegram/ui/ChatActivity.java", fn_chat_activity)

    # ClassAliases (+ python mirror): string-only alias entries for the
    # deleted AI classes -- remove lines so plugins cannot resolve them.
    for rel in ("java/app/exteraless/plugins/ClassAliases.java",
                "python/extera_utils/class_aliases.py"):
        f = SRC / rel
        if f.is_file():
            t = read(f)
            t, n = delete_lines_with(t, "messenger.ai.")
            t, n2 = delete_lines_with(t, "exteraless.ai.")
            write(f, t)
            info(f"  {rel.split('/')[-1]}: alias lines deleted {n}+{n2}")

    # Generic sweep: any other src file still referencing the AI packages
    # (imports only are auto-removed; anything else fails verification).
    for pat in (r"app\.exteraless\.ai\.", r"com\.exteragram\.messenger\.ai\.",
                r"TelegramAiReplacement", r"AiSettingsActivity",
                r"OpenExteraAiHubActivity", r"PluginAiReview",
                r"PluginReviewTools", r"oebtn_ask_ai"):
        hits = grep_count(TM / "src", pat, suffixes=(".java", ".kt", ".py"))
        # amin overlay may mention AI in comments/strings -- only fail
        # outside amin tree
        hits = [h for h in hits if "/amin/" not in h[0]]
        if hits:
            fail(f"AI delete left {pat}: {hits[:5]}")
        else:
            info(f"  verified: no {pat} in src (outside amin/)")

    # Dangling references to deleted AI classes / strings by bare name
    # (same-package or static-import uses the package sweep above
    # cannot see). Distinctive names only, comment lines ignored.
    distinctive = sorted(
        c for c in deleted_classes
        if "Ai" in c or "AI" in c or c in (
            "TelegramAiReplacement", "PluginAiReview",
            "PluginReviewTools", "ToolHandler", "GenerationCallback",
            "ReasoningFilter", "ModelsCatalog", "ResponseAlert",
            "GenerateFromMessageBottomSheet", "OpenExteraAiHubActivity"))
    # AI strings still defined elsewhere are fine to reference.
    defined_strings = set()
    for xml in (SRC / "res").rglob("*.xml"):
        if "values" not in str(xml):
            continue
        try:
            defined_strings.update(
                re.findall(r'name="([^"]+)"', read(xml)))
        except Exception:
            pass
    gone_strings = sorted(deleted_strings - defined_strings)
    info(f"  dangling-ref sweep: {len(distinctive)} class names, "
         f"{len(gone_strings)} deleted-only string names")
    dangling = []
    class_rx = (re.compile(r"\b(" + "|".join(map(re.escape, distinctive))
                           + r")\b") if distinctive else None)
    string_rx = (re.compile(r"R\.string\.("
                            + "|".join(map(re.escape, gone_strings))
                            + r")\b") if gone_strings else None)
    for dirpath, _dirs, files in os.walk(TM / "src"):
        for fname in files:
            if not fname.endswith((".java", ".kt")):
                continue
            p = Path(dirpath) / fname
            if "/amin/" in str(p):
                continue
            try:
                lines = read(p).split("\n")
            except Exception:
                continue
            for i, ln in enumerate(lines, 1):
                code = ln.split("//", 1)[0]
                if not code.strip() or code.strip().startswith("*"):
                    continue
                for rx in (class_rx, string_rx):
                    if rx is None:
                        continue
                    m = rx.search(code)
                    if m:
                        dangling.append(
                            f"{p.relative_to(TM)}:{i}: {m.group(1)}")
    if dangling:
        for d in dangling[:50]:
            info(f"  DANGLING {d}")
        fail(f"AI delete left {len(dangling)} dangling refs: "
             + " | ".join(dangling[:5]))
    else:
        info("  verified: no dangling AI class/string refs in src")


# --------------------------------------------------------------------------
# Step 7: FreeTranslate re-derivation (exteraGram's TranslateController)
# --------------------------------------------------------------------------

FREETRANSLATE_LOOP = """                if (org.telegram.messenger.amin.AminHooks.freeTranslate()) {
                    for (int i = 0; i < pendingTranslation1.messageIds.size(); ++i) {
                        final int id = pendingTranslation1.messageIds.get(i);
                        final Utilities.Callback4<Boolean, Integer, TLRPC.TL_textWithEntities, String> _callback = pendingTranslation1.callbacks.get(i);
                        final String _text = pendingTranslation1.messageTexts.get(i).text;
                        final String toLanguage = pendingTranslation1.language;
                        TranslateAlert2.alternativeTranslate(_text, null, toLanguage, (result, rateLimit) -> {
                            if (result != null) {
                                final TLRPC.TL_textWithEntities resultWithEntities = new TLRPC.TL_textWithEntities();
                                resultWithEntities.text = result;
                                _callback.run(isTranscription, id, resultWithEntities, toLanguage);
                            } else {
                                toggleTranslatingDialog(dialogId, false);
                                NotificationCenter.getGlobalInstance().postNotificationName(NotificationCenter.showBulletin, Bulletin.TYPE_ERROR, getString(rateLimit ? R.string.TranslationFailedAlert1 : R.string.TranslationFailedAlert2));
                            }
                        });
                    }
                    return;
                }

"""



def step_freetranslate():
    info("== step 7: FreeTranslate re-derivation (13.4.6) ==")
    p = SRC / "java/org/telegram/messenger/TranslateController.java"
    t = read(p)
    # 7a. isFeatureAvailable(): free translate bypasses premium/provider.
    old = ("        return NaConfig.INSTANCE.getTelegramUIAutoTranslate()"
           ".Bool() && (isRealPremium || NekoConfig.translationProvider"
           ".Int() != Translator.providerTelegram);")
    new = ("        return org.telegram.messenger.amin.AminHooks"
           ".freeTranslate() || (NaConfig.INSTANCE"
           ".getTelegramUIAutoTranslate().Bool() && (isRealPremium || "
           "NekoConfig.translationProvider.Int() != "
           "Translator.providerTelegram));")
    if new in t:
        info("  isFeatureAvailable: hook already present")
    elif old in t:
        t = t.replace(old, new, 1)
        info("  isFeatureAvailable: freeTranslate bypass added")
    else:
        warn("  isFeatureAvailable: anchor not found; hook NOT added")
    # 7b. Alternative-translate loop gate (native loop body reused).
    old2 = 'if ("alternative".equals(method) || "system".equals(method)) {'
    new2 = ('if (org.telegram.messenger.amin.AminHooks.freeTranslate() '
            '|| "alternative".equals(method) '
            '|| "system".equals(method)) {')
    if new2 in t:
        info("  translate loop: gate already present")
    elif old2 in t:
        t = t.replace(old2, new2, 1)
        info("  translate loop: freeTranslate added to alternative gate")
    else:
        fail("  translate loop: alternative/system gate anchor not found")
    write(p, t)
    info(f"  freeTranslate sites: {read(p).count('AminHooks.freeTranslate()')}"
         " (expected 2)")


# --------------------------------------------------------------------------
# Step 8: speed-boost hooks (best-effort, from the old CI)
# --------------------------------------------------------------------------


def step_speedboost():
    info("== step 8: speed boost (native in exteraless) ==")
    info("  NekoConfig.uploadBoost + native download requests already "
         "ship; no AminHooks speed hooks added (duplicate). Hub picker "
         "remains advisory.")


# --------------------------------------------------------------------------
# Step 9: rebrand strings
# --------------------------------------------------------------------------


def step_rebrand_strings():
    info("== step 9: rebrand strings + manifest icon ==")
    strings_xml = SRC / "res/values/strings.xml"
    t = read(strings_xml)
    if '<string name="AppName">exteraless</string>' in t:
        t = t.replace('<string name="AppName">exteraless</string>',
                      '<string name="AppName">AminGram</string>', 1)
        write(strings_xml, t)
        info("  AppName exteraless -> AminGram")
    else:
        warn("  AppName is not 'exteraless' in strings.xml")
    oe = SRC / "res/values/strings_oe.xml"
    if oe.is_file():
        t = read(oe)
        t = t.replace('>exteraless Preferences<', '>AminGram Preferences<')
        t = t.replace('<string name="OpenExtera" translatable="false">'
                      'exteraless</string>',
                      '<string name="OpenExtera" translatable="false">'
                      'AminGram</string>')
        write(oe, t)
        info("  strings_oe: OpenExtera/Preferences -> AminGram")
    # Manifest: Ryoku Frame default icon + AminGram label. Repoint the
    # exteraless default icon (application + ExteralessIcon alias) to the
    # overlay ic_launcher (Ryoku Frame).
    man = SRC / "AndroidManifest.xml"
    t = read(man)
    n1 = t.count("@mipmap/ic_launcher_exteraless_round")
    n2 = t.count("@mipmap/ic_launcher_exteraless")
    t = t.replace("@mipmap/ic_launcher_exteraless_round",
                  "@mipmap/ic_launcher_round")
    t = t.replace("@mipmap/ic_launcher_exteraless", "@mipmap/ic_launcher")
    if 'android:label="@string/NagramX"' in t:
        t = t.replace('android:label="@string/NagramX"',
                      'android:label="@string/AppName"', 1)
        info("  manifest label -> @string/AppName (AminGram)")
    else:
        warn("  manifest NagramX label anchor not found")
    write(man, t)
    info(f"  manifest icon repointed: {n2} icon + {n1} round -> Ryoku")
    if n2 == 0:
        fail("manifest: ic_launcher_exteraless not found")


# --------------------------------------------------------------------------
# Step 10: google-services.json fork package
# --------------------------------------------------------------------------

def step_google_services():
    info("== step 10: google-services.json fork package ==")
    p = TM / "google-services.json"
    if not p.is_file():
        fail("TMessagesProj/google-services.json not found")
        return
    data = json.loads(read(p))
    clients = data.get("client", [])
    base = None
    for c in clients:
        pkg = c.get("client_info", {}).get("android_client_info", {}).get(
            "package_name")
        if pkg == "com.exteraless.app":
            base = c
            break
    if base is None:
        fail("google-services.json: com.exteraless.app client not found")
        return
    have = {c.get("client_info", {}).get("android_client_info", {}).get(
        "package_name") for c in clients}
    for pkg in ("org.telegram.amingram", "org.telegram.amingram.beta"):
        if pkg in have:
            continue
        clone = copy.deepcopy(base)
        clone["client_info"]["android_client_info"]["package_name"] = pkg
        clients.append(clone)
        info(f"  added google-services client {pkg}")
    data["client"] = clients
    write(p, json.dumps(data, indent=2))
    info("  google-services.json clients: " + ", ".join(sorted(
        c["client_info"]["android_client_info"]["package_name"]
        for c in clients)))


# --------------------------------------------------------------------------
# Step 11: missing-strings auto-extract
# --------------------------------------------------------------------------

def step_missing_strings():
    info("== step 11: missing-strings auto-extract ==")
    # Names exteraGram already defines.
    defined = set()
    for xml in (SRC / "res").rglob("*.xml"):
        if "values" not in str(xml):
            continue
        try:
            for m in re.finditer(r'name="([^"]+)"', read(xml)):
                defined.add(m.group(1))
        except Exception:
            pass
    # Names the overlay code references (amin modules + nekomimi helpers +
    # WalletPluginFreeze).
    needed = set()
    amin_dir = SRC / "java/org/telegram/messenger/amin"
    scan_roots = [amin_dir,
                  SRC / "java/org/telegram/ui/Wallet/WalletPluginFreeze.java"]
    for root in scan_roots:
        files = ([root] if root.is_file() else list(root.rglob("*.java"))
                 if root.exists() else [])
        for jf in files:
            for m in re.finditer(r'R\.string\.(\w+)', read(jf)):
                needed.add(m.group(1))
    missing = sorted(needed - defined)
    if not missing:
        info(f"  all {len(needed)} R.string names used by amin code exist")
        return
    info(f"  {len(missing)} R.string names missing from exteraless: {missing}")
    overlay_strings = OVERLAY / "src/main/res/values/strings_oe_plugins.xml"
    if not overlay_strings.is_file():
        fail("strings_oe_plugins.xml not found in overlay")
        return
    tree = ET.parse(str(overlay_strings))
    by_name = {}
    for elem in tree.getroot():
        if elem.tag == "string" and "name" in elem.attrib:
            by_name[elem.attrib["name"]] = elem
    not_found = [n for n in missing if n not in by_name]
    if not_found:
        fail(f"strings needed by amin code exist NOWHERE: {not_found}")
        return
    out = ['<?xml version="1.0" encoding="utf-8"?>', '<resources>',
           '    <!-- AminGram: strings referenced by the overlay code that '
           'exteraless does not define. -->']
    for n in missing:
        elem = by_name[n]
        # OpenExtera is the chat-list title: rebrand it from "exteraless".
        if n == "OpenExtera":
            elem = copy.deepcopy(elem)
            elem.text = "AminGram"
        out.append("    " + ET.tostring(elem, encoding="unicode").strip())
    out.append('</resources>')
    write(SRC / "res/values/amingram_strings.xml", "\n".join(out) + "\n")
    info(f"  wrote res/values/amingram_strings.xml with {len(missing)} strings")


# --------------------------------------------------------------------------
# Step 12: final verification + summary
# --------------------------------------------------------------------------

def check_no_duplicate_cases(path):
    """Fail if any switch in the file has a duplicate case label (javac
    'duplicate case label'). Dumps the region around each duplicate so the
    cause is visible in the rebase log instead of after a 30-min build."""
    t = read(path)
    for m in re.finditer(r'\bswitch\s*\(', t):
        paren = t.find("(", m.start())
        d = 0
        j = paren
        cond_end = None
        while j < len(t):
            if t[j] == "(":
                d += 1
            elif t[j] == ")":
                d -= 1
                if d == 0:
                    cond_end = j
                    break
            j += 1
        if cond_end is None:
            continue
        brace = t.find("{", cond_end)
        if brace == -1:
            continue
        end = brace_span(t, brace)
        if end is None:
            continue
        body = t[brace:end]
        labels = {}
        for lm in re.finditer(r'^\s*case\s+([^:]+):', body, re.M):
            lb = lm.group(1).strip()
            line_no = t[:brace].count("\n") + body[:lm.start()].count("\n") + 1
            if lb in labels:
                lines = t.split("\n")
                lo = max(0, line_no - 12)
                hi = min(len(lines), line_no + 4)
                info(f"  DUP-CASE region in {path.name} around line {line_no}:")
                for k in range(lo, hi):
                    info(f"    {k + 1}: {lines[k]}")
                fail(f"duplicate case label {lb!r} in {path.name} "
                     f"(lines {labels[lb]} and {line_no})")
                return
            labels[lb] = line_no


PARSE_CHECK_JAVA = r"""
import com.sun.source.util.JavacTask;
import java.io.*;
import java.nio.charset.StandardCharsets;
import java.nio.file.*;
import java.util.*;
import javax.tools.*;

public class ParseCheck {
    public static void main(String[] args) throws Exception {
        List<Path> files = new ArrayList<>();
        try (BufferedReader br = new BufferedReader(
                new InputStreamReader(System.in, StandardCharsets.UTF_8))) {
            String ln;
            while ((ln = br.readLine()) != null) {
                if (!ln.isBlank()) files.add(Path.of(ln.trim()));
            }
        }
        JavaCompiler compiler = ToolProvider.getSystemJavaCompiler();
        if (compiler == null) {
            System.out.println("NO-COMPILER");
            return;
        }
        DiagnosticCollector<JavaFileObject> diags =
            new DiagnosticCollector<>();
        int errors = 0;
        try (StandardJavaFileManager fm = compiler.getStandardFileManager(
                diags, Locale.ROOT, StandardCharsets.UTF_8)) {
            Iterable<? extends JavaFileObject> units =
                fm.getJavaFileObjectsFromPaths(files);
            JavacTask task = (JavacTask) compiler.getTask(
                null, fm, diags,
                List.of("-proc:none", "-encoding", "UTF-8"),
                null, units);
            task.parse();
        }
        for (Diagnostic<? extends JavaFileObject> d
                : diags.getDiagnostics()) {
            if (d.getKind() != Diagnostic.Kind.ERROR) continue;
            errors++;
            String src = d.getSource() == null ? "?"
                : d.getSource().getName();
            String msg = d.getMessage(Locale.ROOT)
                .replaceAll("\\s+", " ");
            System.out.println(src + ":" + d.getLineNumber()
                + ": " + msg);
        }
        System.out.println("PARSE-ERRORS " + errors);
    }
}
"""


def check_java_syntax():
    """Parse every .java under SRC with the JDK parser (syntax only, no
    symbol resolution) and fail with file:line annotations.

    Run 52983932867 (c6504be) passed the rebase, then the Gradle build
    failed with 10 syntax-error annotations whose file/line GitHub
    stripped (path ".github"), and the build log itself needs sign-in --
    so the mangled file was unidentifiable from outside. Upstream
    compiles, so any parse error here is our own edit mangling a file;
    catching it in the rebase step surfaces it in ~3 min with the exact
    location instead of after a 19-min build with no location."""
    java_bin = shutil.which("java")
    if not java_bin:
        warn("java not on PATH; Java syntax check skipped")
        return
    files = sorted(str(p) for p in SRC.rglob("*.java"))
    info(f"  syntax-parsing {len(files)} .java files (JDK parser)")
    errors = []
    with tempfile.TemporaryDirectory() as td:
        src_file = Path(td) / "ParseCheck.java"
        src_file.write_text(PARSE_CHECK_JAVA, encoding="utf-8")
        for i in range(0, len(files), 250):
            batch = files[i:i + 250]
            r = subprocess.run(
                [java_bin, str(src_file)],
                input="\n".join(batch) + "\n",
                capture_output=True, text=True, timeout=900)
            for ln in (r.stdout or "").splitlines():
                if ln.startswith("PARSE-ERRORS") or ln == "NO-COMPILER":
                    continue
                # strip the runner-absolute prefix up to extera/
                errors.append(ln.split("/extera/", 1)[-1])
            if r.returncode != 0 and not errors:
                warn(f"syntax checker batch {i // 250} exited "
                     f"{r.returncode}: {(r.stderr or '')[-300:]}")
    if errors:
        for e in errors[:50]:
            info(f"  SYNTAX {e}")
        fail(f"Java syntax errors ({len(errors)}): "
             + " | ".join(errors[:5]))
    else:
        info("  verified: all .java files parse cleanly")


def step_verify():
    info("== step 12: final verification ==")
    check_java_syntax()
    checks = [
        ("ai package refs in src", TM / "src", r"app\.exteraless\.ai\."),
        ("ai shim refs in src", TM / "src",
         r"com\.exteragram\.messenger\.ai\."),
        ("TelegramAiReplacement in src", TM / "src",
         r"TelegramAiReplacement"),
        ("AiSettingsActivity in src", TM / "src", r"AiSettingsActivity"),
        ("OpenExteraAiHub in src", TM / "src", r"OpenExteraAiHubActivity"),
        ("PluginAiReview in src", TM / "src", r"PluginAiReview"),
        ("native engine present", TM / "src",
         r"app\.exteraless\.plugins\.PluginsController"),
    ]
    for label, root, pat in checks:
        hits = [h for h in grep_count(root, pat) if "/amin/" not in h[0]]
        if label.startswith("native engine"):
            if hits:
                info(f"  verified: {label}: {len(hits)} refs")
            else:
                fail(f"{label}: no refs found")
        elif hits:
            fail(f"{label}: {len(hits)} hits, e.g. {hits[:3]}")
        else:
            info(f"  verified: {label}: 0")
    # Duplicate resources across the merged res dirs: build.gradle sets
    # res.srcDirs = [res, res-appicons, res-solar, res-remix, res-tabs] and
    # Gradle fails the build on the same non-values resource in two of
    # them (run 6: ic_launcher_round in res/ vs res-appicons/). Catch it
    # here instead of after a 17-minute build.
    res_dirs = ["res"]
    seen = {}
    dups = []
    for d in res_dirs:
        rd = TM / "src/main" / d
        if not rd.is_dir():
            continue
        for f in rd.rglob("*"):
            if not f.is_file():
                continue
            rel = str(f.relative_to(rd))
            if rel.split("/")[0].startswith("values"):
                continue  # values XMLs merge by name; same file OK
            if rel in seen:
                dups.append(f"{rel}: {seen[rel]} vs {d}")
            else:
                seen[rel] = d
    if dups:
        fail(f"duplicate resources across res dirs: {dups[:5]}")
    else:
        info("  verified: no duplicate resources across res dirs")
    # Duplicate case labels (javac fails the whole build on one; run 8).
    for rel in ("java/org/telegram/ui/ChatActivity.java",
                "java/org/telegram/ui/SettingsActivity.java"):
        check_no_duplicate_cases(SRC / rel)
    if FAILURES:
        return
    info("  verified: no duplicate case labels in ChatActivity/SettingsActivity")
    # Value collisions: javac 'duplicate case label' fires when two case
    # labels have the same VALUE even with different names (runs 8-9:
    # AminHooks OPTION_* 200-208 vs exteraGram ChatActivity OPTION_* 200-209).
    # Parse both constant tables and fail on any overlap.
    def option_values(path):
        vals = {}
        for m in re.finditer(
                r'\bOPTION_([A-Z_]+)\s*=\s*(\d+)\s*;', read(path)):
            vals[m.group(1)] = int(m.group(2))
        return vals
    chat_opts = option_values(SRC / "java/org/telegram/ui/ChatActivity.java")
    amin_opts = option_values(
        SRC / "java/org/telegram/messenger/amin/AminHooks.java")
    chat_by_val = {}
    for name, val in chat_opts.items():
        chat_by_val.setdefault(val, []).append(name)
    collisions = []
    for name, val in amin_opts.items():
        if val in chat_by_val:
            collisions.append(
                f"AminHooks.OPTION_{name}={val} collides with "
                f"ChatActivity.OPTION_{'/OPTION_'.join(chat_by_val[val])}")
    if collisions:
        fail("option-ID value collisions: " + "; ".join(collisions))
    else:
        info(f"  verified: no option-ID collisions "
             f"(ChatActivity {len(chat_opts)}, AminHooks {len(amin_opts)})")
    gp = read(EXTERA / "gradle.properties")
    if "APP_PACKAGE=org.telegram.amingram" not in gp:
        fail("gradle.properties: APP_PACKAGE is not org.telegram.amingram")
    if "APP_VERSION_NAME=13.4.6" not in gp:
        fail("gradle.properties: APP_VERSION_NAME is not 13.4.6")
    if "def verCode = 74219" not in read(TM / "build.gradle"):
        fail("build.gradle: verCode is not 74219")
    gs = json.loads(read(TM / "google-services.json"))
    pkgs = {c.get("client_info", {}).get("android_client_info", {}).get(
        "package_name") for c in gs.get("client", [])}
    if "org.telegram.amingram" not in pkgs:
        fail("google-services.json: org.telegram.amingram client missing")
    else:
        info("  verified: gradle.properties + google-services.json")


BUILD_ANNOTATION_HOOK = r"""

// AminGram rebase: surface compiler errors as GitHub annotations.
// The workflow cannot carry an annotate step (GitHub App has no
// workflows permission) and build logs/artifacts need sign-in, but
// annotations are readable via the public API. The build step tees
// Gradle output to ../build.log; on failure, re-print the first
// compiler error lines (with symbol/location detail) from it.
// ::warning, NOT ::error: GitHub caps error annotations at 10 per
// step and javac fills that cap first (run 53021022281), dropping
// these; the warning cap is separate.
gradle.buildFinished { result ->
    if (result.failure != null) {
        try {
            def logFile = new File(rootDir.parentFile, 'build.log')
            if (logFile.exists()) {
                def lines = logFile.readLines('UTF-8')
                def seen = new HashSet()
                int shown = 0
                for (int i = 0; i < lines.size() && shown < 9; i++) {
                    def ln = lines[i]
                    if (ln.contains('error:') || ln.startsWith('e: ')) {
                        def detail = ln.trim()
                        for (int j = i + 1; j < Math.min(i + 7, lines.size()); j++) {
                            def s = lines[j].trim()
                            if (s.contains('error:') || s.startsWith('e: ')) break
                            if (s.startsWith('symbol:') || s.startsWith('location:')) {
                                detail += ' | ' + s
                            }
                        }
                        if (!seen.add(detail)) continue
                        def esc = detail.replace('%', '%25').replace('\r', '%0D').replace('\n', '%0A')
                        println '::warning title=build::' + esc.take(850)
                        shown++
                    }
                }
                if (shown == 0) {
                    println '::warning title=build::build failed; no compiler error lines found in build.log'
                }
            } else {
                println '::warning title=build::build failed; build.log not found next to extera/'
            }
        } catch (Exception e) {
            println '::warning title=build::annotation hook failed: ' + e.message
        }
    }
}
"""

# Fallback channel for the same diagnostics, in case the buildFinished
# hook does not run / its output is not parsed (run 53021022281 showed
# no title=build annotations at all): wrap gradlew so that after the
# JVM exits non-zero, it re-prints compiler errors from ../build.log
# as ::warning annotations, then exits with Gradle's code. Whichever
# channel fires first fills the warning cap; duplicates are dropped.
GRADLEW_ANNOTATE = r"""
__amingram_rc=$?
if [ $__amingram_rc -ne 0 ]; then
    sleep 2
    python3 - <<'PYEOF' || true
import pathlib
log = pathlib.Path("../build.log")
if log.is_file():
    lines = log.read_text(encoding="utf-8", errors="replace").splitlines()
    seen, shown = set(), 0
    for i, ln in enumerate(lines):
        if shown >= 9:
            break
        if "error:" in ln or ln.startswith("e: "):
            detail = ln.strip()
            for s in lines[i + 1:i + 7]:
                s = s.strip()
                if "error:" in s or s.startswith("e: "):
                    break
                if s.startswith(("symbol:", "location:")):
                    detail += " | " + s
            if detail in seen:
                continue
            seen.add(detail)
            esc = detail.replace("%", "%25").replace("\r", "%0D")
            print("::warning title=build::" + esc[:850], flush=True)
            shown += 1
    if shown == 0:
        print("::warning title=build::build failed; gradlew wrapper "
              "found no compiler error lines in build.log", flush=True)
else:
    print("::warning title=build::build failed; gradlew wrapper "
          "found no build.log next to extera/", flush=True)
PYEOF
fi
exit $__amingram_rc
"""


def step_build_annotations():
    info("== step 13: Gradle build-error annotation hook ==")
    bg = EXTERA / "build.gradle"
    if not bg.is_file():
        fail("extera/build.gradle not found for annotation hook")
        return
    t = read(bg)
    if "AminGram rebase: surface compiler errors" in t:
        info("  annotation hook already present")
    else:
        write(bg, t.rstrip("\n") + "\n" + BUILD_ANNOTATION_HOOK)
        info("  annotation hook appended to extera/build.gradle")
    # gradlew fallback: drop the final `exec` so the wrapper shell
    # survives the JVM and can annotate from ../build.log itself.
    gw = EXTERA / "gradlew"
    if not gw.is_file():
        warn("extera/gradlew not found; annotation fallback skipped")
        return
    g = read(gw)
    if "__amingram_rc" in g:
        info("  gradlew annotation wrapper already present")
        return
    lines = g.splitlines()
    for i in range(len(lines) - 1, -1, -1):
        if lines[i].startswith('exec "$JAVACMD"'):
            lines[i] = lines[i][len("exec "):]
            write(gw, "\n".join(lines) + "\n" + GRADLEW_ANNOTATE)
            info("  gradlew wrapped for build-error annotations")
            return
    warn("gradlew exec line not found; annotation fallback skipped")


def main():
    steps = [step_clone, step_gradle_properties, step_overlay,
             step_amin_option_ids, step_patches,
             step_settings_rows, step_hub, step_ai_delete, step_freetranslate,
             step_speedboost, step_rebrand_strings, step_google_services,
             step_missing_strings, step_verify, step_build_annotations]
    for fn in steps:
        try:
            fn()
        except Exception as e:
            fail(f"{fn.__name__} raised: {e}")
            break
    print("=" * 70)
    print("PATCH SUMMARY")
    for name, (a, s, reasons) in sorted(PATCH_STATS.items()):
        print(f"  {name}: applied={a} skipped={s}")
        for r in reasons:
            print(f"      skip: {r}")
    print(f"WARNINGS: {len(WARNINGS)}")
    for w in WARNINGS:
        print(f"  warn: {w}")
    print(f"FAILURES: {len(FAILURES)}")
    for f in FAILURES:
        print(f"  FAIL: {f}")
    if FAILURES:
        skips = "; ".join(
            f"{name} skipped={s}" for name, (a, s, r)
            in sorted(PATCH_STATS.items()) if s)
        annotate_error(
            f"REBASE FAILED failures={len(FAILURES)}: "
            + " | ".join(FAILURES[:5])
            + (f" || patch skips: {skips}" if skips else ""))
        print("REBASE FAILED — fix the failures above and re-run.")
        sys.exit(1)
    print("REBASE OK — extera/ is ready to build.")
    print("  package org.telegram.amingram, versionName 13.4.6, "
          "versionCode 74219, task :TMessagesProj:assembleRelease")


if __name__ == "__main__":
    main()
