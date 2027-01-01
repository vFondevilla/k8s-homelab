#!/usr/bin/env python3
"""Exercise Gufo's full context with synthetic logs. Run on an idle llm01."""

import argparse
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
import json
import secrets
import time
import urllib.error
import urllib.request


CHAT = "/v1/chat/completions"


def request(url, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data, {"Content-Type": "application/json"})
    # A stream may wait behind another slot's long prefill before its first event.
    timeout = 1800 if body and body.get("stream") else 180
    return urllib.request.urlopen(req, timeout=timeout)


def read_json(url, body=None):
    with request(url, body) as response:
        return json.load(response)


def fit(url, body, target):
    # Count the actual template, including any assistant and reasoning markers.
    # Qwen tokenizes each " ok" as one token. Check again after padding.
    message = body["messages"][-1]
    original = message["content"]
    padding = 0
    for _ in range(3):
        message["content"] = " ok" * padding + original
        count = read_json(url + CHAT + "/input_tokens", body)["input_tokens"]
        if count == target:
            return
        padding += target - count
        if padding < 0:
            break
    raise RuntimeError(f"Could not fit {target} tokens, got {count}")


def generate(url, body, expected, session):
    start = time.monotonic()
    stream = dict(body, stream=True, return_progress=True, stream_options={"include_usage": True})
    text = ""
    usage = {}
    report_at = 50000
    with request(url + CHAT, stream) as response:
        for line in response:
            if not line.startswith(b"data: ") or line.strip() == b"data: [DONE]":
                continue
            chunk = json.loads(line[6:])
            if "error" in chunk:
                raise RuntimeError(chunk["error"])
            progress = chunk.get("prompt_progress")
            if progress and progress["processed"] >= report_at:
                elapsed = time.monotonic() - start
                print(f'[{session}] {progress["processed"]:,} tokens in {elapsed:.1f}s', flush=True)
                report_at = (progress["processed"] // 50000 + 1) * 50000
            for choice in chunk["choices"]:
                text += choice["delta"].get("content") or ""
            usage = chunk.get("usage") or usage
    if not usage:
        raise RuntimeError("Gufo closed the stream without reporting usage")
    print(
        f'[{session}] prompt={usage["prompt_tokens"]} cached={usage["cached_tokens"]} '
        f'output={usage["completion_tokens"]} elapsed={time.monotonic() - start:.2f}s',
        repr(text),
        flush=True,
    )
    if usage["prompt_tokens"] != expected or not text.strip():
        raise RuntimeError("Missing completion or unexpected prompt length")
    return text, usage["completion_tokens"]


def batch(url, bodies, target, *, fill=False):
    # Fit all prompts before dispatch so no request starts during token counting.
    for body in bodies:
        fit(url, body, target)
    start = time.monotonic()
    peak = 0
    with ThreadPoolExecutor(max_workers=len(bodies)) as pool:
        jobs = [pool.submit(generate, url, body, target, i) for i, body in enumerate(bodies, 1)]
        # Check overlap on the server. An open client stream can still be queued.
        while peak < len(jobs):
            if wait(jobs, timeout=0.1, return_when=FIRST_COMPLETED).done:
                break
            active = sum(
                slot["is_processing"] and slot["n_prompt_tokens"] == target
                for slot in read_json(url + "/slots")
            )
            peak = max(peak, active)
        results = [job.result() for job in jobs]
    elapsed = time.monotonic() - start
    print(f"Batch took {elapsed:.2f}s, observed {peak} active slots", flush=True)
    if len(jobs) > 1 and peak < len(jobs):
        raise RuntimeError("Could not verify simultaneous processing in all requested slots")
    if fill and any(n != body["max_tokens"] for (_, n), body in zip(results, bodies)):
        raise RuntimeError("A completion ended before filling its window")
    return [text for text, _ in results]


def log_request(url, model, context, session, reference):
    # Vary each log and its early prefix to exercise independent cache entries.
    def row(i):
        return f"req={i:06d} GET /objects/{i % 997:03d} status=200 elapsed={i % 137:03d}ms\n"

    width = len(read_json(url + "/tokenize", {"content": row(0)})["tokens"])
    rows = [row(i + session * 10000) for i in range((context - 512) // width)]
    rows.insert(len(rows) // 10, f"\nAUDIT_RECORD maintenance_token={reference}\n\n")
    prompt = (
        f"\nService logs {session} {secrets.token_hex(4)}\n" + "".join(rows)
        + "\nReturn only the maintenance_token from the AUDIT_RECORD."
    )
    return dict(
        model=model, messages=[{"role": "user", "content": prompt}],
        temperature=0, reasoning_effort="none", max_tokens=128,
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default="http://llm01.fondevilla.io:8731")
    parser.add_argument("--sessions", type=int, default=1, help="concurrent full windows to test")
    args = parser.parse_args()
    url = args.url.rstrip("/")
    props = read_json(url + "/props")
    context = props["default_generation_settings"]["n_ctx"]
    print(props["model_path"], context, props["total_slots"], flush=True)
    if not 1 <= args.sessions <= props["total_slots"]:
        parser.error("--sessions must be between 1 and the number of Gufo slots")
    if any(slot["is_processing"] for slot in read_json(url + "/slots")):
        raise RuntimeError("Wait until Gufo is idle")

    references = [f"MANGO-{71943 + i}-RIVER" for i in range(args.sessions)]
    bodies = [
        log_request(url, props["model"], context, i, ref) for i, ref in enumerate(references)
    ]
    answers = batch(url, bodies, context - 128)
    if [answer.strip() for answer in answers] != references:
        raise RuntimeError("The retrieved references were incorrect")

    # Reuse each long prefix. Longer continuations keep the slots decoding together.
    output = 64 if args.sessions > 1 else 1
    instruction = (
        "Count from 1 to 100, one number per line."
        if output > 1 else "Reply with just the letter X."
    )
    for body, answer in zip(bodies, answers):
        body["messages"].append({"role": "assistant", "content": answer})
        body["messages"].append({"role": "user", "content": "\n" + instruction})
        body["max_tokens"] = output
    batch(url, bodies, context - output, fill=True)

    body = bodies[0]
    body["max_tokens"] = 1
    fit(url, body, context)
    try:
        read_json(url + CHAT, body)
    except urllib.error.HTTPError as error:
        if error.code != 400 or json.load(error)["error"]["code"] != "context_length_exceeded":
            raise
        print(f"Gufo rejected {context:,} input tokens as expected")
    else:
        raise RuntimeError("Gufo accepted a prompt with no space for output")


if __name__ == "__main__":
    main()
