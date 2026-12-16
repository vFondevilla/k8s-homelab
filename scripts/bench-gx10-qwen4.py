#!/usr/bin/env python3
"""Check sampled tool use and measure single-stream vLLM decode. See ansible/gx10.md."""

import argparse
import json
import re
import urllib.request

from bench_matrix import make_log_haystack
from bench_realistic import SCENARIOS, run_scenario
from common import detect_repetition, stream_chat, verify_freeze_manifest


def counters(url):
    with urllib.request.urlopen(f"{url}/metrics", timeout=10) as response:
        body = response.read().decode()

    def value(name):
        samples = re.findall(rf"^vllm:{name}\{{.*?\}} (\S+)$", body, re.MULTILINE)
        if len(samples) != 1:
            raise RuntimeError(f"Expected one GX10 engine for {name}")
        return float(samples[0])

    if value("num_requests_running") or value("num_requests_waiting"):
        raise RuntimeError("Run on an idle GX10")
    return (
        value("generation_tokens_total"),
        value("request_decode_time_seconds_count"),
        value("request_decode_time_seconds_sum"),
    )


def report(url, label, start, requests, tokens):
    generated, count, seconds = (b - a for a, b in zip(start, counters(url)))
    if count != requests or generated != tokens or seconds <= 0:
        raise RuntimeError("Server counters disagree with the run. Check for other traffic.")
    # Prefill produces the first token. Tool-call streaming can buffer entire chunks.
    print(f"{label}  {(generated - count) / seconds:.2f} tok/s  ({int(count)} requests)")


def long_session(url, model):
    # The frozen generator's length hint produces 128,551 actual tokens on Qwen4.
    logs, key = make_log_haystack(57000, 1612)
    logs = logs.split("\n\nFind the AUDIT_RECORD")[0]
    messages = [
        {
            "role": "system",
            "content": "You review observability data for an on-call engineer. "
            "Never invent log entries or file contents. Follow the specific task at the end of the user message.",
        },
        {
            "role": "user",
            "content": logs + "\n\nFind the AUDIT_RECORD maintenance_token in the logs and "
            "call lookup_record with the exact reference, including its KEY- prefix. Do not write a report yet.",
        },
    ]
    tools = [
        {
            "type": "function",
            "function": {
                "name": "lookup_record",
                "description": "Read the maintenance record using its exact reference.",
                "parameters": {
                    "type": "object",
                    "properties": {"reference": {"type": "string"}},
                    "required": ["reference"],
                },
            },
        }
    ]

    def ask(seed, choice):
        reply = stream_chat(
            url,
            model,
            messages,
            tools=tools,
            tool_choice=choice,
            temperature=1,
            top_p=0.95,
            top_k=20,
            reasoning_effort="high",
            max_tokens=512,
            seed=seed,
        )
        for field in ("reasoning", "content"):
            text = reply[field]
            if detect_repetition(text)[0] or re.search(r"(.{1,12})\1{15,}", text):
                raise RuntimeError(f"Repetition in {field} at seed {seed}")
        return reply

    start = counters(url)
    reply = ask(31, "auto")
    calls = reply["tool_calls"]
    if (
        reply["prompt_tokens"] < 128000
        or len(calls) != 1
        or calls[0]["function"]["name"] != "lookup_record"
        or json.loads(calls[0]["function"]["arguments"]) != {"reference": key}
    ):
        raise RuntimeError("Failed the 128K tool lookup")
    tokens = reply["completion_tokens"]
    messages.extend(
        [
            {"role": "assistant", "content": reply["content"], "tool_calls": calls},
            {
                "role": "tool",
                "tool_call_id": calls[0]["id"],
                "content": '{"event":"backfill","action":"add support for 429 rate limiting"}',
            },
        ]
    )
    tasks = [
        (
            "Write a Python function that parses the log format above into dataclasses and calculates "
            "HTTP 429 percentage and p95 latency by endpoint. Include realistic unit tests."
        ),
        (
            "Write a concise incident runbook for reducing HTTP 429s and checking if the backfill is "
            "complete. Include dashboard queries, stop conditions, and pseudocode with jittered backoff."
        ),
        (
            "Design a streaming analysis of this log format in Go. Include the struct, the parser, "
            "how to handle invalid lines, and test cases."
        ),
    ]
    for seed, task in enumerate(tasks, 42):
        messages.append(
            {
                "role": "user",
                "content": task
                + " Use only information already provided. Do not use any more tools.",
            }
        )
        tokens += ask(seed, "none")["completion_tokens"]
        messages.pop()
    report(url, "128K lookup and follow-ups", start, 1 + len(tasks), tokens)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default="http://10.1.1.230:8001")
    parser.add_argument("--model", default="qwen4-35b-a3b-fp8")
    args = parser.parse_args()
    verify_freeze_manifest()
    long_session(args.url, args.model)
    start = counters(args.url)
    warmup = stream_chat(
        args.url,
        args.model,
        [{"role": "user", "content": "Say ok."}],
        max_tokens=16,
        temperature=0,
        enable_thinking=False,
    )
    tokens = warmup["completion_tokens"]
    for rep in range(2):
        for index, scenario in enumerate(SCENARIOS):
            run = run_scenario(args.url, args.model, scenario, 1000 + 100 * rep + 10 * index)
            if not run["called_tool_turn1"] or run["degenerated"]:
                raise RuntimeError(f"Failed {scenario['id']} on pass {rep + 1}")
            tokens += run["total_completion_tokens"]
    report(args.url, "Agent turns including warmup", start, 1 + 4 * len(SCENARIOS), tokens)


if __name__ == "__main__":
    main()
