"""
Toolkit Recon Agent: researches whether an app can become an agent toolkit.

Pipeline (each stage reads/writes JSON in ./data so a human can inspect & intervene):

  draft    -> data/pass1_draft.json         (LLM knowledge pass: fast, unverified claims)
  crawl    -> data/cache/<id>/*.txt         (fetch docs page + follow auth/pricing/MCP links,
                                             probe llms.txt, probe Composio toolkit page)
  signals  -> data/signals.json             (regex evidence extraction with quoted snippets)
  verify   -> data/verify_report.json       (claim-vs-evidence diff: supported / contradicted /
                                             no_evidence, plus a human review queue)
  finalize -> data/final.json               (pass1 + data/corrections.json, every change cites evidence)
  score    -> data/accuracy.json            (pass1 vs final against hand-checked gold sample)
  build    -> site/index.html               (the case-study page, data embedded)

Run:  python agent/research.py all       (or any single stage name)
Stdlib only. Optional: set ANTHROPIC_API_KEY to enable `llm-extract` (see llm.py).
"""
from __future__ import annotations

import concurrent.futures as cf
import hashlib
import html
import json
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
CACHE = DATA / "cache"
UA = "Mozilla/5.0 (toolkit-recon-agent; research script)"

# ---------------------------------------------------------------- utilities

def load(name):
    return json.loads((DATA / name).read_text(encoding="utf-8"))


def save(name, obj):
    (DATA / name).write_text(json.dumps(obj, indent=2, ensure_ascii=False), encoding="utf-8")


def fetch(url: str, timeout=20, max_bytes=3_000_000):
    """GET a URL; returns dict(status, final_url, text, error)."""
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "text/html,text/plain,*/*"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read(max_bytes)
            charset = r.headers.get_content_charset() or "utf-8"
            return {"status": r.status, "final_url": r.geturl(), "text": raw.decode(charset, "replace"), "error": None}
    except urllib.error.HTTPError as e:
        return {"status": e.code, "final_url": url, "text": "", "error": f"HTTP {e.code}"}
    except Exception as e:  # timeouts, TLS, DNS
        return {"status": 0, "final_url": url, "text": "", "error": type(e).__name__ + ": " + str(e)[:120]}


TAG_RE = re.compile(r"<(script|style|noscript|svg)[^>]*>.*?</\1>", re.S | re.I)


def html_to_text(s: str) -> str:
    s = TAG_RE.sub(" ", s)
    s = re.sub(r"<[^>]+>", " ", s)
    s = html.unescape(s)
    return re.sub(r"\s+", " ", s).strip()


LINK_RE = re.compile(r'href="([^"#]+)"', re.I)
# Words that make a link worth following: this is the "discovery" behaviour of the agent.
FOLLOW_HINTS = re.compile(r"(auth|oauth|api[-_]?key|token|credential|getting[-_]?started|quickstart|pricing|plans|mcp|rate[-_]?limit|partner|access)", re.I)


def discover_links(base_url: str, page_html: str, limit=4):
    host = urllib.parse.urlparse(base_url).netloc
    out, seen = [], set()
    for href in LINK_RE.findall(page_html):
        u = urllib.parse.urljoin(base_url, href)
        p = urllib.parse.urlparse(u)
        if p.scheme not in ("http", "https") or p.netloc != host:
            continue
        key = p.path.rstrip("/")
        if key in seen or not FOLLOW_HINTS.search(p.path):
            continue
        seen.add(key)
        out.append(u)
        if len(out) >= limit:
            break
    return out

# ---------------------------------------------------------------- stage: crawl

def crawl_app(app):
    d = CACHE / str(app["id"])
    d.mkdir(parents=True, exist_ok=True)
    pages = []
    main = fetch(app["docs_url"])
    pages.append({"url": app["docs_url"], "status": main["status"], "final_url": main["final_url"], "error": main["error"], "kind": "docs"})
    texts = [html_to_text(main["text"])] if main["text"] else []
    for u in discover_links(main["final_url"], main["text"]) if main["text"] else []:
        r = fetch(u)
        pages.append({"url": u, "status": r["status"], "final_url": r["final_url"], "error": r["error"], "kind": "followed"})
        if r["text"]:
            texts.append(html_to_text(r["text"]))
    # llms.txt probe on the docs host: is the documentation "agent-ready"?
    host = urllib.parse.urlparse(main["final_url"] or app["docs_url"]).netloc
    llms = fetch(f"https://{host}/llms.txt", max_bytes=400_000)
    llms_ok = llms["status"] == 200 and "<html" not in llms["text"][:500].lower() and len(llms["text"]) > 200
    if llms_ok:
        texts.append(llms["text"])
    # Composio coverage probe
    cp = fetch(f"https://composio.dev/toolkits/{app['slug']}", max_bytes=2000)
    text = "\n\n".join(texts)
    (d / "corpus.txt").write_text(text, encoding="utf-8")
    return {
        "id": app["id"], "name": app["name"], "pages": pages,
        "docs_status": main["status"], "corpus_chars": len(text),
        "corpus_sha": hashlib.sha256(text.encode()).hexdigest()[:12],
        "llms_txt": llms_ok, "llms_url": f"https://{host}/llms.txt" if llms_ok else None,
        "composio_toolkit": cp["status"] == 200, "composio_url": f"https://composio.dev/toolkits/{app['slug']}",
    }


def stage_crawl():
    apps = load("pass1_draft.json")
    t0 = time.time()
    with cf.ThreadPoolExecutor(max_workers=12) as ex:
        res = list(ex.map(crawl_app, apps))
    res.sort(key=lambda r: r["id"])
    save("crawl.json", res)
    ok = sum(1 for r in res if r["docs_status"] == 200)
    print(f"crawl: {ok}/{len(res)} docs pages 200, {sum(r['llms_txt'] for r in res)} llms.txt, "
          f"{sum(r['composio_toolkit'] for r in res)} Composio toolkits, {time.time()-t0:.0f}s")

# ---------------------------------------------------------------- stage: signals

SIGNALS = {
    # auth
    "auth:OAuth2": r"\boauth\s?2(\.0)?\b|authorization[_ ]code|client[_ ]credentials|\boauth\b",
    "auth:API key": r"\bapi[-_ ]?keys?\b|x-api-key|apikey",
    "auth:Basic": r"\bbasic auth(entication)?\b|authorization:\s*basic",
    "auth:Token": r"\b(access|personal access|bearer|api|bot|private app) tokens?\b|authorization:\s*bearer",
    "auth:JWT": r"\bjwt\b|json web token|key[- ]pair",
    "auth:HMAC": r"\bhmac\b|signature",
    # access / gating
    "gate:contact_sales": r"contact (our )?sales|talk to (sales|an expert)|request a demo|book a demo",
    "gate:enterprise": r"enterprise (plan|customers?|only|tier)|available on (the )?enterprise",
    "gate:partner": r"partner (program|portal|application)|become a partner|technology partner",
    "gate:approval": r"app review|request access|apply for access|approval|waitlist|application (process|form)|developer token",
    "gate:paid_plan": r"(paid|business|pro|premium) plans?|requires? a (paid|subscription)|add-on",
    "open:free": r"free (plan|tier|account|developer|sandbox|forever)|sign up for free|no credit card",
    "open:trial": r"free trial|\btrial\b|test mode|sandbox",
    # surface
    "api:REST": r"\brest(ful)? api\b|\bendpoints?\b|\bGET /|\bPOST /",
    "api:GraphQL": r"\bgraphql\b",
    "api:OpenAPI": r"openapi|swagger",
    "mcp": r"\bmcp\b|model context protocol",
}
SIG_RE = {k: re.compile(v, re.I) for k, v in SIGNALS.items()}


def snippets(text, rx, n=2, w=90):
    out = []
    for m in rx.finditer(text):
        s = text[max(0, m.start() - w): m.end() + w].replace("\n", " ")
        out.append("…" + s.strip() + "…")
        if len(out) >= n:
            break
    return out


def stage_signals():
    crawl = {c["id"]: c for c in load("crawl.json")}
    out = []
    for app in load("pass1_draft.json"):
        p = CACHE / str(app["id"]) / "corpus.txt"
        text = p.read_text(encoding="utf-8") if p.exists() else ""
        hits = {}
        for k, rx in SIG_RE.items():
            c = len(rx.findall(text))
            if c:
                hits[k] = {"count": c, "snippets": snippets(text, rx)}
        out.append({"id": app["id"], "name": app["name"], "corpus_chars": len(text),
                    "thin": len(text) < 1500, "hits": hits, **{k: crawl[app["id"]][k] for k in ("llms_txt", "composio_toolkit", "docs_status")}})
    save("signals.json", out)
    print(f"signals: {sum(1 for o in out if o['thin'])} apps with thin/JS-only corpus (need human or browser)")

def stage_build():
    import build_site
    build_site.build(ROOT)


def _stages():
    import stages_verify as sv
    return {"crawl": stage_crawl, "signals": stage_signals, "verify": sv.stage_verify,
            "finalize": sv.stage_finalize, "score": sv.stage_score, "build": stage_build}


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).parent))
    sys.modules.setdefault("research", sys.modules[__name__])
    stages = _stages()
    arg = sys.argv[1] if len(sys.argv) > 1 else "all"
    for name in (stages if arg == "all" else [arg]):
        stages[name]()
