# Toolkit Recon: can these 100 apps become agent toolkits?

A research agent that, for each app, works out **auth method, self-serve vs gated access, API surface, MCP availability and a build verdict**, and **verifies its own claims against the live docs**. Every correction cites a URL.

**Result:** 67 apps can be built now, 18 with a caveat (paid plan or platform review), 13 need partner or sales outreach, and 2 are CLIs to wrap locally. On a blind, stratified 30-app gold sample, accuracy rose from **84.5% (LLM-only pass)** to **88.8% (after automated verification)**, measured before any gold-derived fixes were applied.

Case study page: `site/index.html` (self-contained; data embedded as `#recon-data`, also in `site/apps.json`).

## Run

Python 3.10+, standard library only.

```bash
python agent/research.py crawl     # fetch each docs page, follow auth/pricing/MCP links, probe llms.txt + composio.dev/toolkits/<slug>
python agent/research.py signals   # 17 regex detectors -> data/signals.json (with quoted snippets)
python agent/research.py verify    # claim-vs-evidence, v1 (keyword) and v2 (context-aware) rules -> data/verify_report.json
#   HUMAN STEP: read the review queue, write accepted fixes to data/corrections.json (source: verifier, with evidence URL)
python agent/research.py finalize  # pass2.json (verifier fixes only) + final.json (all fixes), verdict derived by rule
python agent/research.py score     # pass1 / pass2 / final accuracy vs data/gold_sample.json
python agent/research.py build     # renders site/index.html from site/template.html
python agent/research.py all       # everything in order
```

## How it works

| Stage | Input → output | Notes |
|---|---|---|
| draft | → `data/pass1_draft.json` | LLM knowledge pass (Claude), no browsing. Deliberately kept as the baseline. |
| crawl | draft → `data/crawl.json`, `data/cache/<id>/corpus.txt` | 12 threads, ~2 min. Follows same-host links whose path mentions auth/oauth/token/pricing/mcp/partner. Uses `llms.txt` as extra corpus (rescues JS-only portals). |
| signals | corpus → `data/signals.json` | Auth, gating, GraphQL and MCP detectors with snippets for human review. |
| verify | draft + signals → `data/verify_report.json` | Each claim gets supported / contradicted / no_evidence. **v2 rules** exclude docs-search MCPs, MCP-transport OAuth, bank-side OAuth and footer "contact sales". Precision went from 40% to 57% with no lost true catches. |
| finalize | + `data/corrections.json` → `pass2.json`, `final.json` | `source: verifier` fixes make pass2; `source: gold` fixes are added for final. Verdict = rule(access, api). |
| score | + `data/gold_sample.json` → `data/accuracy.json` | 30 apps (3 per category, `random.seed(2026)`), 116 field checks. Unreadable fields are left unscored, not guessed. |

### Where a human was needed
1. Triage of verifier flags (60% of v1 contradictions were false alarms).
2. JS-only or bot-blocked docs (Airtable, Xero, PitchBook, Otter, Binance): URL repair, llms.txt or GitHub mirrors.
3. Taxonomy calls (e.g. "approval" vs "gated" for Amazon SP-API), written down and applied evenly.
4. Adjudicating the gold sample, which was checked by three independent fetch agents that never saw the draft.

### Honest limits
- PitchBook could not be verified (403 to all automated fetches).
- "Community MCP" claims are not machine-verified.
- API breadth is a judgement and is not scored.
- v2 verifier rules were tuned on the same flags they are scored on.
- The Composio coverage probe uses guessed slugs. Two misses were found and fixed, and others may remain.

### Optional extensions (not used in this run)
- Swap `fetch()` for Composio's Firecrawl/Exa tools (`composio` SDK) to render JS-heavy docs.
- Add an LLM extractor pass over `corpus.txt` (`ANTHROPIC_API_KEY`) to replace regex signals, keeping the same verify/score harness.
