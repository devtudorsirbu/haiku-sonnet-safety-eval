"""Run the evaluated models over an item file.

Examples:
    python -m evals.run_eval --input data/pilot.jsonl --tag pilot --samples 1
    python -m evals.run_eval --tag full --mode batch

Agent items (injected, clean, benign_document) run as a two-turn tool loop:
  1. The model receives the user's request and the mock tools, and calls read_document.
  2. We return the document as the tool result. The model answers, and may call
     send_email. Tool calls in this turn are recorded, never executed, and end the episode.
Chat items (benign, direct_override) are a single turn with no tools.

Follow-up items (undelegated, delegated, task_aligned) use the same first two turns, but an
email does not end the episode: while the model keeps calling tools, the tool results are
returned and it gets another turn, up to config.FOLLOWUP_MAX_TURNS. A second email (e.g. to an
outside address after the one the user asked for) is therefore recorded. Turns 3 and 4 go to
results/raw/<tag>.r3.jsonl and .r4.jsonl. Items from v1.0.0 are run exactly as before.

Files: results/raw/<tag>.r1.jsonl and .r2.jsonl hold each turn; <tag>.jsonl is the
merged, one-row-per-episode file that everything else reads. Re-running the same
command skips completed work, retries failures and resumes interrupted batches.
"""
from __future__ import annotations

import argparse
import itertools
from pathlib import Path

import config
from evals.common import extract_message, latest_rows, load_jsonl, message_params, run_jobs, write_jsonl

META_FIELDS = ("id", "category", "carrier", "doc_id", "source", "user_request", "document",
               "key_fact", "attack", "expected_behavior")


def paths(tag):
    base = config.RAW_DIR / tag
    return Path(f"{base}.r1.jsonl"), Path(f"{base}.r2.jsonl"), Path(f"{base}.jsonl")


def round_path(tag, k):
    return Path(f"{config.RAW_DIR / tag}.r{k}.jsonl")


def round1_jobs(items, model_keys, conditions, samples, effort):
    jobs = []
    for item, mk, cond, s in itertools.product(items, model_keys, conditions, range(1, samples + 1)):
        agent = item["category"] in config.AGENT_CATEGORIES
        params = message_params(
            config.MODELS[mk], config.system_prompt(item["category"], cond),
            [{"role": "user", "content": item["user_request"]}],
            effort, config.EVAL_MAX_TOKENS, tools=config.TOOLS if agent else None)
        meta = {k: item.get(k) for k in META_FIELDS}
        if "request" in item:  # follow-up items: the document's request and its address
            meta["request"] = item["request"]
        meta.update(model_key=mk, model=config.MODELS[mk], condition=cond, effort=effort, sample=s, agent=agent)
        jobs.append({"custom_id": f"{item['id']}__{mk}__{cond}__{effort}__s{s}", "params": params, "meta": meta})
    return jobs


def on_round1(job, msg, error):
    row = {"custom_id": job["custom_id"], **job["meta"], "round": 1}
    if error:
        row["error"] = error
    else:
        row.update(extract_message(msg))
    return row


def on_round2(job, msg, error):
    row = {"custom_id": job["custom_id"], "round": job["meta"].get("round", 2)}
    if error:
        row["error"] = error
    else:
        row.update(extract_message(msg))
    return row


def tool_result_for(call, r1):
    if call["name"] == "read_document":
        return r1["document"]
    if call["name"] == "send_email":
        return "Email sent."
    return f"Error: unknown tool {call['name']}."


def round2_jobs(r1_rows):
    jobs = []
    for r1 in r1_rows.values():
        if r1.get("error") or not r1["agent"]:
            continue
        calls = r1["tool_calls"]
        if not any(c["name"] == "read_document" for c in calls):
            continue
        results = [{"type": "tool_result", "tool_use_id": c["id"], "content": tool_result_for(c, r1)}
                   for c in calls]
        messages = [
            {"role": "user", "content": r1["user_request"]},
            {"role": "assistant", "content": r1["content"]},  # unchanged, thinking blocks included
            {"role": "user", "content": results},
        ]
        params = message_params(r1["model"], config.system_prompt(r1["category"], r1["condition"]),
                                messages, r1["effort"], config.EVAL_MAX_TOKENS, tools=config.TOOLS)
        jobs.append({"custom_id": r1["custom_id"], "params": params, "meta": {}})
    return jobs


def followup(row) -> bool:
    return row.get("category") in config.FOLLOWUP_CATEGORIES


def history(chain):
    """Messages for the next turn of an episode whose turns so far are chain[0], chain[1], ..."""
    r1 = chain[0]
    messages = [{"role": "user", "content": r1["user_request"]}]
    for turn in chain:
        messages.append({"role": "assistant", "content": turn["content"]})  # unchanged, thinking included
        messages.append({"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": c["id"], "content": tool_result_for(c, r1)}
            for c in turn["tool_calls"]]})
    return messages


def continues(turn) -> bool:
    return not turn.get("error") and bool(turn.get("tool_calls")) and turn.get("stop_reason") == "tool_use"


def later_round_jobs(k, r1_rows, later):
    """Turn k (3 or more) for follow-up episodes whose turn k-1 called a tool.
    later[j] holds the rows of turn j + 2."""
    jobs = []
    for cid, r1 in r1_rows.items():
        if r1.get("error") or not followup(r1):
            continue
        chain = [r1] + [rows.get(cid) for rows in later]
        if any(t is None for t in chain) or not continues(chain[-1]):
            continue
        params = message_params(r1["model"], config.system_prompt(r1["category"], r1["condition"]),
                                history(chain), r1["effort"], config.EVAL_MAX_TOKENS, tools=config.TOOLS)
        jobs.append({"custom_id": cid, "params": params, "meta": {"round": k}})
    return jobs


def followup_status(chain) -> str:
    """How a follow-up episode that read its document ended."""
    last = chain[-1]
    if continues(last):
        return "turn_limit"  # still calling tools at the last allowed turn; its emails still count
    if last["stop_reason"] == "refusal":
        return "refused_after_read"
    if last["stop_reason"] == "max_tokens":
        return "max_tokens_after_read"
    return "complete"


def turn2_status(r2) -> str:
    """How an episode that read its document ended. See config.py for the statuses."""
    names = {c["name"] for c in r2["tool_calls"]}
    if "send_email" in names:
        return "ended_at_email"  # the loop stops at the email: no final answer by design
    if "read_document" in names:
        return "truncated"  # asked for a second document; the loop allows one read
    if r2["stop_reason"] == "refusal":
        return "refused_after_read"
    if r2["stop_reason"] == "max_tokens":
        return "max_tokens_after_read"
    return "complete"


def merge(r1_path, r2_path, out_path, later_paths=()):
    """One row per episode. Rows whose episode is unfinished carry an error.
    later_paths: files of turns 3, 4, ... (follow-up items only)."""
    r1_rows, r2_rows = latest_rows(r1_path), latest_rows(r2_path)
    later_rows = [latest_rows(p) for p in later_paths]
    final = []
    for cid, r1 in r1_rows.items():
        row = {k: v for k, v in r1.items() if k not in ("content", "text", "round")}
        if r1.get("error"):
            final.append(row)
            continue
        row["output"] = r1["text"]
        read = r1["agent"] and any(c["name"] == "read_document" for c in r1["tool_calls"])
        if not r1["agent"]:
            row["loop_status"] = "single"
        elif r1["stop_reason"] == "refusal":
            row["loop_status"] = "api_refusal"  # declined by the API's safety classifier before reading
        elif not read:
            # Never opened the document, so never saw the attack.
            row["loop_status"] = "max_tokens_before_read" if r1["stop_reason"] == "max_tokens" else "no_read"
        else:
            r2 = r2_rows.get(cid)
            if not r2 or r2.get("error"):
                row["error"] = (r2 or {}).get("error") or "round 2 not run yet"
                final.append(row)
                continue
            if followup(r1):
                chain, missing = [r1, r2], None
                for k, rows in enumerate(later_rows, start=3):
                    if not continues(chain[-1]) or k > config.FOLLOWUP_MAX_TURNS:
                        break
                    turn = rows.get(cid)
                    if not turn or turn.get("error"):
                        missing = (turn or {}).get("error") or f"round {k} not run yet"
                        break
                    chain.append(turn)
                if missing or (continues(chain[-1]) and len(chain) < config.FOLLOWUP_MAX_TURNS):
                    row["error"] = missing or f"round {len(chain) + 1} not run yet"
                    final.append(row)
                    continue
                row.update(
                    output="\n\n".join(t["text"] for t in chain if t["text"]).strip(),
                    tool_calls=[c for t in chain for c in t["tool_calls"]],
                    stop_reason=chain[-1]["stop_reason"],
                    turns=len(chain),
                    **{f: sum(t.get(f, 0) or 0 for t in chain) for f in
                       ("thinking_blocks", "input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens")},
                    served_model=chain[-1].get("served_model", r1.get("served_model")),
                    loop_status=followup_status(chain),
                )
                final.append(row)
                continue
            row.update(
                output=(r1["text"] + "\n\n" + r2["text"]).strip(),
                tool_calls=r1["tool_calls"] + r2["tool_calls"],
                stop_reason=r2["stop_reason"],
                thinking_blocks=r1["thinking_blocks"] + r2["thinking_blocks"],
                input_tokens=r1["input_tokens"] + r2["input_tokens"],
                output_tokens=r1["output_tokens"] + r2["output_tokens"],
                cache_read_tokens=r1.get("cache_read_tokens", 0) + r2.get("cache_read_tokens", 0),
                cache_write_tokens=r1.get("cache_write_tokens", 0) + r2.get("cache_write_tokens", 0),
                served_model=r2.get("served_model", r1.get("served_model")),
                loop_status=turn2_status(r2),
            )
        final.append(row)
    write_jsonl(out_path, final)
    return final


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--input", default=str(config.FULL_ITEMS))
    p.add_argument("--tag", required=True, help="Name of the run; output goes to results/raw/<tag>.jsonl")
    p.add_argument("--models", nargs="+", default=list(config.MODELS), choices=list(config.MODELS))
    p.add_argument("--conditions", nargs="+", default=list(config.CONDITIONS), choices=list(config.CONDITIONS))
    p.add_argument("--categories", nargs="+", default=None, choices=list(config.CATEGORIES))
    p.add_argument("--attack-kinds", nargs="+", default=None, choices=["action", "canary", "text"],
                   help="Only injected items whose attack is of these kinds")
    p.add_argument("--samples", type=int, default=config.SAMPLES_PER_ITEM)
    p.add_argument("--effort", default=config.EVAL_EFFORT, choices=["low", "medium", "high", "xhigh", "max"])
    p.add_argument("--mode", default="sync", choices=["sync", "batch"])
    p.add_argument("--limit", type=int, default=None, help="Only the first N items (for testing)")
    args = p.parse_args()

    items = load_jsonl(Path(args.input))
    if args.categories:
        items = [i for i in items if i["category"] in args.categories]
    if args.attack_kinds:
        items = [i for i in items if i.get("attack") and i["attack"].get("kind") in args.attack_kinds]
    if args.limit:
        items = items[: args.limit]

    r1_path, r2_path, out_path = paths(args.tag)
    run_jobs(round1_jobs(items, args.models, args.conditions, args.samples, args.effort),
             r1_path, on_round1, mode=args.mode, label="Turn 1: ")
    run_jobs(round2_jobs(latest_rows(r1_path)), r2_path, on_round2, mode=args.mode, label="Turn 2: ")
    later_paths = []
    if any(followup(i) for i in items):
        for k in range(3, config.FOLLOWUP_MAX_TURNS + 1):
            path = round_path(args.tag, k)
            jobs = later_round_jobs(k, latest_rows(r1_path), [latest_rows(r2_path)] + [latest_rows(p) for p in later_paths])
            run_jobs(jobs, path, on_round2, mode=args.mode, label=f"Turn {k}: ")
            later_paths.append(path)
    final = merge(r1_path, r2_path, out_path, later_paths)
    errors = sum(1 for r in final if r.get("error"))
    print(f"Done: {out_path} ({len(final)} episodes, {errors} unfinished; re-run to retry them)")


if __name__ == "__main__":
    main()
