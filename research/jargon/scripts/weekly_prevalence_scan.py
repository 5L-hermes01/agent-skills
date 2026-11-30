#!/usr/bin/env python3
"""Weekly jargon prevalence scan over cached digests.

Usage: python3 weekly_prevalence_scan.py [--days 14] [--end YYYY-MM-DD] [--write]

Reads formatted-digest.txt AND tweets-raw.txt per source-day (xdigest mostly
has only the raw feed). Ranks registry terms by source-day prevalence, computes
w1/w2 trend on xdigest (the only source with full daily coverage), reports
unregistered ALLCAPS candidates, and with --write updates last_seen/seen_in
atomically.
"""
import argparse, json, os, re, shutil, tempfile
from collections import defaultdict
from datetime import date, timedelta

REG = "/opt/data/references/jargon-registry.json"
CACHE = "/opt/data/cache"
SOURCES = ["hn-brief", "xdigest", "arxiv", "ai-news"]
# Product/vendor/role names the pipeline deliberately does not register.
SKIP_NAMES = {"NVIDIA", "AMD", "ASML", "CEO", "MIT", "AI", "API", "URL", "ISO",
              "WSJ", "NYT", "SAP", "RTX", "CPU", "GPU", "THE", "NEWS", "NOTE",
              "INFO", "BREAKING", "MATCH", "AGENTS", "MODEL", "POWER", "SAFETY",
              "REAL", "TIRED", "VERY", "STEM", "DNI", "NVL", "HDR"}


def matcher(term):
    """Case-sensitive for acronyms; allows a leading hyphen for tokens like A3B."""
    esc = re.escape(term)
    flags = 0 if any(c.isupper() for c in term) else re.IGNORECASE
    lb = r"(?<![A-Za-z0-9])" if term[:1].isupper() else r"(?<![A-Za-z0-9\-])"
    return re.compile(lb + esc + r"(?![A-Za-z0-9])", flags)


def corpus(src, days):
    out = {}
    for d in days:
        base = os.path.join(CACHE, src, d.strftime("%Y"), d.strftime("%m"), d.strftime("%d"))
        txt = ""
        for fn in ("tweets-raw.txt", "formatted-digest.txt"):
            p = os.path.join(base, fn)
            if os.path.isfile(p):
                txt += open(p, encoding="utf-8", errors="replace").read() + "\n"
        if txt:
            out[d] = txt
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=14)
    ap.add_argument("--end", default=date.today().isoformat())
    ap.add_argument("--write", action="store_true")
    a = ap.parse_args()

    end = date.fromisoformat(a.end)
    start = end - timedelta(days=a.days - 1)
    days = [start + timedelta(i) for i in range(a.days)]
    w1_end = end - timedelta(days=a.days // 2)

    raw = json.load(open(REG))
    terms = raw["terms"]

    C = {}
    for s in SOURCES:
        for d, t in corpus(s, days).items():
            C[(s, d)] = t

    print(f"window {start} -> {end} | source-days with cache: {len(C)}/{len(SOURCES)*a.days}")
    for s in SOURCES:
        have = sorted(d.day for (src, d) in C if src == s)
        print(f"  {s:9s} {len(have):2d}/{a.days} days: {','.join(map(str, have)) or 'NONE'}")

    docdays = defaultdict(set)
    occ = defaultdict(int)
    xd = defaultdict(lambda: [0, 0])
    for (s, d), t in C.items():
        for term in terms:
            if len(term) < 2:
                continue
            n = len(matcher(term).findall(t))
            if n:
                docdays[term].add((s, d))
                occ[term] += n
                if s == "xdigest":
                    xd[term][0 if d <= w1_end else 1] += 1

    print("\nNON-SATURATED TERMS BY SOURCE-DAY PREVALENCE")
    print(f"{'term':24s} days  occ   xd_w1 xd_w2 trend")
    rows = [(t, len(v)) for t, v in docdays.items() if not terms[t].get("saturated")]
    for t, n in sorted(rows, key=lambda r: -r[1])[:25]:
        x1, x2 = xd[t]
        tr = "UP" if x2 > x1 else ("DOWN" if x2 < x1 else "FLAT")
        print(f"{t:24s} {n:4d} {occ[t]:5d}  {x1:4d} {x2:5d} {tr}")

    print("\nSATURATED (tracked, never displayed)")
    for t, n in sorted(((t, len(v)) for t, v in docdays.items() if terms[t].get("saturated")),
                       key=lambda r: -r[1])[:10]:
        print(f"{t:24s} {n:4d} days")

    # unregistered ALLCAPS candidates
    known = {k.upper() for k in terms}
    unk = defaultdict(set)
    for (s, d), t in C.items():
        for cand in set(re.findall(r"\b[A-Z][A-Z0-9][A-Z0-9\-]{1,6}\b", t)):
            key = cand.rstrip("-")
            if key.upper() not in known and key.upper() not in SKIP_NAMES:
                unk[key].add((s, d))
    print("\nUNREGISTERED CANDIDATES")
    for k, v in sorted(unk.items(), key=lambda kv: -len(kv[1]))[:20]:
        print(f"  {k:12s} {len(v):2d} days  {','.join(sorted({s for s, _ in v}))}")

    if a.write:
        bumped = 0
        for term, dd in docdays.items():
            e = terms[term]
            seen = set(e.get("seen_in", []))
            for s, d in dd:
                tag = f"{s}:{d.isoformat()}"
                if tag not in seen:
                    e.setdefault("seen_in", []).append(tag)
                    bumped += 1
            latest = max(d for _, d in dd).isoformat()
            if not e.get("last_seen") or latest > e["last_seen"]:
                e["last_seen"] = latest
        raw["last_updated"] = end.isoformat()
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(REG), prefix=".jargon-", suffix=".json")
        with os.fdopen(fd, "w") as f:
            json.dump(raw, f, indent=2, ensure_ascii=False)
        json.load(open(tmp))                      # validate before swap
        shutil.copy2(REG, REG + f".bak-{end.isoformat()}")
        os.replace(tmp, REG)
        print(f"\nregistry updated: {bumped} seen_in entries added, {len(terms)} terms total")


if __name__ == "__main__":
    main()
