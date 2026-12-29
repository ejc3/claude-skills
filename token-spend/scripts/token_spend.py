#!/usr/bin/env python3
"""What a Claude Code session and its helpers cost at list price, and why: by hour, by day, by kind of cost, by helper.

    token_spend.py                                the last 24 hours of the session this runs in
    token_spend.py --all --hours 24               every session on this machine with its findings: the check
    token_spend.py --session ID --runs 20         what the last scheduled runs of a session answered
    token_spend.py --watch                        wait until a session worked, an hour at least and a day at most
    token_spend.py --since 2026-01-05 --zone America/New_York --repo ~/src/app --out /tmp/spend

Reads the token counts in the records under ~/.claude/projects (a session's <session>.jsonl and its helpers' files
beside it), and the session's folder and name and each helper's description. The conversation text it prints is the
first 60 characters of prompts that a schedule or a program sent (--all) and the start of a scheduled run's answer
(--runs). List price is a yardstick, not a bill.
"""

import argparse
import collections
import glob
import json
import math
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from multiprocessing import Pool
from zoneinfo import ZoneInfo

try:
    import fcntl
except ImportError:  # Windows: checks that overlap are not held apart there
    fcntl = None

# Dollars per million tokens: new input, written to the cache for 5 minutes, for an hour, read from it, output.
# From https://platform.claude.com/docs/en/about-claude/pricing on 2026-12-25 (the earlier models on 2026-12-28).
# Check them before you quote a number. A model with no row here goes in a price file (`prices_from`).
PRICES = {
    "fable-5-2": (8, 10, 16, 0.2, 40),
    "fable-5-1": (10, 12.5, 20, 0.25, 50),
    "fable-5": (10, 12.5, 20, 1, 50),
    "mythos-5": (10, 12.5, 20, 1, 50),
    "opus-5-6": (4, 5, 8, 0.2, 20),
    "opus-5-5": (4, 5, 8, 0.2, 20),
    "opus-5": (5, 6.25, 10, 0.5, 25),
    "opus-4-8": (5, 6.25, 10, 0.5, 25),
    "sonnet-5-6": (2, 2.5, 4, 0.1, 10),
    "sonnet-5-5": (2, 2.5, 4, 0.1, 10),
    "sonnet-5": (2, 2.5, 4, 0.2, 10),
    "haiku-5-5": (0.1, 0.125, 0.2, 0.01, 0.5),
    "haiku-4-5": (1, 1.25, 2, 0.1, 5),
}
# A prompt over so many tokens costs so many times as much.
LONG = {"haiku-5-5": (100_000, 5)}
BUILT_IN, BUILT_IN_LONG = dict(PRICES), dict(LONG)
PARTS = ("reload", "reread", "fresh", "answers")
WORDS = {
    "reload": "loading an expired memory again",
    "reread": "rereading memory at each step",
    "fresh": "reading something new",
    "answers": "writing",
}


def price_name(model):
    """The longest name in PRICES that the model's name holds and that no further version number follows:
    opus-5 prices claude-opus-5 and not claude-opus-5-7, haiku-4-5 prices claude-haiku-4-5-20251001."""
    fits = [n for n in PRICES if re.search(re.escape(n) + r"(?!-\d{1,2}(?!\d))", model)]
    return max(fits, key=len, default=None)


def prices_from(path):
    """Prices to add or replace, from a JSON object of {name: a published name} or
    {name: [new input, 5 minute write, 1 hour write, cache read, output]}. Exits on a file it cannot use."""
    try:
        given = json.load(open(path))
    except (OSError, ValueError) as error:
        sys.exit(f"price file {path}: {error}")
    if not isinstance(given, dict):
        sys.exit(f"price file {path}: needs a JSON object of model names")

    def number(p):
        return (
            isinstance(p, (int, float))
            and not isinstance(p, bool)
            and math.isfinite(p)
            and p >= 0
        )

    for name, price in given.items():
        if not (
            isinstance(price, str)
            and price in BUILT_IN
            or isinstance(price, list)
            and len(price) == 5
            and all(map(number, price))
        ):
            sys.exit(
                f"price file {path}: {name} needs one of {', '.join(BUILT_IN)} or five numbers, not {price!r}"
            )
    return given


def install(given):
    """Sets the prices to the published ones with what prices_from read added or replaced. A name priced as another
    follows that one's five numbers in the file, where it has them, and else its published price. Every worker runs
    it, on top of the parent's prices where it is forked, so it starts from the published prices each time."""
    PRICES.clear()
    LONG.clear()
    PRICES.update(BUILT_IN)
    LONG.update(BUILT_IN_LONG)
    for name, price in given.items():
        if not isinstance(price, str):
            PRICES[name] = tuple(price)
            LONG.pop(name, None)
    prices, long = dict(PRICES), dict(LONG)
    for name, price in given.items():
        if isinstance(price, str):
            PRICES[name] = prices[price]
            LONG.pop(name, None)
            if price in long:
                LONG[name] = long[price]


def cost(model, use):
    """(tokens, dollars) of one call as five numbers each, or None for a model without a price here."""
    name = price_name(model)
    if not name:
        return None
    made = use.get("cache_creation") or {}
    five, hour = (
        made.get("ephemeral_5m_input_tokens") or 0,
        made.get("ephemeral_1h_input_tokens") or 0,
    )
    if not five and not hour:
        five = use.get("cache_creation_input_tokens") or 0
    tokens = (
        use.get("input_tokens") or 0,
        five,
        hour,
        use.get("cache_read_input_tokens") or 0,
        use.get("output_tokens") or 0,
    )
    times = 2 if use.get("speed") == "fast" else 1
    if use.get("inference_geo") == "us":
        times *= 1.1
    if name in LONG and sum(tokens[:4]) > LONG[name][0]:
        times *= LONG[name][1]
    return tokens, tuple(times * t * p / 1e6 for t, p in zip(tokens, PRICES[name]))


def prompt_in(line):
    """The prompt of the main chat that a line holds, as (at, its text, whether a schedule sent it, entrypoint), or
    None. A prompt that a person typed while the chat worked is an attachment."""
    queued = b'"queued_command"' in line
    if not queued and (b'"turnOrigin"' not in line or b'"tool_result"' in line):
        return None
    try:
        entry = json.loads(line)
    except ValueError:
        return None  # a line still being written
    if entry.get("isSidechain"):
        return None
    at, by = (entry.get("timestamp") or "")[:19], entry.get("entrypoint") or ""
    if queued and entry.get("type") == "attachment":
        origin = (entry.get("attachment") or {}).get("origin") or {}
        return (at, "", False, by) if origin.get("kind") == "human" else None
    if entry.get("type") != "user" or entry.get("isCompactSummary"):
        return None  # after a summary the turn before it goes on
    said = text_of(entry)
    return at, said, entry.get("turnOrigin") == "scheduled", by


def text_of(entry):
    """The text of a prompt or an answer, on one line."""
    said = (entry.get("message") or {}).get("content") or ""
    if not isinstance(said, str):
        said = " ".join(p.get("text") or "" for p in said if isinstance(p, dict))
    return " ".join(said.split())


def note(line, about):
    """Adds what a line says about its session: the name it was given (the last one counts), each prompt of the main
    chat in "turns" as (at, its start when a schedule sent it, else None), and in "asked" the start of the first
    prompt when a program started the session."""
    if b'"customTitle"' in line:
        try:
            about["title"] = json.loads(line).get("customTitle") or about.get("title")
        except ValueError:
            pass
    prompt = prompt_in(line)
    if prompt is None:
        return
    at, said, scheduled_one, by = prompt
    start = re.sub(r"^\[[^\]]*\d[^\]]*\] ?", "", said)[:60]  # without a time before it
    turns = about.setdefault("turns", [])
    if not turns and by.startswith("sdk"):
        about["asked"] = start
    turns.append((at, start if scheduled_one else None))


def print_runs(file, since, until, zone, most):
    """The last scheduled runs of a session: when, how many tools they called, and the start of their last words."""
    runs, run = [], None
    with open(file, "rb") as lines:
        for line in lines:
            prompt = prompt_in(line)
            if prompt:
                run = [prompt[0], 0, ""] if prompt[2] else None
                if run and since <= prompt[0] < until:
                    runs.append(run)
            elif run and b'"assistant"' in line:
                try:
                    entry = json.loads(line)
                except ValueError:
                    continue
                parts = (entry.get("message") or {}).get("content") or []
                if entry.get("type") != "assistant" or isinstance(parts, str):
                    continue
                run[1] += sum(p.get("type") == "tool_use" for p in parts)
                said = [p["text"] for p in parts if p.get("type") == "text"]
                run[2] = " ".join(said[-1].split()) if said else run[2]
    print(
        f"the last {min(most, len(runs))} of {len(runs)} scheduled runs: start, tools called, answer"
    )
    for at, tools, said in runs[-most:]:
        at = datetime.fromisoformat(at).replace(tzinfo=timezone.utc).astimezone(zone)
        print(f"  {at:%m-%d %H:%M}  {tools:3}  {said[:150] or '(none)'}")


def calls_of(job):
    """The calls in one file in a time. A call is written as several lines with one id: the last one counts."""
    file, since, until = job
    calls, unpriced, earlier, about = {}, collections.Counter(), False, {}
    with open(file, "rb") as lines:
        for line in lines:
            note(line, about)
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
                earlier = (
                    True  # it was at work before: its first call here is not its first
                )
                continue
            if at[:19] >= until:
                continue
            about["cwd"] = entry.get("cwd") or about.get("cwd")
            priced = cost(model, use)
            if priced is None:
                unpriced[model] += 1
                continue
            calls[message.get("id") or entry.get("uuid")] = (at[:19], model, *priced)
    who = os.path.basename(file)[: -len(".jsonl")]
    return (
        [(key, who, *call) for key, call in calls.items()],
        unpriced,
        who if earlier else None,
        about,
    )


def analyse(calls, zone, earlier=(), main=None):
    """Every table, from calls (at, who, model, tokens, dollars) in time order."""

    def box():
        return collections.defaultdict(float)

    hours, days, helpers = (collections.defaultdict(box) for _ in range(3))
    models, seen = box(), collections.defaultdict(set)
    ran_on = collections.defaultdict(box)  # dollars by conversation and model
    known, window, start, total, peak = set(earlier), [], 0, 0.0, (0.0, None)
    last, lasts = (
        {},
        {},
    )  # each conversation's last call, and how long its cache lasts (5 minutes or an hour)
    for at, who, model, tokens, dollars in calls:
        then = datetime.fromisoformat(at).replace(tzinfo=timezone.utc)
        local, spent = then.astimezone(zone), sum(dollars)
        memory, written = sum(tokens[:4]), tokens[1] + tokens[2]
        # Its cached memory had run out: more than half of over 100,000 tokens written again, not on its first call,
        # and longer after its last call than its cache lasts (unknown for one at work before the window).
        expired = who not in last or then - last[who] > timedelta(seconds=lasts[who])
        again = who in known and memory > 100_000 and written > memory / 2 and expired
        known.add(who)
        last[who] = then
        if written:
            lasts[who] = 3600 if tokens[2] > tokens[1] else 300
        lasts.setdefault(who, 300)
        part = {
            "reload": dollars[1] + dollars[2] if again else 0,
            "reread": dollars[3],
            "fresh": dollars[0] + (0 if again else dollars[1] + dollars[2]),
            "answers": dollars[4],
        }
        hour, day = local.strftime("%Y-%m-%dT%H%z"), local.strftime("%Y-%m-%d")
        for row in (hours[hour], days[day], helpers[who]):
            for name in PARTS:
                row[name] += part[name]
            row["usd"] += spent
            row["calls"] += 1
            row["reloads"] += again
            row["memory"] = max(row["memory"], memory)
        seen[hour].update({who} - {main})
        seen[day].update({who} - {main})
        models[model] += spent
        ran_on[who][model] += spent
        window.append((then, spent))
        total += spent
        while window[start][0] <= then - timedelta(hours=1):
            total -= window[start][1]
            start += 1
        if total > peak[0]:
            peak = (total, local)

    # In the order first seen, which is time order: sorting the labels would put an hour that comes twice backward east of UTC.
    def table(rows, key):
        return [{key: k, **row, "helpers": len(seen[k])} for k, row in rows.items()]

    return {
        "hours": table(hours, "hour"),
        "days": table(days, "day"),
        "models": dict(models),
        "helpers": {
            k: {**v, "model": max(ran_on[k], key=ran_on[k].get)}
            for k, v in helpers.items()
        },
        "peak": peak,
        "expires": {
            who: at + timedelta(seconds=lasts[who]) for who, at in last.items()
        },
    }


def session_folder(given):
    """The session's folder: a path, an id, or the session this runs in."""
    given = given or os.environ.get("CLAUDE_CODE_SESSION_ID")
    if not given:
        sys.exit("which session? --session ID or folder")
    path = os.path.expanduser(given).removesuffix(".jsonl").rstrip("/")
    if os.sep in path:
        found = (
            [path + ".jsonl"]
            if os.path.exists(path + ".jsonl") or os.path.isdir(path)
            else []
        )
    else:
        home = os.path.expanduser(os.environ.get("CLAUDE_CONFIG_DIR") or "~/.claude")
        found = glob.glob(
            os.path.join(
                glob.escape(home), "projects", "*", glob.escape(path) + ".jsonl"
            )
        )
        if not found:  # the start of an id is enough when one session has it
            found = glob.glob(
                os.path.join(
                    glob.escape(home), "projects", "*", glob.escape(path) + "*.jsonl"
                )
            )
            if len({os.path.basename(f) for f in found}) > 1:
                sys.exit(
                    f"{len({os.path.basename(f) for f in found})} sessions start with {path}: give more of the id"
                )
    return (
        found[0][: -len(".jsonl")]
        if found
        else sys.exit(f"no records of session {path}")
    )


def names_of(folder):
    names = {}
    for file in glob.glob(
        os.path.join(glob.escape(folder), "**", "agent-*.meta.json"), recursive=True
    ):
        try:
            names[os.path.basename(file)[: -len(".meta.json")]] = (
                json.load(open(file)).get("description") or ""
            )
        except (OSError, ValueError):
            pass
    return names


def session_calls(folder, since, until, pool):
    """The calls of a session and its helpers in a time, each counted once, the models without a price,
    the conversations that were at work before the time, and the chat's name and folder."""
    files = [folder + ".jsonl"] + [
        os.path.join(d, f)
        for d, _, fs in os.walk(folder)
        for f in fs
        if f.endswith(".jsonl")
    ]
    begun = datetime.fromisoformat(since + "+00:00").timestamp()
    # The main chat first, and results taken in this order: a call a helper's records repeat is counted as the chat's.
    files = sorted(
        (f for f in files if os.path.exists(f) and os.path.getmtime(f) >= begun),
        key=lambda f: (f != folder + ".jsonl", -os.path.getsize(f)),
    )
    ids, calls, unpriced, earlier, about = set(), [], collections.Counter(), set(), {}
    if folder + ".jsonl" not in files and os.path.exists(folder + ".jsonl"):
        about = about_of(folder + ".jsonl")  # the chat made no call in the time
    for part, missing, before, said in pool.imap(
        calls_of, [(f, since, until) for f in files]
    ):
        for (
            key,
            value,
        ) in said.items():  # the main chat's first, a helper's fills what it lacks
            about.setdefault(key, value)
        unpriced += missing
        earlier.add(before)
        for key, who, at, *rest in part:
            if key not in ids:
                ids.add(key)
                calls.append((at, who, *rest))
    calls.sort(key=lambda call: call[0])
    return calls, unpriced, earlier, about


def about_of(file):
    """The name a session was given and the folder it ran in, from its records."""
    about = {}
    with open(file, "rb") as lines:
        for line in lines:
            if b'"customTitle"' not in line and b'"cwd"' not in line:
                continue
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            if entry.get("customTitle"):
                about["title"] = entry["customTitle"]
            if entry.get("cwd"):
                about["cwd"] = entry["cwd"]
    return about


# The findings the check acts on, from a row of every_session.
FINDINGS = {
    "reload": lambda r: r["reload"] >= 0.15 * r["usd"],
    "large": lambda r: r["large"] > 0,
    "opus": lambda r: (r["dear"] or 0) >= 0.5,
    "cron": lambda r: sum(c["usd"] for c in r["cron"].values()) >= 0.15 * r["usd"],
}


def findings_of(row, least):
    """The findings of a session that spent at least `least` dollars in the time."""
    return [f for f, has in FINDINGS.items() if row["usd"] >= least and has(row)]


def told_in(path):
    """What the told file holds: {session: {finding: when it was told}}. Exits on a file it cannot read."""
    if not os.path.exists(path):
        return {}
    try:
        with open(path) as file:
            told = json.load(file)
    except (OSError, ValueError) as error:
        sys.exit(f"told file {path}: {error}")
    if not isinstance(told, dict):
        sys.exit(f"told file {path}: needs a JSON object of session ids")
    return told


def mark_told(path, sent, now):
    """Records {session: findings} as told now. Checks that overlap take turns."""
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path + ".lock", "w") as lock:
        if fcntl:
            fcntl.flock(lock, fcntl.LOCK_EX)  # held until the file is closed
        told = told_in(path)
        for session, findings in sent.items():
            told.setdefault(session, {}).update(dict.fromkeys(findings, now))
        written = f"{path}.{os.getpid()}"
        with open(written, "w") as file:
            json.dump(told, file)
        os.replace(written, path)


def sent_of(given):
    """{session: findings} from the --sent arguments, each SESSION:FINDING,FINDING."""
    sent = {}
    for text in given:
        session, _, findings = text.partition(":")
        findings = findings.split(",")
        if not session or not set(findings) <= FINDINGS.keys():
            sys.exit(
                f"--sent needs SESSION:FINDING,... of {', '.join(FINDINGS)}, not {text}"
            )
        sent[session] = findings
    return sent


def still_so(row, finding, told, least):
    """Whether a finding told at `told` holds for the calls the session made after it."""
    calls, name, zone, earlier, big, turns = row["all"]
    after = datetime.fromtimestamp(told, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
    later = [call for call in calls if call[0] > after]
    known = {*earlier, *(call[1] for call in calls if call[0] <= after)}
    return bool(later) and finding in findings_of(
        row_of(later, name, zone, known, big, turns), least
    )


def sort_findings(rows, least, told, now, hours=3):
    """Sets each row's findings: `held` were told in the last `hours`, `new` are to be told. One told before that
    counts again only for what the session did since. An idle session, whose chat's cache has expired, keeps them in
    `idle`: a message would make it load its whole memory again."""
    for row in rows:
        before = told.get(row["session"]) or {}
        row["held"], fresh = [], []
        for finding in findings_of(row, least):
            at = before.get(finding)
            if at is not None and now - at < hours * 3600:
                row["held"].append(finding)
            elif at is None or still_so(row, finding, at, least):
                fresh.append(finding)
        warm = row["expires"] and row["expires"].timestamp() > now
        row["new"], row["idle"] = (fresh, []) if warm else ([], fresh)


def scheduled(calls, name, turns):
    """{prompt: runs, dollars, last run} of the prompts a schedule sent to the main chat, from its calls. A call
    belongs to the prompt before it. Not counted: a run that made no call, the helpers
    that a run started, and what the chat did later when a run's background work ended."""
    found, turns, turn, last = {}, collections.deque(turns), None, None
    for at, who, _, _, dollars in calls:
        if who != name:
            continue
        while turns and turns[0][0] <= at:
            turn = turns.popleft()
        if turn is None or turn[1] is None:
            continue
        row = found.setdefault(turn[1], {"runs": 0, "usd": 0.0})
        row["runs"] += turn is not last
        row["usd"] += sum(dollars)
        row["last"] = last = turn
    return found


def row_of(calls, name, zone, earlier, big, turns=()):
    """What the check says of a session, from its calls."""
    found = analyse(calls, zone, earlier, name)
    days = found["days"]
    helpers = {k: v for k, v in found["helpers"].items() if k != name}
    # Helpers on a model priced like Opus or above (output at $20 a million or more): the share Sonnet could take.
    helper_usd = [
        (sum(dollars), PRICES[price_name(model)][4] >= 20)
        for _, who, model, _, dollars in calls
        if who != name
    ]
    spent = sum(u for u, _ in helper_usd)
    return {
        "last": calls[-1][0],
        "usd": sum(r["usd"] for r in days),
        "reload": sum(r["reload"] for r in days),
        "helper_reload": sum(v["reload"] for v in helpers.values()),
        "helpers": len(helpers),
        "dear": sum(u for u, dear in helper_usd if dear) / spent if spent else None,
        "large": sum(v["memory"] > big for v in helpers.values()),
        "memory": max(v["memory"] for v in found["helpers"].values()),
        "expires": found["expires"].get(name),
        "cron": scheduled(calls, name, turns),
    }


def every_session(since, until, zone, pool, big):
    """One row for each session on this machine with calls in the time, dearest first: the check."""
    home = os.path.expanduser(os.environ.get("CLAUDE_CONFIG_DIR") or "~/.claude")
    begun = datetime.fromisoformat(since + "+00:00").timestamp()
    rows, unpriced, models = [], collections.Counter(), set()
    for file in glob.glob(os.path.join(glob.escape(home), "projects", "*", "*.jsonl")):
        folder = file[: -len(".jsonl")]
        recent = os.path.getmtime(file) >= begun or any(
            os.path.getmtime(os.path.join(d, f)) >= begun
            for d, _, fs in os.walk(folder)
            for f in fs
            if f.endswith(".jsonl")
        )
        if not recent:
            continue
        calls, missing, earlier, about = session_calls(folder, since, until, pool)
        unpriced += missing
        models |= {call[2] for call in calls}
        if not calls:
            continue
        name, turns = os.path.basename(folder), about.get("turns") or []
        rows.append(
            {
                "session": name,
                "cwd": about.get("cwd") or os.path.basename(os.path.dirname(folder)),
                "title": about.get("title") or "",
                "asked": about.get("asked"),
                "all": (calls, name, zone, earlier, big, turns),
                **row_of(calls, name, zone, earlier, big, turns),
            }
        )
    return sorted(rows, key=lambda r: -r["usd"]), unpriced, models


def print_sessions(rows, zone):
    """The check's table: one line a session, and the findings the told file held back."""
    total, reload = sum(r["usd"] for r in rows), sum(r["reload"] for r in rows)
    print(
        f"${total:,.2f} at list price in {len(rows)} sessions, {100 * reload / (total or 1):.0f}% of it loading expired memories again"
    )
    print(
        "  dollars  reload  in helpers  helpers  on opus  large  memory  last call  new findings  session, its folder and name"
    )
    for r in rows:
        last = (
            datetime.fromisoformat(r["last"])
            .replace(tzinfo=timezone.utc)
            .astimezone(zone)
        )
        dear = f"{100 * r['dear']:6.0f}%" if r["dear"] is not None else "      -"
        print(
            f"  {r['usd']:7,.2f}  {100 * r['reload'] / (r['usd'] or 1):5.0f}%  {100 * r['helper_reload'] / (r['usd'] or 1):9.0f}%  {r['helpers']:7}  {dear}  {r['large']:5}  {r['memory'] / 1000:5.0f}k"
            f"  {last:%m-%d %H:%M}  {','.join(r['new']) or '-':12}  {r['session']}  {r['cwd']}  {r['title']}"
        )
    for kind, words in (
        ("held", "told in the last 3 hours, left out"),
        ("idle", "idle with an expired cache, for a person to look at"),
    ):
        some = [f"{r['session'][:8]} {','.join(r[kind])}" for r in rows if r[kind]]
        if some:
            print(f"{words}: {'; '.join(some)}")
    print("reach a session: claude --resume <id> in its folder")
    print_schedules(rows, total, zone)


def print_schedules(rows, total, zone):
    """The prompts that schedules sent, and the sessions that a program started 3 times or more with one prompt."""
    crons = [(r, *c) for r in rows for c in r["cron"].items()]
    if crons:
        print(
            "\nscheduled prompts: runs, share of the session's cost, last run, session, start of the prompt"
        )
    for r, prompt, c in sorted(crons, key=lambda c: -c[2]["usd"]):
        last = datetime.fromisoformat(c["last"][0]).replace(tzinfo=timezone.utc)
        print(
            f"  {c['runs']:4}  {100 * c['usd'] / (r['usd'] or 1):4.0f}%  {last.astimezone(zone):%m-%d %H:%M}  {r['session'][:8]}  {prompt}"
        )
    asked = collections.defaultdict(list)
    for r in rows:
        if r["asked"]:
            asked[r["asked"]].append(r)
    again = {prompt: some for prompt, some in asked.items() if len(some) >= 3}
    if again:
        print(
            "\nstarted by a program with one prompt: sessions, share of all cost here, largest memory, start of the prompt"
        )
    for prompt, some in sorted(
        again.items(), key=lambda i: -sum(r["usd"] for r in i[1])
    ):
        print(
            f"  {len(some):4}  {100 * sum(r['usd'] for r in some) / (total or 1):4.0f}%  {max(r['memory'] for r in some) / 1000:5.0f}k  {prompt}"
        )


def asked():
    """The command line."""
    ask = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ask.add_argument(
        "--session", help="id or folder; the session this runs in when left out"
    )
    ask.add_argument(
        "--all",
        action="store_true",
        help="every session on this machine, one line each (the check)",
    )
    ask.add_argument(
        "--watch",
        action="store_true",
        help="wait an hour, then look every 30 minutes, until another session has made a model call since --since (now) or a day has passed",
    )
    ask.add_argument("--hours", type=float, help="the last so many hours (24)")
    ask.add_argument("--since", help="a date or time in --zone, in place of --hours")
    ask.add_argument("--until", help="a date or time in --zone")
    ask.add_argument(
        "--zone", default="UTC", help="for days and hours, such as America/Los_Angeles"
    )
    ask.add_argument(
        "--runs",
        type=int,
        metavar="N",
        help="with --session: only the last N scheduled runs in the time and what they answered",
    )
    ask.add_argument(
        "--big",
        type=int,
        default=500_000,
        help="a memory over so many tokens is large (500000)",
    )
    ask.add_argument(
        "--repo",
        help="a git repository: changes landed a day on --branch, and dollars for each",
    )
    ask.add_argument("--branch", default="origin/main")
    ask.add_argument(
        "--told",
        help="a file of the findings each session was told; with --all, those told in the last 3 hours are left out",
    )
    ask.add_argument(
        "--sent",
        action="append",
        metavar="SESSION:FINDING,...",
        help="after a message arrived: record in the --told file that the session was told these, and stop",
    )
    ask.add_argument(
        "--least",
        type=float,
        default=1.0,
        help="with --all: a session with findings spent at least so many dollars in the time (1)",
    )
    ask.add_argument(
        "--out",
        help="a folder for hours.json, days.json, summary.json (no helper names in them)",
    )
    said = ask.parse_args()
    if said.sent and not said.told:
        ask.error("--sent needs --told FILE")
    return said


def price_file_of():
    """The price file: the one TOKEN_SPEND_PRICES names, else the usual one if it is there."""
    named = os.environ.get("TOKEN_SPEND_PRICES")
    path = os.path.expanduser(named or "~/.config/token-spend/prices.json")
    return path if named or os.path.exists(path) else None


def say_priced_by(models, price_file, local):
    """Prints which models the price file priced, and returns their names."""
    by_file = sorted({price_name(m) for m in models} & local.keys())
    if by_file:
        names = (
            f"{n} (as {local[n]})" if isinstance(local[n], str) else n for n in by_file
        )
        replaced = ", ".join(n for n in by_file if n in BUILT_IN)
        print(
            f"priced by {price_file}: {', '.join(names)}"
            + (f"; replacing the published price of {replaced}" if replaced else "")
        )
    return by_file


def without_price(unpriced):
    lines = ", ".join(f"{m} ({n} lines)" for m, n in unpriced.items())
    return f"NOT COUNTED, no price here: {lines}" if lines else ""


def window_of(said, zone):
    """The time asked about: since and until as UTC text, and its end."""

    def utc(text):
        then = datetime.fromisoformat(text)  # its own offset holds where it has one
        return (then if then.tzinfo else then.replace(tzinfo=zone)).astimezone(
            timezone.utc
        )

    form = "%Y-%m-%dT%H:%M:%S"
    end = utc(said.until) if said.until else datetime.now(timezone.utc)
    since = utc(said.since) if said.since else end - timedelta(hours=said.hours or 24)
    return since.strftime(form), end.strftime(form) if said.until else "9999", end


def worked_since(begun):
    """The sessions on this machine, but not the one this runs in, that made a model call since `begun`."""
    home = os.path.expanduser(os.environ.get("CLAUDE_CONFIG_DIR") or "~/.claude")
    since = datetime.fromtimestamp(begun, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
    projects = os.path.join(glob.escape(home), "projects", "*")
    worked = set()
    for file in glob.iglob(os.path.join(projects, "**", "*.jsonl"), recursive=True):
        # projects/<project>/<session>.jsonl, and its helpers' files under projects/<project>/<session>/
        inside = os.path.relpath(file, os.path.join(home, "projects")).split(os.sep)
        session = inside[1].removesuffix(".jsonl")
        if session in worked or session == os.environ.get("CLAUDE_CODE_SESSION_ID"):
            continue
        try:
            if os.path.getmtime(file) < begun:
                continue
            calls, unpriced, *_ = calls_of((file, since, "9999"))
        except FileNotFoundError:
            continue  # deleted while this looked
        if calls or unpriced:
            worked.add(session)
    return worked


def said_time(seconds):
    return datetime.fromtimestamp(int(seconds), timezone.utc).isoformat()


def watch(
    since=None, now=time.time, sleep=time.sleep, least=3600, every=1800, most=86400
):
    """Returns when another session has worked since `since` (now when left out): after `least` seconds, then looking
    every `every`, and after `most` whether one has or not. Prints what to run next, at the start too, for a watch
    that is stopped before its end."""
    begun = now()
    since = begun if since is None else since
    again = f"--all --since {said_time(since)}"
    print(f"watching; if this is stopped, check with: {again}", flush=True)
    sleep(least)
    while not (worked := worked_since(since)) and now() < begun + most:
        sleep(min(every, begun + most - now()))
    print(f"{len(worked) or 'no'} session{'' if len(worked) < 2 else 's'} worked")
    print(f"check again: {again}")


def count_landed(days, said, since, until):
    """Sets how many changes landed on each day."""
    log = subprocess.run(
        [
            "git",
            "-C",
            os.path.expanduser(said.repo),
            "log",
            said.branch,
            "--first-parent",
            f"--since={since}+00:00",
            "--date=format-local:%Y-%m-%d",
            "--format=%cd",
        ]
        + ([f"--until={until}+00:00"] if said.until else []),
        env={**os.environ, "TZ": said.zone},
        capture_output=True,
        text=True,
        check=True,
    )
    landed = collections.Counter(log.stdout.split())
    for row in days:
        row["landed"] = landed[row["day"]]


def write_tables(out, found, summary):
    """Writes hours.json, days.json and summary.json, dollars to the cent."""
    for name, value in (
        ("hours", found["hours"]),
        ("days", found["days"]),
        ("summary", [summary]),
    ):
        with open(os.path.join(out, name + ".json"), "w") as file:
            json.dump(
                [
                    {
                        k: round(v, 2) if isinstance(v, float) else v
                        for k, v in row.items()
                    }
                    for row in value
                ],
                file,
            )


def check(said, zone, pool, window, price_file, local):
    """Prints every session with its findings. Returns the exit code."""
    since, until, end = window
    rows, unpriced, models = every_session(since, until, zone, pool, said.big)
    told = told_in(os.path.expanduser(said.told)) if said.told else {}
    sort_findings(rows, said.least, told, end.timestamp())
    print_sessions(rows, zone)
    print(f"wait for the next check: --watch --since {said_time(end.timestamp())}")
    say_priced_by(models, price_file, local)
    if unpriced:
        print("\n" + without_price(unpriced))
    return 1 if unpriced else 0


def without_prices(said, zone):
    """Does what needs no prices: --sent, --watch and --runs. Returns whether that was asked."""
    if said.sent:
        now = datetime.now(timezone.utc).timestamp()
        mark_told(os.path.expanduser(said.told), sent_of(said.sent), now)
        return True
    if not said.watch and not said.runs:
        return False
    since, until, _ = window_of(said, zone)
    if said.watch:
        begun = datetime.fromisoformat(since + "+00:00").timestamp()
        watch(begun if said.since else None)
    else:
        chat = session_folder(said.session) + ".jsonl"
        print_runs(chat, since, until, zone, said.runs)
    return True


def main():
    said = asked()
    zone = ZoneInfo(said.zone)
    if without_prices(said, zone):
        return 0
    since, until, end = window_of(said, zone)
    price_file = price_file_of()
    local = prices_from(price_file) if price_file else {}
    install(local)
    with Pool(
        min(4, os.cpu_count() or 1), initializer=install, initargs=(local,)
    ) as pool:
        if said.all:
            return check(said, zone, pool, (since, until, end), price_file, local)
        folder = session_folder(said.session)
        calls, unpriced, earlier, _ = session_calls(folder, since, until, pool)
    missed = without_price(unpriced)
    if not calls:
        sys.exit(missed or "no calls in that time")
    main_name = os.path.basename(folder)
    found = analyse(calls, zone, earlier, main_name)
    total = sum(row["usd"] for row in found["days"])
    print(
        f"${total:,.2f} at list price, {len(calls):,} calls, {len(found['helpers'])} conversations"
    )
    for name in PARTS:
        spent = sum(row[name] for row in found["days"])
        print(f"  {100 * spent / (total or 1):3.0f}%  ${spent:,.2f}  {WORDS[name]}")
    print(
        "models: "
        + ", ".join(
            f"{m.removeprefix('claude-')} ${v:,.2f}"
            for m, v in sorted(found["models"].items(), key=lambda i: -i[1])
        )
    )
    by_file = say_priced_by(found["models"], price_file, local)
    peak, ended = found["peak"]
    if ended:
        print(
            f"dearest 60 minutes: ${peak:,.2f}, until {ended:%Y-%m-%d %H:%M} {said.zone}"
        )
    large = [
        row
        for who, row in found["helpers"].items()
        if row["memory"] > said.big and who != main_name
    ]
    print(
        f"helpers past {said.big:,} tokens: {len(large)} of {len(found['helpers'].keys() - {main_name})}, ${sum(row['usd'] for row in large):,.2f}"
    )
    if said.repo:
        count_landed(found["days"], said, since, until)
    print(
        "\nday         dollars  reload  helpers"
        + ("  landed  dollars each" if said.repo else "")
    )
    for row in found["days"]:
        each = (
            f"  {row['landed']:6}  {row['usd'] / row['landed']:12,.2f}"
            if row.get("landed")
            else ""
        )
        print(
            f"{row['day']}  {row['usd']:8,.0f}  {100 * row['reload'] / (row['usd'] or 1):5.0f}%  {row['helpers']:7}{each}"
        )
    names = names_of(folder)
    print(
        "\ndearest conversations (and any with a large memory): dollars, largest memory, memories loaded again, model most of it ran on"
    )
    dearest = sorted(found["helpers"].items(), key=lambda i: -i[1]["usd"])
    for who, row in dearest[:12] + [
        i for i in dearest[12:] if i[1]["memory"] > said.big
    ]:  # every large one is named
        print(
            f"  ${row['usd']:9,.2f}  {row['memory'] / 1000:5.0f}k  {row['reloads']:4.0f}  {price_name(row['model']) or row['model']:10}  {'the main chat' if who == main_name else names.get(who) or who}"
        )
    if missed:
        print("\n" + missed)
    if said.out:
        out = os.path.expanduser(said.out)
        os.makedirs(out, exist_ok=True)
        summary = {
            "usd": round(total, 2),
            "models_without_a_price": sorted(unpriced),
            "priced_by_file": {n: local[n] for n in by_file},
            "peak_usd": round(peak, 2),
            "peak_until": ended and ended.isoformat(),
            "large": len(large),
            "large_usd": round(sum(row["usd"] for row in large), 2),
            "conversations": len(found["helpers"]),
        }
        write_tables(out, found, summary)
        print(f"\nwrote hours.json, days.json and summary.json to {out}")
    return 1 if unpriced else 0


if __name__ == "__main__":
    sys.exit(main())
