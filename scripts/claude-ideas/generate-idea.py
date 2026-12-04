#!/usr/bin/env python3
"""generate-idea.py - ask one Claude account for ONE high-quality SOFTWARE idea.

Usage: generate-idea.py --account N [--track auto|cv|business] [--out FILE] [--dry-run]

Called by idea-job.py (which session-warmer.sh launches in place of a plain
"hi" ping). Credentials are owned by the CLI (claude_creds.py); this only
runs `claude -p` with CLAUDE_CONFIG_DIR set, web tools only.

Output routing
  accepted  -> project-ideas.jsonl (or --out) + full copy in ideas-archive/
  rejected  -> rejected-ideas.jsonl (no_idea, score < 7.5, hardware, duplicate,
               dead evidence, malformed). Rejects still teach the dedupe list.

Exit codes (idea-job.py relies on these)
   0  accepted idea written
   3  Claude ran, but nothing passed the gates (rejected record written)
   1  Claude was reached, but the run failed (timeout, tool budget, bad output)
  10  failed BEFORE Claude was launched (script/config error)  -> caller sends plain "hi"
  11  Claude launched but never got a request through (login/auth error) -> caller sends plain "hi"
  12  another idea run for this account is already in progress
"""
import argparse, fcntl, glob, json, os, random, re, subprocess, sys, threading, time
import urllib.request, urllib.error
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import claude_creds as cc

BASE = "/opt/claude-ideas"
PROFILE = os.path.join(BASE, "profile.md")
TEMPLATE = os.path.join(HERE, "idea-prompt.md")
SEEDS = os.path.join(HERE, "seeds.json")
IDEAS_FILE = os.path.join(BASE, "project-ideas.jsonl")
REJECTED_FILE = os.path.join(BASE, "rejected-ideas.jsonl")
ARCHIVE_DIR = os.path.join(BASE, "ideas-archive")
STATE_FILE = os.path.join(BASE, "idea-state.json")
HOME = os.environ.get("CLAUDE_HOME") or os.environ.get("HOME", "/home/luis")
VERSION = "v3-2026-12-04"
SCORE_GATE = 7.5
REACHABLE = set(range(200, 400)) | {401, 403, 405, 429, 999}

LAUNCHED = False
EX_OK, EX_FAIL, EX_GATE, EX_PREFLIGHT, EX_NO_REQUEST, EX_BUSY = 0, 1, 3, 10, 11, 12

TRACKS = {
    "cv": {
        "block": ("CV / PORTFOLIO PROJECT that would genuinely impress employers or clients. It must (a) solve a real "
                  "problem for a real, reachable kind of user so the builder can cite real usage afterwards, not a toy "
                  "demo; (b) show depth a senior engineer respects (algorithms, real-time, parsing, data pipelines, "
                  "distributed systems, developer tooling); (c) stand apart from the usual portfolio apps (no clone of a "
                  "famous product, no tutorial project); (d) be demoable in 90 seconds on a public URL. Name the kinds of "
                  "roles/companies that would care and why."),
        "axis": "hiring signal (would a hiring manager or client be impressed and remember it)",
        "key": "hiring_signal",
    },
    "business": {
        "block": ("POTENTIAL BUSINESS a solo developer could start and validate cheaply. It must name who pays, how much, "
                  "and how to reach the first 10 paying customers through concrete named channels (communities, directories, "
                  "events, forums, outbound lists); show why incumbents do not serve this customer; and have a "
                  "cheapest-possible validation test doable this week. Prefer niches too small for big players but large "
                  "enough for a profitable solo business."),
        "axis": "willingness to pay and reachability of the first 10 customers",
        "key": "willingness_to_pay",
    },
}

STOP = set("the a an and or of for to in on with by from your you that this is are it as at be into their its who "
           "tool app platform software based using use help helps built".split())
HARDWARE_RE = re.compile(r"\b(esp32|esp8266|arduino|raspberry pi|microcontroller|firmware|iot|internet of things|e-?paper|"
                         r"sensors?|beacon|wearables?|3d[- ]print\w*|pcb|smart[- ]?home device|hardware)\b", re.I)


# ---------- helpers -------------------------------------------------------
def tokens(s):
    return {w for w in re.findall(r"[a-z0-9]+", (s or "").lower()) if len(w) > 2 and w not in STOP}


def slug(s):
    return re.sub(r"[^a-z0-9]+", "-", (s or "").lower()).strip("-")[:60] or "idea"


def jaccard(a, b):
    return (len(a & b) / len(a | b)) if a and b else 0.0


def read_jsonl(path):
    out = []
    try:
        for line in open(path):
            line = line.strip()
            if line:
                try:
                    out.append(json.loads(line))
                except Exception:
                    pass
    except FileNotFoundError:
        pass
    return out


def known_ideas():
    """(name, tagline) for everything already accepted, rejected, sampled, graveyarded or listed as seen."""
    items = []
    for p in [IDEAS_FILE, REJECTED_FILE, os.path.join(BASE, "graveyard.jsonl")] + sorted(glob.glob(os.path.join(BASE, "samples-*.jsonl"))):
        for d in read_jsonl(p):
            n = (d.get("name") or "").strip()
            if n:
                items.append((n, (d.get("tagline") or "").strip()))
    try:
        for l in open(os.path.join(BASE, "seen-ideas.txt")):
            l = l.strip().lstrip("-").strip()
            if l:
                n, _, t = l.partition(":")
                items.append((n.strip(), t.strip()))
    except FileNotFoundError:
        pass
    return items


def killed_list(limit=60):
    out = []
    for d in read_jsonl(REJECTED_FILE)[-40:]:
        for k in (d.get("killed_candidates") or []):
            if isinstance(k, dict) and k.get("name"):
                out.append(f"- {k['name']} (researched earlier, killed: {str(k.get('killed_by',''))[:60]})")
    return out[-limit:]


def seen_text():
    lines, seen = [], set()
    for n, t in known_ideas():
        k = re.sub(r"[^a-z0-9]+", "", n.lower())
        if k and k not in seen:
            seen.add(k)
            lines.append(f"- {n}" + (f": {t}" if t else ""))
    lines = lines[-150:] + killed_list()
    return "\n".join(lines) or "(none yet)"


def duplicate_of(idea):
    nt, tt, sl = tokens(idea.get("name")), tokens(idea.get("tagline")), slug(idea.get("name"))
    for n, t in known_ideas():
        if slug(n) == sl or jaccard(nt, tokens(n)) >= 0.6:
            return n
        if t and tt and jaccard(tt, tokens(t)) >= 0.55:
            return n
    return None


def atomic_state(mutator):
    """Locked read-modify-write of idea-state.json."""
    os.makedirs(cc.LOCK_DIR, exist_ok=True)
    with open(os.path.join(cc.LOCK_DIR, "idea-state.lock"), "a") as lf:
        fcntl.flock(lf, fcntl.LOCK_EX)
        try:
            st = json.load(open(STATE_FILE))
        except Exception:
            st = {}
        result = mutator(st)
        tmp = STATE_FILE + ".tmp"
        with open(tmp, "w") as f:
            json.dump(st, f)
        os.replace(tmp, STATE_FILE)
        try:
            os.chmod(STATE_FILE, 0o664)
        except OSError:
            pass
        return result


def pick_seed(track_arg, persist=True):
    seeds = json.load(open(SEEDS))

    def mut(st):
        track = track_arg
        if track == "auto":
            track = "business" if st.get("last_track") == "cv" else "cv"
        rd = st.get("recent_domains", [])
        ra = st.get("recent_angles", [])
        dom = random.choice([d for d in seeds["domains"] if d not in rd[-18:]] or seeds["domains"])
        ang = random.choice([x for x in seeds["angles"] if x not in ra[-4:]] or seeds["angles"])
        if persist:
            st["last_track"] = track
            st["recent_domains"] = (rd + [dom])[-30:]
            st["recent_angles"] = (ra + [ang])[-10:]
        return track, dom, ang

    if persist:
        return atomic_state(mut)
    try:
        st = json.load(open(STATE_FILE))
    except Exception:
        st = {}
    return mut(st)


def build_prompt(track, domain, angle):
    t = TRACKS[track]
    tpl = open(TEMPLATE).read()
    prof = open(PROFILE).read()
    return (tpl.replace("{{PROFILE}}", prof)
               .replace("{{SEEN}}", seen_text())
               .replace("{{TRACK_BLOCK}}", t["block"])
               .replace("{{TRACK_SCORE_AXIS}}", t["axis"])
               .replace("{{TRACK_SCORE_KEY}}", t["key"])
               .replace("{{DOMAIN}}", domain)
               .replace("{{ANGLE}}", angle)
               .replace("{{TRACK}}", track)
               .replace("{{TODAY}}", datetime.now().strftime("%A %Y-%m-%d")))


def extract_json(text):
    text = text.strip()
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text)
    i, j = text.find("{"), text.rfind("}")
    if i < 0 or j <= i:
        raise ValueError("no JSON object in output")
    return json.loads(text[i:j + 1])


def check_url(url):
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (compatible; idea-check)"})
        with urllib.request.urlopen(req, timeout=12) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code
    except Exception:
        return 0


def append_jsonl(path, rec):
    with open(path, "a") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    try:
        os.chmod(path, 0o664)
    except OSError:
        pass


def reject(a, track, domain, angle, reason, idea=None, meta=None, extra=None):
    rec = {"generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "account": a.account, "track": track,
           "domain": domain, "angle": angle, "rejected_reason": reason,
           "generator": {"model": a.model, "version": VERSION, **(meta or {})}}
    if idea:
        for k in ("name", "tagline", "problem", "killed_candidates", "reason", "score"):
            if k in idea:
                rec[k] = idea[k]
    if extra:
        rec.update(extra)
    append_jsonl(REJECTED_FILE, rec)
    print(json.dumps({"rejected": True, "reason": reason, "name": (idea or {}).get("name"),
                      "score": ((idea or {}).get("score") or {}).get("total") if isinstance((idea or {}).get("score"), dict) else None,
                      "domain": domain, "meta": meta}))
    return EX_GATE


def gate(idea):
    """Return a rejection reason or None. Also annotates evidence with http_status."""
    for need in ("name", "tagline", "problem", "target_users", "mvp_features", "tech_stack", "build_prompt", "score"):
        if need not in idea:
            return f"malformed: missing {need}"
    try:
        total = float((idea.get("score") or {}).get("total"))
    except Exception:
        return "malformed: no numeric score.total"
    if total < SCORE_GATE:
        return f"score {total} below gate {SCORE_GATE}"
    ts = idea.get("tech_stack") or {}
    blob = " ".join([str(idea.get("name")), str(idea.get("tagline")), str(idea.get("technical_depth")),
                     " ".join(map(str, idea.get("mvp_features") or [])),
                     " ".join(f"{k} {v}" for k, v in ts.items()) if isinstance(ts, dict) else str(ts)])
    if (isinstance(ts, dict) and ts.get("hardware")) or HARDWARE_RE.search(blob):
        return "hardware/IoT content (software only)"
    ev = [e for e in (idea.get("evidence") or []) if isinstance(e, dict) and str(e.get("url", "")).startswith("http")]
    cp = [c for c in (idea.get("competitors") or []) if isinstance(c, dict) and str(c.get("url", "")).startswith("http")]
    for e in ev + cp:
        e["http_status"] = check_url(e["url"])
    good = [e for e in ev if e["http_status"] in REACHABLE]
    if len(good) < 2:
        return f"evidence not verifiable ({len(good)} of {len(ev)} links reachable, need 2)"
    if len(cp) < 2:
        return "fewer than 2 competitors with URLs"
    idea["evidence"] = good  # padding / dead links dropped
    dup = duplicate_of(idea)
    if dup:
        return f"duplicate of known idea: {dup}"
    return None


# ---------- main ----------------------------------------------------------
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--account", required=True, choices=["1", "2", "3"])
    ap.add_argument("--track", default="auto", choices=["auto"] + list(TRACKS))
    ap.add_argument("--out", help="accepted ideas go here instead of project-ideas.jsonl (sample mode: no archive)")
    ap.add_argument("--model", default="sonnet")
    ap.add_argument("--timeout", type=int, default=600)
    ap.add_argument("--effort", default="medium")
    ap.add_argument("--max-tools", type=int, default=16)
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    out_path = a.out or IDEAS_FILE
    sample_mode = bool(a.out) and os.path.abspath(a.out) != IDEAS_FILE

    # ---- pre-flight: anything that throws here means Claude was never contacted
    try:
        os.makedirs(cc.LOCK_DIR, exist_ok=True)
        track, domain, angle = pick_seed(a.track, persist=not a.dry_run)
        prompt = build_prompt(track, domain, angle)
    except Exception as e:
        print(f"pre-flight failure: {type(e).__name__}: {e}", file=sys.stderr)
        return EX_PREFLIGHT
    if a.dry_run:
        print(f"[seed] track={track} domain={domain} angle={angle}\n")
        print(prompt)
        return EX_OK

    lock_fh = open(os.path.join(cc.LOCK_DIR, f"idea-{a.account}.lock"), "a")
    try:
        fcntl.flock(lock_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print("another idea run holds the lock for this account", file=sys.stderr)
        return EX_BUSY

    env = {k: v for k, v in os.environ.items() if k not in cc.SCRUB_ENV}
    env["CLAUDE_CONFIG_DIR"] = cc.config_dir(HOME, a.account)
    env["HOME"] = HOME
    t0 = time.time()
    tools, final, killed = {}, None, None
    saw_assistant = False
    try:
        proc = subprocess.Popen(
            [cc.CLAUDE_BIN, "-p", "--model", a.model, "--effort", a.effort,
             "--output-format", "stream-json", "--verbose", "--no-session-persistence",
             "--allowedTools", "WebSearch,WebFetch",
             "--disallowedTools", "Bash,Edit,Write,Read,Glob,Grep,Task"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            env=env, cwd="/tmp")
    except Exception as e:
        print(f"could not launch claude: {type(e).__name__}", file=sys.stderr)
        return EX_PREFLIGHT

    global LAUNCHED
    LAUNCHED = True

    def watchdog():
        nonlocal killed
        while proc.poll() is None:
            if time.time() - t0 > a.timeout:
                killed = f"wall clock {a.timeout}s"
                proc.kill()
                return
            time.sleep(2)
    threading.Thread(target=watchdog, daemon=True).start()
    try:
        proc.stdin.write(prompt.encode())
        proc.stdin.close()
    except Exception:
        pass
    for raw_line in proc.stdout:
        try:
            ev = json.loads(raw_line)
        except Exception:
            continue
        if ev.get("type") == "assistant":
            msg = ev.get("message", {})
            if not msg.get("isApiErrorMessage") and not ev.get("isApiErrorMessage"):
                saw_assistant = True
            for c in msg.get("content", []):
                if c.get("type") == "tool_use" and c.get("name") != "ToolSearch":
                    tools[c["name"]] = tools.get(c["name"], 0) + 1
                    if sum(tools.values()) > a.max_tools and not killed:
                        killed = f"tool budget exceeded ({sum(tools.values())} calls)"
                        proc.kill()
        elif ev.get("type") == "result":
            final = ev
    proc.wait()
    secs = round(time.time() - t0)

    res_text = str((final or {}).get("result") or "")
    low = res_text.lower()
    authish = any(s in low for s in ("authenticate", "please run /login", "invalid api key", "login expired",
                                      "oauth token", "401", "usage limit reached", "rate limit"))
    if final is None and not saw_assistant:
        print(f"claude exited without any response ({secs}s)", file=sys.stderr)
        return EX_NO_REQUEST
    if final is not None and final.get("is_error") and (not saw_assistant or authish):
        print(f"claude could not complete a request: {res_text[:160]}", file=sys.stderr)
        return EX_NO_REQUEST
    if final is None:
        print(f"no result ({killed or 'claude exited without result'}); tools used: {tools}; {secs}s", file=sys.stderr)
        return EX_FAIL

    meta = {k: final.get(k) for k in ("num_turns", "duration_ms", "total_cost_usd", "is_error")}
    meta["usage"] = final.get("usage")
    meta["tool_calls"] = tools
    meta["wall_seconds"] = secs
    if final.get("is_error"):
        print("claude reported an error:", res_text[:300], file=sys.stderr)
        return EX_FAIL
    try:
        idea = extract_json(res_text)
    except Exception as e:
        print(f"could not parse idea JSON: {e}", file=sys.stderr)
        reject(a, track, domain, angle, "unparseable output", meta=meta, extra={"result_head": res_text[:500]})
        return EX_FAIL

    if idea.get("no_idea"):
        return reject(a, track, domain, angle, "no_idea: " + str(idea.get("reason"))[:300], idea=idea, meta=meta)
    reason = gate(idea)
    if reason:
        return reject(a, track, domain, angle, reason, idea=idea, meta=meta)

    if isinstance(idea.get("tech_stack"), dict):
        idea["tech_stack"] = {k: str(v) for k, v in idea["tech_stack"].items()}
    idea["track"] = track
    idea.setdefault("domain", domain)
    rec = {"generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "account": a.account,
           **idea, "seed": {"domain": domain, "angle": angle},
           "generator": {"model": a.model, "version": VERSION, **meta}}
    append_jsonl(out_path, rec)
    if not sample_mode:
        os.makedirs(ARCHIVE_DIR, exist_ok=True)
        try:
            os.chmod(ARCHIVE_DIR, 0o775)
        except OSError:
            pass
        ap_ = os.path.join(ARCHIVE_DIR, f"{datetime.now().strftime('%Y%m%d-%H%M%S')}-{slug(idea['name'])}.json")
        with open(ap_, "w") as f:
            json.dump({**rec, "raw_result": res_text}, f, ensure_ascii=False, indent=1)
        try:
            os.chmod(ap_, 0o664)
        except OSError:
            pass
    print(json.dumps({"ok": True, "name": idea.get("name"), "track": track, "domain": domain,
                      "score": (idea.get("score") or {}).get("total"), "meta": meta}))
    return EX_OK


if __name__ == "__main__":
    try:
        sys.exit(main())
    except SystemExit:
        raise
    except Exception as e:
        print(f"unexpected failure: {type(e).__name__}: {e}", file=sys.stderr)
        sys.exit(EX_FAIL if LAUNCHED else EX_PREFLIGHT)
