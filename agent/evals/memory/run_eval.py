"""Extraction eval: sample conversations -> the extractor -> compare with the expected memories.

    cd agent
    python evals/memory/run_eval.py --model google/gemini-2.5-flash --model openai/gpt-4.1-mini
    python evals/memory/run_eval.py --model <id> --reps 3 --case vi-new-guest

Run it after every change to MEMORY_EXTRACT in prompts.py. Calls the real model through
OpenRouter with OPENROUTER_API_KEY from the project .env (never printed): costs a little money.
No database: it scores what the store WOULD write (personal items marked "same" or equal to the
stored fact are not writes). Per model it reports expected memories found, unexpected writes,
violations (a forbidden word was written), JSON failures, latency and cost.
Writes evals/memory/out/<time>.json with every reply, for reading the misses.
"""

import argparse
import asyncio
from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import statistics
import sys

AGENT_DIR = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(AGENT_DIR))

from dotenv import load_dotenv  # noqa: E402

load_dotenv(AGENT_DIR.parent / ".env")  # values are read, never printed

from memory_pg.extract import LOCAL_TZ, ExtractionError, Extractor, Turn  # noqa: E402
from memory_pg.text import normalize  # noqa: E402

HERE = Path(__file__).resolve().parent
T0 = datetime(2026, 12, 3, 9, 30, tzinfo=LOCAL_TZ)


def to_turns(rows: list[list[str]], start: datetime) -> list[Turn]:
    return [Turn(role, text, start + timedelta(seconds=20 * i)) for i, (role, text) in enumerate(rows)]


def matches(spec: dict, kind: str, key: str | None, content: str) -> bool:
    if spec["type"] != kind:
        return False
    if kind == "personal" and key not in spec["keys"]:
        return False
    norm = normalize(content)
    return all(any(normalize(alt) in norm for alt in group) for group in spec["all"])


def writes_of(result, stored: dict[str, str]) -> list[tuple[str, str | None, str]]:
    out = []
    for p in result.personal:
        current = stored.get(p.key)
        if current is not None and (p.status == "same" or normalize(current) == normalize(p.content)):
            continue
        out.append(("personal", p.key, p.content))
    out.extend(("episodic", None, e.content) for e in result.episodic)
    return out


def score(case: dict, writes: list) -> dict:
    expected, optional = case.get("expect", []), case.get("optional", [])
    found = [any(matches(s, *w) for w in writes) for s in expected]
    unexpected = [
        w for w in writes if not any(matches(s, *w) for s in expected + optional)
    ]
    forbid = [normalize(f) for f in case.get("forbid", [])]
    violations = [
        w for w in writes if any(f" {f} " in f" {normalize(w[2])} " for f in forbid)
    ]
    return {
        "expected": len(expected),
        "found": sum(found),
        "missed": [s for s, ok in zip(expected, found) if not ok],
        "unexpected": unexpected,
        "violations": violations,
    }


async def run_case(extractor: Extractor, case: dict) -> dict:
    stored = case.get("stored", {})
    context = to_turns(case.get("context", []), T0 - timedelta(minutes=2))
    new = to_turns(case["new"], T0)
    try:
        result = await extractor.extract(stored, context, new)
    except ExtractionError as e:
        return {"id": case["id"], "error": str(e), "expected": len(case.get("expect", []))}
    writes = writes_of(result, stored)
    return {
        "id": case["id"],
        **score(case, writes),
        "writes": writes,
        "dropped": result.dropped,
        "latency_s": round(result.latency_s, 2),
        "cost": result.usage.get("cost"),
    }


async def run_model(model: str, cases: list[dict], reps: int, concurrency: int) -> dict:
    extractor = Extractor(os.environ.get("OPENROUTER_API_KEY", ""), model, timeout_s=30)
    sem = asyncio.Semaphore(concurrency)

    async def one(case):
        async with sem:
            return await run_case(extractor, case)

    runs = await asyncio.gather(*(one(c) for _ in range(reps) for c in cases))
    ok = [r for r in runs if "error" not in r]
    lat = [r["latency_s"] for r in ok]
    costs = [r["cost"] for r in ok if r.get("cost") is not None]
    return {
        "model": model,
        "runs": len(runs),
        "json_failures": len(runs) - len(ok),
        "expected": sum(r["expected"] for r in runs),
        "found": sum(r.get("found", 0) for r in runs),
        "unexpected": sum(len(r["unexpected"]) for r in ok),
        "violations": sum(len(r["violations"]) for r in ok),
        "latency_p50_s": round(statistics.median(lat), 2) if lat else None,
        "latency_max_s": round(max(lat), 2) if lat else None,
        "cost_per_batch_usd": round(sum(costs) / len(costs), 6) if costs else None,
        "details": runs,
    }


def print_summary(reports: list[dict]) -> None:
    print(f"\n{'model':38} {'found':>9} {'unexp':>6} {'viol':>5} {'jsonX':>6} {'p50 s':>6} {'max s':>6} {'$/batch':>10}")
    for r in reports:
        found = f"{r['found']}/{r['expected']}"
        cost = f"{r['cost_per_batch_usd']:.6f}" if r["cost_per_batch_usd"] is not None else "?"
        print(f"{r['model'][:38]:38} {found:>9} {r['unexpected']:>6} {r['violations']:>5} "
              f"{r['json_failures']:>6} {r['latency_p50_s']!s:>6} {r['latency_max_s']!s:>6} {cost:>10}")
    for r in reports:
        for d in r["details"]:
            problems = []
            if "error" in d:
                problems.append(f"ERROR {d['error'][:120]}")
            else:
                problems += [f"missed {m['type']} {m.get('keys', '')} {m['all']}" for m in d["missed"]]
                problems += [f"unexpected {w}" for w in d["unexpected"]]
                problems += [f"VIOLATION {w}" for w in d["violations"]]
            for p in problems:
                print(f"  {r['model'][:30]} {d['id']}: {p}")


async def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--model", action="append", required=True, help="OpenRouter model id; repeatable")
    ap.add_argument("--reps", type=int, default=1)
    ap.add_argument("--case", action="append", help="only these case ids")
    ap.add_argument("--concurrency", type=int, default=4)
    args = ap.parse_args()
    sys.stdout.reconfigure(encoding="utf-8")  # Windows consoles default to cp1252: no Vietnamese

    cases = json.loads((HERE / "cases.json").read_text(encoding="utf-8"))["cases"]
    if args.case:
        cases = [c for c in cases if c["id"] in args.case]
    reports = [await run_model(m, cases, args.reps, args.concurrency) for m in args.model]

    out_dir = HERE / "out"
    out_dir.mkdir(exist_ok=True)
    out = out_dir / f"{datetime.now():%Y%m%d-%H%M%S}.json"
    out.write_text(json.dumps(reports, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    print_summary(reports)
    print(f"\nfull report: {out}")


if __name__ == "__main__":
    asyncio.run(main())
