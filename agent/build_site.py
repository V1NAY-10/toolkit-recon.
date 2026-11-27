"""Render site/index.html from site/template.html + the JSON in ./data (all numbers on the page come from here)."""
import json
from collections import Counter
from pathlib import Path


def build(root: Path):
    d = root / "data"
    ld = lambda n: json.loads((d / n).read_text(encoding="utf-8"))
    final, acc, ver, crawl = ld("final.json"), ld("accuracy.json"), ld("verify_report.json"), ld("crawl.json")
    corr = ld("corrections.json")
    keep = ["id", "name", "category", "one_liner", "auth", "access", "access_note", "api", "breadth", "mcp",
            "verdict", "blocker", "docs_url", "evidence", "llms_txt", "composio_toolkit", "changes", "gold", "score", "slug"]
    payload = {
        "apps": [{k: a.get(k) for k in keep} for a in final],
        "accuracy": {k: acc[k] for k in ("n_apps_sampled", "n_apps_scored", "n_field_checks", "pass1_acc", "pass2_acc", "final_acc", "fields")},
        "misses_pass1": acc["misses"]["pass1"],
        "misses_pass2": acc["misses"]["pass2"],
        "verifier": {r: {k: ver[r][k] for k in ("totals", "precision", "contradicted_true", "contradicted_false")} | {"queue": len(ver[r]["review_queue"])} for r in ("v1", "v2")},
        "crawl": {"docs_ok": sum(c["docs_status"] == 200 for c in crawl), "pages": sum(len(c["pages"]) for c in crawl),
                  "chars": sum(c["corpus_chars"] for c in crawl), "thin": sum(c["corpus_chars"] < 1500 for c in crawl)},
        "corrections": dict(Counter(c["source"] for c in corr)),
    }
    tpl = (root / "site" / "template.html").read_text(encoding="utf-8")
    blob = json.dumps(payload, ensure_ascii=False).replace("</", "<\\/")
    out = tpl.replace("/*__DATA__*/null", blob)
    (root / "site" / "index.html").write_text(out, encoding="utf-8")
    (root / "site" / "apps.json").write_text(json.dumps(payload["apps"], ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"build: site/index.html ({len(out)//1024} KB) + site/apps.json")
