"""Compare two latency_bench.py results with bootstrap confidence intervals and a regression gate.

    python -B tools/perf/compare.py base.json cand.json [--resamples 2000] [--seed 1]

Gate (exit 1 on any failure):
  - candidate p95 TTFA more than 10 % above the baseline's (--p95-limit)
  - any lost line in the candidate
  - idle wakeups/s more than 20 % above the baseline's, when both files carry "idle_wakeups_per_s"
Exit 2 for unreadable or incompatible inputs. Output is JSON on stdout; no text from any reply.
"""
import argparse
import json
import math
import random
import sys

QUANTILES = (50, 95, 99)


def percentile(values, q):
    values = sorted(values)
    if not values:
        return None
    rank = (len(values) - 1) * q / 100
    low, high = math.floor(rank), math.ceil(rank)
    return values[low] + (values[high] - values[low]) * (rank - low)


def bootstrap(values, q, resamples, rng, alpha=0.05):
    """(low, high) percentile-bootstrap interval for the q-th percentile."""
    if len(values) < 2:
        return None
    estimates = sorted(percentile([rng.choice(values) for _ in values], q) for _ in range(resamples))
    return (round(percentile(estimates, 100 * alpha / 2), 3), round(percentile(estimates, 100 * (1 - alpha / 2)), 3))


def bootstrap_ratio(base, cand, q, resamples, rng, alpha=0.05):
    """(low, high) interval for cand_q / base_q, resampling both sides independently."""
    if len(base) < 2 or len(cand) < 2:
        return None
    ratios = []
    for _ in range(resamples):
        b = percentile([rng.choice(base) for _ in base], q)
        c = percentile([rng.choice(cand) for _ in cand], q)
        if b and b > 0:
            ratios.append(c / b)
    if not ratios:
        return None
    ratios.sort()
    return (round(percentile(ratios, 100 * alpha / 2), 4), round(percentile(ratios, 100 * (1 - alpha / 2)), 4))


def load(path):
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    samples = ((data.get("samples") or {}).get("ttfa_ms")) if isinstance(data, dict) else None
    if not isinstance(samples, list) or not all(type(v) in (int, float) and math.isfinite(v) for v in samples):
        raise ValueError(f"{path}: no samples.ttfa_ms list (expected latency_bench.py output)")
    return data, samples


def compare(base, cand, *, resamples=2000, seed=1, p95_limit=0.10, wake_limit=0.20):
    rng = random.Random(seed)
    (bdata, bs), (cdata, cs) = base, cand
    result = dict(v=1, tool="compare", route=dict(base=bdata.get("route"), cand=cdata.get("route")),
                  n=dict(base=len(bs), cand=len(cs)), ttfa_ms={}, failures=[])
    for q in QUANTILES:
        b, c = percentile(bs, q), percentile(cs, q)
        result["ttfa_ms"][f"p{q}"] = dict(
            base=None if b is None else round(b, 3), cand=None if c is None else round(c, 3),
            base_ci=bootstrap(bs, q, resamples, rng), cand_ci=bootstrap(cs, q, resamples, rng),
            change=None if not b or c is None else round(c / b - 1, 4),
            ratio_ci=bootstrap_ratio(bs, cs, q, resamples, rng))
    if bdata.get("route") != cdata.get("route"):
        result["warning"] = "routes differ; the comparison mixes paths"
    p95 = result["ttfa_ms"]["p95"]
    if p95["base"] is None or p95["cand"] is None:
        result["failures"].append("ttfa: a side has no completed lines")
    elif p95["base"] > 0 and p95["cand"] > p95["base"] * (1 + p95_limit):
        result["failures"].append(f"ttfa p95 +{100 * (p95['cand'] / p95['base'] - 1):.1f}% "
                                  f"(limit +{100 * p95_limit:.0f}%)")
    lost = cdata.get("lost", 0)
    result["lost"] = dict(base=bdata.get("lost", 0), cand=lost)
    if not isinstance(lost, int) or lost > 0:
        result["failures"].append(f"lost lines in candidate: {lost}")
    bw, cw = bdata.get("idle_wakeups_per_s"), cdata.get("idle_wakeups_per_s")
    if type(bw) in (int, float) and type(cw) in (int, float):
        result["idle_wakeups_per_s"] = dict(base=bw, cand=cw)
        if cw > bw * (1 + wake_limit) and cw - bw > 1e-9:
            result["failures"].append(f"idle wakeups/s {bw:g} -> {cw:g} (limit +{100 * wake_limit:.0f}%)")
    result["pass"] = not result["failures"]
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description="Regression gate for latency_bench.py results.")
    parser.add_argument("base")
    parser.add_argument("cand")
    parser.add_argument("--resamples", type=int, default=2000)
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--p95-limit", type=float, default=0.10)
    parser.add_argument("--wake-limit", type=float, default=0.20)
    args = parser.parse_args(argv)
    try:
        base, cand = load(args.base), load(args.cand)
    except (OSError, ValueError) as exc:
        print(json.dumps(dict(error=str(exc))), file=sys.stderr)
        return 2
    result = compare(base, cand, resamples=max(100, args.resamples), seed=args.seed,
                     p95_limit=args.p95_limit, wake_limit=args.wake_limit)
    print(json.dumps(result, indent=2))
    return 0 if result["pass"] else 1


if __name__ == "__main__":
    sys.exit(main())
