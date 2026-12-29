---
name: token-spend
description: Find out what a Claude Code session and its helpers (subagents) cost at list price, and why, from the session's own records. Use when someone asks what a session or a day cost, why usage limits run out, how spend splits by model or helper, for a recurring check across every session on the machine, or for a page that explains an expensive day.
---

# Token spend

`scripts/token_spend.py` reads the token counts Claude Code keeps on this machine
(`~/.claude/projects/<project>/<session>.jsonl` and the helpers' files in the folder beside it), prices every call at
list price, and says where the money went. It sends nothing anywhere. It prints no message text apart from the first 60
characters of prompts that a schedule or a program sent, and with `--runs` the start of a scheduled run's answer; a
helper is named by the short description it was started with. Fees charged per search (web search) are not counted.

```sh
S=~/.claude/skills/token-spend/scripts/token_spend.py
python3 $S                                   # this session, the last 24 hours
python3 $S --hours 1                         # this session, the last hour
python3 $S --all --hours 24                  # every session on this machine, with its findings: the check
python3 $S --watch                           # wait until another session has worked: an hour at least, a day at most
python3 $S --session <id> --since 2026-01-05 --until 2026-01-06 --zone America/New_York \
  --repo ~/src/app --out /tmp/spend          # one day, dollars for each landed change, tables as JSON
```

A line starting `NOT COUNTED` (and exit 1) means a model has no price in the script:
add it from the [pricing page](https://platform.claude.com/docs/en/about-claude/pricing), or the total is too low.
Check the prices there before you quote a number: the script names the day they were read.

A model the pricing page does not list, such as an internal or preview build, goes in a price file on the machine:
`~/.config/token-spend/prices.json`, or the file that `TOKEN_SPEND_PRICES` names. An entry prices a model as a listed
one, `{"<model>": "opus-5-5"}`, or gives five prices in dollars per million tokens, `{"<model>": [4, 5, 8, 0.2, 20]}`
(new input, 5-minute cache write, 1-hour cache write, cache read, output). Keep such names out of anything you publish.
An entry with a listed name (`"opus-5-6": [...]`) replaces that price, for your own rates. The script prints every
price it took from the file and which listed prices it replaced.

`--session` takes a folder, a whole id, or the start of an id that only one session has.

**List price is a yardstick, not a bill.** On a subscription the thing that runs out is the usage limit. Say so
whenever you give someone a dollar figure, and say which sessions it covers: the script counts one.

## What the four kinds of cost mean

A helper keeps nothing between two steps. Everything it has read and done goes along again with each one.

| Kind | What it is | When it is large |
|---|---|---|
| Loading an expired memory again | the cached copy ran out while the helper waited, so all of it was written anew at full price | helpers wait on builds, reviews or each other for longer than the cache lasts; idle ones are woken for small remarks |
| Rereading memory at each step | the cached copy, read at a small fraction of the price | memories are large, or many small steps are taken with a large one |
| Reading something new | files, output and instructions seen for the first time | whole files, diffs or logs are printed |
| Writing | answers, code, commands | the part that is work |

A call counts as "loading again" when more than half of over 100,000 tokens had to be written to the cache, it was
not the conversation's first call, and it came longer after the conversation's last call than its cache lasts (5
minutes, or an hour for a 1-hour cache). A helper that reads one huge file after a long wait can be counted too.

## The recurring check

It runs as a job of the Claude Code session where the person asks for it: you read each result, judge it, message the
sessions that waste, and wait in a background command. It runs once a day while the other sessions are idle, and at
most once an hour while they work. Each check rereads this session's context, so a session with a small one is the
cheapest place for it. The script sees only the machine it runs on; for another one that ssh reaches, copy the script
there and run the same commands over ssh.

1. Run `--all --hours 24 --told ~/.config/token-spend/told-$(hostname -s).json`, so that a tool that syncs your home folder
   does not mix two machines' files. After a watch, use the `--since` it printed in place of `--hours 24`. Each line is one session: dollars, the share spent loading expired memories again and
   the part of it in helpers, helpers, the
   share of the helpers' cost on Opus or above, helpers past `--big`, the largest memory, the last call, and the
   session's id, folder and name. `new findings` names what to act on:

   | Finding | When | What to tell the session |
   |---|---|---|
   | `reload` | 15% or more of its cost went to loading expired memories again; `in helpers` is the part helpers caused, the rest is the main chat's | give a helper work that ends within 5 minutes of its last step, or keep the long wait in the parent; start a fresh helper for a small question; a longer cache for sessions started later |
   | `large` | a helper passed `--big` tokens | give a helper work counted in things it can see (diffs, files, steps), because it cannot see its own size; the parent runs `--session <id>` while helpers work, and asks one near 300,000 to commit, write down what is done, what is proven, what is next and which traps it met, and stop; a fresh one goes on from that note |
   | `opus` | half or more of the helpers' cost ran on Opus or above | start helpers that search, read, extract, run tests or summarize on Sonnet |
   | `cron` | the runs of scheduled prompts (`CronCreate`, `/loop`, wake-ups) are 15% or more of its cost | replace the prompt with a script that checks without a model, started as a background command, that exits when something changed; or run it less often, or in a session of its own with a small context |

2. Judge each one. A finding is a lead, not a verdict: run `--session <id>` with the same `--hours` or `--since`, see
   what the dearest helpers did and on which model, and drop it if no change would have saved the cost. Reviews that
   needed Opus are not waste, and neither is one reload after the person was away. For scheduled work, read what the
   last runs answered (`--session <id> --runs 20`): runs that keep saying that nothing changed are waste. Skip your own
   session's line.
3. Send each session whose waste you confirmed one message that names what you saw and the fixes that apply, and no
   other session: from a session on the same machine, or with `claude --resume <id>` in its folder. If you can't reach
   one, give the person its id and folder.
4. After a message arrived, run `--told ~/.config/token-spend/told-$(hostname -s).json --sent <id>:<finding>,<finding>`. A finding
   told in the last 3 hours is left out, and one told before that comes back only if the session's calls since then
   still show it.
5. Leave alone a session listed as idle with an expired cache: reading a message would load its whole memory again.
6. Tell the person one line: the reload share, which sessions were told what, what you dropped, and
   which are idle. If they set limits (dollars, or helpers that made a call in the window), say which were passed.
7. Start the `--watch --since <time>` line that step 1 printed as a background command and end the turn. It waits an
   hour, then looks every 30 minutes, and returns when another session has made a model call or a day has passed.
   Go back to step 1 with the `--since` it printed.

Under the table, `scheduled prompts` lists each prompt with its runs and share, and `started by a program with one
prompt` lists sessions that `claude -p` or the Agent SDK started 3 times or more. Those have no session to message: tell
the person what starts them (`crontab -l`, `systemctl --user list-timers`, `launchctl list`) and what you would change.

Your own conversation counts too: join calls, and don't answer a notice that changes nothing.

## What brings the cost down

In the order that paid off when a session ran at hundreds of dollars an hour for three days:

- **A longer cache** where helpers wait a lot. An hour's copy costs more to write than five minutes' (twice the input
  price against 1.25 times), and is far cheaper than loading a large memory again.
- **A limit on memory.** In that session 8 % of the helpers grew past 500,000 tokens and made up 64 % of what helpers
  cost, half of them within three hours. A check like this one finds such a helper late, so put it in the brief: search for the
  function and print about 40 lines, send long output to a file, stop after a set number of files or changes. A limit
  in tokens does not work there: a helper cannot see its own size.
- **Fewer at once.** Helpers that wait for the same machines let each other's memories expire.
- **A model named for every helper.** With none named by the call, its agent type or a setting, it runs on the
  session's own, often the dearest. When the `on opus` share is high, start the helpers that search, read files,
  extract or summarize on Sonnet (`model: "sonnet"` in the call) and keep Opus for design, review and hard code.
- **One message in place of three** to an idle helper. A small question goes to a fresh one.

Judge it by dollars for each landed change (`--repo`), not by dollars alone: that number went from 94 to 13. Changes
differ in size, so read it over days.

## A page that explains an expensive day

Run with `--out`, then build the page from `hours.json`, `days.json` and `summary.json`. What readers needed:

- first the dearest 60 minutes, and the same number for an ordinary day beside it;
- a bar for each hour, stacked by the four kinds, with the expired memories in the colour that stands out;
- what went wrong, a short paragraph for each cause with its own number, then what was changed;
- what is still not good, in the same plain words.

Look each cause up in the records before you write it down. In the case above the notes said that helpers had "lived
for days"; the records showed about three hours, and memories that grew too fast. The tables hold no helper names; the printed
list does, so read it before you share it.
