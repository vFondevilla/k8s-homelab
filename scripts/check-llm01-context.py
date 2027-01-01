#!/usr/bin/env python3
"""Exercise Gufo's full context with synthetic logs. Run on an idle llm01."""

import argparse
import json
import time
import urllib.error
import urllib.request


CHAT = "/v1/chat/completions"
REFERENCE = "MANGO-71943-RIVER"


def request(url, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data, {"Content-Type": "application/json"})
    return urllib.request.urlopen(req, timeout=180)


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


def generate(url, body, expected):
    start = time.monotonic()
    stream = dict(body, stream=True, return_progress=True, stream_options={"include_usage": True})
    text = ""
    usage = {}
    report_at = 100000
    with request(url + CHAT, stream) as response:
        for line in response:
            if not line.startswith(b"data: ") or line.strip() == b"data: [DONE]":
                continue
            chunk = json.loads(line[6:])
            if "error" in chunk:
                raise RuntimeError(chunk["error"])
            progress = chunk.get("prompt_progress")
            if progress and progress["processed"] >= report_at:
                print(f'{progress["processed"]:,} tokens in {time.monotonic() - start:.1f}s', flush=True)
                report_at = (progress["processed"] // 100000 + 1) * 100000
            for choice in chunk["choices"]:
                text += choice["delta"].get("content") or ""
            usage = chunk.get("usage") or usage
    if not usage:
        raise RuntimeError("Gufo closed the stream without reporting usage")
    print(
        f'prompt={usage["prompt_tokens"]} cached={usage["cached_tokens"]} '
        f'output={usage["completion_tokens"]} elapsed={time.monotonic() - start:.2f}s',
        repr(text),
        flush=True,
    )
    if usage["prompt_tokens"] != expected or not text.strip():
        raise RuntimeError("Missing completion or unexpected prompt length")
    if body["max_tokens"] == 1 and usage["completion_tokens"] != 1:
        raise RuntimeError("Expected exactly one output token")
    return text


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default="http://llm01.fondevilla.io:8731")
    url = parser.parse_args().url.rstrip("/")
    props = read_json(url + "/props")
    context = props["default_generation_settings"]["n_ctx"]
    print(props["model_path"], context, props["total_slots"], flush=True)
    if any(slot["is_processing"] for slot in read_json(url + "/slots")):
        raise RuntimeError("Wait until Gufo is idle")

    # Use fixed-width log fields. Estimate the row count from Gufo's tokenizer.
    def row(i):
        return f"req={i:06d} GET /objects/{i % 997:03d} status=200 elapsed={i % 137:03d}ms\n"

    width = len(read_json(url + "/tokenize", {"content": row(0)})["tokens"])
    rows = [row(i) for i in range((context - 512) // width)]
    rows.insert(len(rows) // 10, f"\nAUDIT_RECORD maintenance_token={REFERENCE}\n\n")
    prompt = (
        "\nService logs\n" + "".join(rows)
        + "\nReturn only the maintenance_token from the AUDIT_RECORD."
    )
    messages = [{"role": "user", "content": prompt}]
    body = dict(
        model=props["model"], messages=messages, temperature=0, reasoning_effort="none", max_tokens=128
    )
    fit(url, body, context - 128)
    answer = generate(url, body, context - 128)

    # Continue the same conversation so the live slot can reuse the long prefix.
    messages.append({"role": "assistant", "content": answer})
    messages.append({"role": "user", "content": "\nReply with just the letter X."})
    body["max_tokens"] = 1
    fit(url, body, context - 1)
    generate(url, body, context - 1)
    fit(url, body, context)
    try:
        read_json(url + CHAT, body)
    except urllib.error.HTTPError as error:
        if error.code != 400 or json.load(error)["error"]["code"] != "context_length_exceeded":
            raise
        print(f"Gufo rejected {context:,} input tokens as expected")
    else:
        raise RuntimeError("Gufo accepted a prompt with no space for output")
    if answer.strip() != REFERENCE:
        raise RuntimeError("The retrieved reference was incorrect")


if __name__ == "__main__":
    main()
