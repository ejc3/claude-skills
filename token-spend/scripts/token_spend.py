#!/usr/bin/env python3
"""What a Claude Code session and its helpers cost at list price, and why: by hour, by day, by kind of cost, by helper.

    token_spend.py                                the last 24 hours of the session this runs in
    token_spend.py --hours 1                      the hourly check
    token_spend.py --since 2026-01-05 --zone America/New_York --repo ~/src/app --out /tmp/spend

Reads only the token counts in the session's own records (~/.claude/projects/<project>/<session>.jsonl and the helpers'
files beside it). List price is a yardstick, not a bill: a subscription is not charged by it.
"""
import argparse, collections, glob, json, os, subprocess, sys
from datetime import datetime, timedelta, timezone
from multiprocessing import Pool
from zoneinfo import ZoneInfo

# Dollars per million tokens: new input, written to the cache for 5 minutes, for an hour, read from it, output.
# From https://platform.claude.com/docs/en/about-claude/pricing on 2026-12-25. Check them before you quote a number.
PRICES = {
    "fable-5-2": (8, 10, 16, 0.2, 40),
    "opus-5-6": (4, 5, 8, 0.2, 20), "opus-5-5": (4, 5, 8, 0.2, 20),
    "sonnet-5-6": (2, 2.5, 4, 0.1, 10), "sonnet-5-5": (2, 2.5, 4, 0.1, 10),
    "haiku-5-5": (0.1, 0.125, 0.2, 0.01, 0.5), "haiku-4-5": (1, 1.25, 2, 0.1, 5),
}
LONG = {"haiku-5-5": (100_000, 5)}  # a prompt over so many tokens costs so many times as much
PARTS = ("reload", "reread", "fresh", "answers")
WORDS = {"reload": "loading an expired memory again", "reread": "rereading memory at each step",
         "fresh": "reading something new", "answers": "writing"}


def cost(model, use):
    """(tokens, dollars) of one call as five numbers each, or None for a model without a price here."""
    name = next((n for n in PRICES if n in model), None)
    if not name:
        return None
    made = use.get("cache_creation") or {}
    five, hour = made.get("ephemeral_5m_input_tokens") or 0, made.get("ephemeral_1h_input_tokens") or 0
    if not five and not hour:
        five = use.get("cache_creation_input_tokens") or 0
    tokens = (use.get("input_tokens") or 0, five, hour, use.get("cache_read_input_tokens") or 0, use.get("output_tokens") or 0)
    times = 2 if use.get("speed") == "fast" else 1
    if use.get("inference_geo") == "us":
        times *= 1.1
    if name in LONG and sum(tokens[:4]) > LONG[name][0]:
        times *= LONG[name][1]
    return tokens, tuple(times * t * p / 1e6 for t, p in zip(tokens, PRICES[name]))


def calls_of(job):
    """The calls in one file in a time. A call is written as several lines with one id: the last one counts."""
    file, since, until = job
    calls, unpriced, earlier = {}, collections.Counter(), False
    with open(file, "rb") as lines:
        for line in lines:
            if b'"usage"' not in line or b'"assistant"' not in line:
                continue
            try:
                entry = json.loads(line)
            except ValueError:
                continue  # a line still being written
            message, at = entry.get("message") or {}, entry.get("timestamp") or ""
            use, model = message.get("usage"), message.get("model") or ""
            if entry.get("type") != "assistant" or not use or model.startswith("<"):
                continue
            if at < since:
                earlier = True  # it was at work before: its first call here is not its first
                continue
            if at[:19] >= until:
                continue
            priced = cost(model, use)
            if priced is None:
                unpriced[model] += 1
                continue
            calls[message.get("id") or entry.get("uuid")] = (at[:19], model, *priced)
    who = os.path.basename(file)[:-len(".jsonl")]
    return [(key, who, *call) for key, call in calls.items()], unpriced, who if earlier else None


def analyse(calls, zone, earlier=(), main=None):
    """Every table, from calls (at, who, model, tokens, dollars) in time order."""
    box = lambda: collections.defaultdict(float)
    hours, days, helpers = (collections.defaultdict(box) for _ in range(3))
    models, seen = box(), collections.defaultdict(set)
    known, window, start, total, peak = set(earlier), [], 0, 0.0, (0.0, None)
    for at, who, model, tokens, dollars in calls:
        then = datetime.fromisoformat(at).replace(tzinfo=timezone.utc)
        local, spent = then.astimezone(zone), sum(dollars)
        memory, written = sum(tokens[:4]), tokens[1] + tokens[2]
        # Its cached memory had run out: more than half of over 100,000 tokens written again, and not on its first call.
        again = who in known and memory > 100_000 and written > memory / 2
        known.add(who)
        part = {"reload": dollars[1] + dollars[2] if again else 0, "reread": dollars[3],
                "fresh": dollars[0] + (0 if again else dollars[1] + dollars[2]), "answers": dollars[4]}
        hour, day = local.strftime("%Y-%m-%dT%H%z"), local.strftime("%Y-%m-%d")
        for row in (hours[hour], days[day], helpers[who]):
            for name in PARTS:
                row[name] += part[name]
            row["usd"] += spent
            row["calls"] += 1
            row["reloads"] += again
            row["memory"] = max(row["memory"], memory)
        seen[hour].update({who} - {main}), seen[day].update({who} - {main})
        models[model] += spent
        window.append((then, spent))
        total += spent
        while window[start][0] <= then - timedelta(hours=1):
            total -= window[start][1]
            start += 1
        if total > peak[0]:
            peak = (total, local)
    table = lambda rows, key: [{key: k, **row, "helpers": len(seen[k])} for k, row in sorted(rows.items())]
    return {"hours": table(hours, "hour"), "days": table(days, "day"), "models": dict(models),
            "helpers": {k: dict(v) for k, v in helpers.items()}, "peak": peak}


def session_folder(given):
    """The session's folder: a path, an id, or the session this runs in."""
    given = given or os.environ.get("CLAUDE_CODE_SESSION_ID")
    if not given:
        sys.exit("which session? --session ID or folder")
    path = os.path.expanduser(given).removesuffix(".jsonl").rstrip("/")
    if os.sep in path:
        found = [path + ".jsonl"] if os.path.exists(path + ".jsonl") or os.path.isdir(path) else []
    else:
        home = os.path.expanduser(os.environ.get("CLAUDE_CONFIG_DIR") or "~/.claude")
        found = glob.glob(os.path.join(glob.escape(home), "projects", "*", glob.escape(path) + ".jsonl"))
    return found[0][:-len(".jsonl")] if found else sys.exit(f"no records of session {path}")


def names_of(folder):
    names = {}
    for file in glob.glob(os.path.join(glob.escape(folder), "**", "agent-*.meta.json"), recursive=True):
        try:
            names[os.path.basename(file)[:-len(".meta.json")]] = json.load(open(file)).get("description") or ""
        except (OSError, ValueError):
            pass
    return names


def main():
    ask = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ask.add_argument("--session", help="id or folder; the session this runs in when left out")
    ask.add_argument("--hours", type=float, help="the last so many hours (24)")
    ask.add_argument("--since", help="a date or time in --zone, in place of --hours")
    ask.add_argument("--until", help="a date or time in --zone")
    ask.add_argument("--zone", default="UTC", help="for days and hours, such as America/Los_Angeles")
    ask.add_argument("--big", type=int, default=500_000, help="a memory over so many tokens is large (500000)")
    ask.add_argument("--repo", help="a git repository: changes landed a day on --branch, and dollars for each")
    ask.add_argument("--branch", default="origin/main")
    ask.add_argument("--out", help="a folder for hours.json, days.json, summary.json (no helper names in them)")
    said = ask.parse_args()
    zone = ZoneInfo(said.zone)
    def utc(text):
        then = datetime.fromisoformat(text)  # its own offset holds where it has one
        return (then if then.tzinfo else then.replace(tzinfo=zone)).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
    until = utc(said.until) if said.until else "9999"
    end = datetime.fromisoformat(until + "+00:00") if said.until else datetime.now(timezone.utc)
    since = utc(said.since) if said.since else (end - timedelta(hours=said.hours or 24)).strftime("%Y-%m-%dT%H:%M:%S")
    folder = session_folder(said.session)
    files = [folder + ".jsonl"] + [os.path.join(d, f) for d, _, fs in os.walk(folder) for f in fs if f.endswith(".jsonl")]
    begun = datetime.fromisoformat(since + "+00:00").timestamp()
    # The main chat first, and results taken in this order: a call a helper's records repeat is counted as the chat's.
    files = sorted((f for f in files if os.path.exists(f) and os.path.getmtime(f) >= begun),
                   key=lambda f: (f != folder + ".jsonl", -os.path.getsize(f)))
    ids, calls, unpriced, earlier = set(), [], collections.Counter(), set()
    with Pool(min(4, os.cpu_count() or 1)) as pool:
        for part, missing, before in pool.imap(calls_of, [(f, since, until) for f in files]):
            unpriced += missing
            earlier.add(before)
            for key, who, at, *rest in part:
                if key not in ids:
                    ids.add(key)
                    calls.append((at, who, *rest))
    missed = "NOT COUNTED, no price here: " + ", ".join(f"{m} ({n} lines)" for m, n in unpriced.items()) if unpriced else ""
    if not calls:
        sys.exit(missed or "no calls in that time")
    calls.sort(key=lambda call: call[0])
    main_name = os.path.basename(folder)
    found = analyse(calls, zone, earlier, main_name)
    total = sum(row["usd"] for row in found["days"])
    print(f"${total:,.2f} at list price, {len(calls):,} calls, {len(found['helpers'])} conversations")
    for name in PARTS:
        spent = sum(row[name] for row in found["days"])
        print(f"  {100 * spent / (total or 1):3.0f}%  ${spent:,.2f}  {WORDS[name]}")
    print("models: " + ", ".join(f"{m.removeprefix('claude-')} ${v:,.2f}" for m, v in sorted(found["models"].items(), key=lambda i: -i[1])))
    peak, ended = found["peak"]
    if ended:
        print(f"dearest 60 minutes: ${peak:,.2f}, until {ended:%Y-%m-%d %H:%M} {said.zone}")
    large = [row for who, row in found["helpers"].items() if row["memory"] > said.big and who != main_name]
    print(f"helpers past {said.big:,} tokens: {len(large)} of {len(found['helpers'].keys() - {main_name})}, ${sum(row['usd'] for row in large):,.2f}")
    if said.repo:
        log = subprocess.run(["git", "-C", os.path.expanduser(said.repo), "log", said.branch, "--first-parent", f"--since={since}+00:00",
                              "--date=format-local:%Y-%m-%d", "--format=%cd"] + ([f"--until={until}+00:00"] if said.until else []),
                             env={**os.environ, "TZ": said.zone}, capture_output=True, text=True, check=True)
        landed = collections.Counter(log.stdout.split())
        for row in found["days"]:
            row["landed"] = landed[row["day"]]
    print("\nday         dollars  reload  helpers" + ("  landed  dollars each" if said.repo else ""))
    for row in found["days"]:
        each = f"  {row['landed']:6}  {row['usd'] / row['landed']:12,.2f}" if row.get("landed") else ""
        print(f"{row['day']}  {row['usd']:8,.0f}  {100 * row['reload'] / (row['usd'] or 1):5.0f}%  {row['helpers']:7}{each}")
    names = names_of(folder)
    print("\ndearest conversations (and any with a large memory): dollars, largest memory, memories loaded again")
    dearest = sorted(found["helpers"].items(), key=lambda i: -i[1]["usd"])
    for who, row in dearest[:12] + [i for i in dearest[12:] if i[1]["memory"] > said.big]:  # every large one is named
        print(f"  ${row['usd']:9,.2f}  {row['memory'] / 1000:5.0f}k  {row['reloads']:4.0f}  {'the main chat' if who == main_name else names.get(who) or who}")
    if missed:
        print("\n" + missed)
    if said.out:
        out = os.path.expanduser(said.out)
        os.makedirs(out, exist_ok=True)
        summary = {"usd": round(total, 2), "models_without_a_price": sorted(unpriced), "peak_usd": round(peak, 2), "peak_until": ended and ended.isoformat(), "large": len(large),
                   "large_usd": round(sum(row["usd"] for row in large), 2), "conversations": len(found["helpers"])}
        for name, value in (("hours", found["hours"]), ("days", found["days"]), ("summary", [summary])):
            with open(os.path.join(out, name + ".json"), "w") as file:
                json.dump([{k: round(v, 2) if isinstance(v, float) else v for k, v in row.items()} for row in value], file)
        print(f"\nwrote hours.json, days.json and summary.json to {out}")
    return 1 if unpriced else 0


if __name__ == "__main__":
    sys.exit(main())
