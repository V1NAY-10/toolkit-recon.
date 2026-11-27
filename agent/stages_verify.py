"""Verify / finalize / score stages (imported by research.py)."""
from __future__ import annotations

import re

from research import CACHE, DATA, SIG_RE, load, save

# v1 = naive keyword rules. v2 = context-aware rules, added after triaging v1's false positives:
#   * an MCP mention that is a *docs-search* MCP (GitBook, "docs via MCP") is not a product MCP
#   * an OAuth mention next to "MCP"/"bank"/"institution" is MCP-transport or bank-side OAuth, not API auth
#   * gating words only count when "API" is in the same window (footers say "contact sales" everywhere)
#   * GraphQL next to "SDK"/"library"/"deprecated" is not the public API

CTX_EXCLUDE = {
    "mcp": re.compile(r"docs? (via|through) mcp|gitbook/mcp|documentation through its \[?mcp|developer docs via mcp|search (and|&) read th", re.I),
    "auth:OAuth2": re.compile(r"mcp|institution|bank|authorization_code ‡", re.I),
    "api:GraphQL": re.compile(r"\bsdk\b|library|deprecat|app services", re.I),
}
GATE_KEYS = ("gate:contact_sales", "gate:enterprise", "gate:partner")
API_NEAR = re.compile(r"\bapi\b", re.I)


def corpus(app_id):
    p = CACHE / str(app_id) / "corpus.txt"
    return p.read_text(encoding="utf-8") if p.exists() else ""


def ctx_count(text, key, w=140, require=None):
    n = 0
    for m in SIG_RE[key].finditer(text):
        ctx = text[max(0, m.start() - w): m.end() + w]
        if key in CTX_EXCLUDE and CTX_EXCLUDE[key].search(ctx):
            continue
        if require is not None and not require.search(ctx):
            continue
        n += 1
    return n


def verify_app(app, sig, rules="v2"):
    h = sig["hits"]
    text = corpus(app["id"]) if rules == "v2" else ""
    checks = []

    def add(field, status, detail):
        checks.append({"field": field, "status": status, "detail": detail})

    def cnt(key, require=None):
        if rules == "v1":
            return h.get(key, {}).get("count", 0)
        return ctx_count(text, key, require=require)

    if sig["docs_status"] != 200:
        add("docs_url", "contradicted", f"docs URL returned {sig['docs_status']}")
    if sig["thin"]:
        add("corpus", "no_evidence", f"only {sig['corpus_chars']} chars extracted (JS-rendered or blocked) -> human/browser check")
        return checks
    for a in app["auth"]:
        key = f"auth:{a}"
        if key in SIG_RE:
            c = cnt(key)
            add(f"auth:{a}", "supported" if c else "no_evidence",
                f"{c} mentions" if c else "claimed method not mentioned on crawled pages")
    oc = cnt("auth:OAuth2")
    if "OAuth2" not in app["auth"] and oc >= 5:
        add("auth:OAuth2", "contradicted", f"docs mention OAuth {oc}x but claim omits it")
    gate = {k: cnt(k, API_NEAR if rules == "v2" else None) for k in GATE_KEYS}
    gated = any(v >= (1 if rules == "v1" else 2) for v in gate.values())
    if app["access"] in ("free", "oss") and gated:
        add("access", "contradicted", "claimed self-serve but docs contain gating language: " + ", ".join(k for k, v in gate.items() if v))
    elif app["access"] == "gated" and not gated and ("open:free" in h or "open:trial" in h):
        add("access", "contradicted", "claimed gated but docs show free/trial language and no sales/partner gate")
    else:
        add("access", "supported", "no conflicting gating language")
    gq = cnt("api:GraphQL")
    if "GraphQL" in app["api"]:
        add("api", "supported" if gq else "no_evidence", "GraphQL check")
    elif gq >= 5:
        add("api", "contradicted", f"docs mention GraphQL {gq}x but claim says {app['api']}")
    mc = cnt("mcp")
    if app["mcp"] == "none" and mc:
        add("mcp", "contradicted", f"claim 'none' but docs mention MCP {mc}x")
    elif app["mcp"] != "none":
        add("mcp", "supported" if mc else "no_evidence", "MCP mention check")
    return checks


def stage_verify():
    sigs = {s["id"]: s for s in load("signals.json")}
    corr = load("corrections.json") if (DATA / "corrections.json").exists() else []
    fixed = {(c["id"], c["field"]) for c in corr if c["source"] == "verifier"}
    out = {}
    for rules in ("v1", "v2"):
        report, queue, totals = [], [], {}
        tp = fp = 0
        for app in load("pass1_draft.json"):
            checks = verify_app(app, sigs[app["id"]], rules)
            for c in checks:
                totals[c["status"]] = totals.get(c["status"], 0) + 1
                if c["status"] == "contradicted":
                    hit = (app["id"], c["field"].split(":")[0]) in fixed
                    c["led_to_fix"] = hit
                    tp += hit
                    fp += not hit
            flagged = [c for c in checks if c["status"] != "supported"]
            report.append({"id": app["id"], "name": app["name"], "checks": checks})
            if flagged:
                queue.append({"id": app["id"], "name": app["name"], "flags": flagged})
        out[rules] = {"totals": totals, "apps": report, "review_queue": queue,
                      "contradicted_true": tp, "contradicted_false": fp,
                      "precision": round(100 * tp / max(1, tp + fp), 1)}
        print(f"verify[{rules}]: {totals}; queue={len(queue)} apps; "
              f"contradiction precision {out[rules]['precision']}% ({tp}/{tp + fp})")
    save("verify_report.json", out)


# ---------------------------------------------------------------- finalize

def verdict_rule(a):
    """Deterministic verdict from verified facts (replaces the LLM's free-form judgement)."""
    if a["api"] == "CLI":
        return "wrap_local"
    if a["api"] == "unknown" or a["access"] == "unknown":
        return "unclear"
    if a["api"] == "MCP-only":
        return "build_caveat"
    return {"free": "build_now", "oss": "build_now", "trial": "build_now",
            "paid": "build_caveat", "approval": "build_caveat", "gated": "outreach"}[a["access"]]


def apply(sources):
    apps = {a["id"]: dict(a) for a in load("pass1_draft.json")}
    corrections = [c for c in load("corrections.json") if c["source"] in sources]
    for c in corrections:
        apps[c["id"]][c["field"]] = c["to"]
    for a in apps.values():
        a["verdict"] = verdict_rule(a)
    return apps, corrections


ACCESS_PTS = {"free": 40, "oss": 35, "trial": 30, "paid": 15, "approval": 15, "gated": 0, "unknown": 0}
BREADTH_PTS = {"broad": 25, "medium": 18, "narrow": 10, "unknown": 0}
MCP_PTS = {"official": 15, "community": 8, "none": 0}


def auth_pts(auth):
    if any(x in auth for x in ("API key", "Token", "Basic", "None")):
        return 20  # static credential: zero-redirect connect
    return 15 if "OAuth2" in auth else 5


def buildability_score(a):
    """0-100: how cheaply Composio could ship this toolkit today."""
    return ACCESS_PTS.get(a["access"], 0) + auth_pts(a["auth"]) + BREADTH_PTS.get(a["breadth"], 0) + MCP_PTS.get(a["mcp"], 0)


def stage_finalize():
    p2, _ = apply({"verifier"})
    save("pass2.json", sorted(p2.values(), key=lambda a: a["id"]))
    apps, corrections = apply({"verifier", "gold"})
    crawl = {c["id"]: c for c in load("crawl.json")}
    gold = {g["id"] for g in load("gold_sample.json")}
    p1 = {a["id"]: a for a in load("pass1_draft.json")}
    for a in apps.values():
        cr = crawl[a["id"]]
        a["llms_txt"] = cr["llms_txt"]
        a["composio_toolkit"] = cr["composio_toolkit"]
        if any(c["id"] == a["id"] and c["field"] == "slug" for c in corrections):
            from research import fetch  # re-probe Composio with the corrected slug
            a["composio_toolkit"] = fetch(f"https://composio.dev/toolkits/{a['slug']}", max_bytes=500)["status"] == 200
        a["changes"] = [{"field": c["field"], "from": p1[a["id"]].get(c["field"]), "to": c["to"],
                         "source": c["source"], "reason": c["reason"]}
                        for c in corrections if c["id"] == a["id"]]
        if p1[a["id"]]["verdict"] != a["verdict"]:
            a["changes"].append({"field": "verdict", "from": p1[a["id"]]["verdict"], "to": a["verdict"],
                                 "source": "rule", "reason": "verdict re-derived from verified access/api"})
        ev = [c["evidence"] for c in corrections if c["id"] == a["id"] and c.get("evidence")]
        a["evidence"] = list(dict.fromkeys(ev + [a["docs_url"]]))
        a["gold"] = a["id"] in gold
        a["score"] = buildability_score(a)
    save("final.json", sorted(apps.values(), key=lambda a: a["id"]))
    print(f"finalize: {len(corrections)} corrections across {len({c['id'] for c in corrections})} apps")


# ---------------------------------------------------------------- score

FIELDS = ["auth", "access", "api", "mcp", "verdict"]


def norm(field, v):
    return frozenset(v) if field == "auth" else v


def stage_score():
    gold = load("gold_sample.json")
    runs = {"pass1": {a["id"]: a for a in load("pass1_draft.json")},
            "pass2": {a["id"]: a for a in load("pass2.json")},
            "final": {a["id"]: a for a in load("final.json")}}
    res = {"n_apps_sampled": len(gold), "n_apps_scored": sum(1 for g in gold if g["truth"]),
           "fields": {}, "misses": {k: [] for k in runs}}
    for f in FIELDS:
        row = {"n": 0, **{k: 0 for k in runs}}
        for g in gold:
            if f not in g["truth"]:
                continue
            row["n"] += 1
            t = norm(f, g["truth"][f])
            for k, data in runs.items():
                ok = norm(f, data[g["id"]][f]) == t
                row[k] += ok
                if not ok:
                    res["misses"][k].append({"id": g["id"], "name": data[g["id"]]["name"], "field": f,
                                             "said": data[g["id"]][f], "truth": g["truth"][f]})
        res["fields"][f] = row
    n = sum(r["n"] for r in res["fields"].values())
    res["n_field_checks"] = n
    for k in runs:
        res[f"{k}_acc"] = round(100 * sum(r[k] for r in res["fields"].values()) / n, 1)
    res["defeated"] = [g for g in gold if not g["truth"]]
    save("accuracy.json", res)
    print(f"score over {n} field checks: pass1 {res['pass1_acc']}% -> pass2 (verifier only) "
          f"{res['pass2_acc']}% -> final {res['final_acc']}%")
    for f, r in res["fields"].items():
        print(f"   {f:8s} n={r['n']:2d}  p1={r['pass1']:2d}  p2={r['pass2']:2d}  final={r['final']:2d}")
