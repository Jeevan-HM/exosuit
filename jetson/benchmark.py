"""Time a llama-server on exosuit requests. Standard library only; works on Python 3.6 (JetPack 4).

Scenarios:
  cold     every request is processed from scratch, as if it were the first one
  session  one device context is reused, so only the new request has to be read

--short makes the application write the fixed parts of an answer (context_id, state_version,
message) and stops the model as soon as its decision is complete.

--guided goes further: the application also writes every part of the decision that has only one
possible continuation, so the model is asked only for its choices (status, setting, value, question).

Nothing here applies an edit or talks to the exosuit.
"""

import argparse
import json
import os
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor


def render(messages):
    """Phi-4-mini chat format, identical to the adapter's chat_template.jinja."""
    return "".join("<|%s|>%s<|end|>" % (m["role"], m["content"]) for m in messages) + "<|assistant|>"


# The fixed wording used in the training data; the application adds it in --short mode.
MESSAGES = {
    "propose_update": "Proposed change for therapist review; nothing has been applied.",
    "clarify": "The request needs clarification before proposing an edit.",
    "unsupported": "This operation is outside the current device capabilities or configured limits; "
                   "no edit is proposed.",
    "pause_request": "Use the application's direct stop/pause control; no parameter edit is proposed.",
    "read_state": "Request the current settings from the application.",
}
# These three never carry edits or a question, so the status is the whole decision.
STATUS_ONLY = ("unsupported", "pause_request", "read_state")
SHORT_STOPS = [status + '"' for status in STATUS_ONLY] + ["}]", ', "message"']


def short_prefix(messages):
    """Start of the answer, copied from the trusted context instead of generated."""
    context = json.loads(messages[0]["content"].split("TRUSTED_DEVICE_CONTEXT:\n", 1)[1])
    return '{"context_id": %s, "state_version": %d, "status": "' % (
        json.dumps(context["context_id"]), context["state_version"])


def complete_short(prefix, text, stop):
    """Rebuild the full JSON answer. Anything unexpected is returned as is, so it fails validation."""
    if stop == "}]":
        text += '}], "question": null'
    elif stop in SHORT_STOPS[:len(STATUS_ONLY)]:
        text += stop + ', "changes": [], "question": null'
    elif stop != ', "message"':
        return prefix + text
    try:
        answer = json.loads(prefix + text + "}")
        answer["message"] = MESSAGES[answer["status"]]
    except (ValueError, KeyError):
        return prefix + text
    return json.dumps(answer)


# Every clarification question in the training data. {} is a pressure channel.
QUESTIONS = [
    "Do you mean that amount in psi?",
    "This setting uses psi. What value in psi do you want?",
    "No change is proposed. Is there another adjustment you want?",
    "Do you mean extension pressure or flexion pressure?",
    "Which setting should change, in which direction, and by how much?",
    "One change has no amount. How much should it be, in psi or approved steps?",
    "What specific setting change would you like to try?",
    "Do you mean percentage points of the gait cycle, or a relative percent change?",
    "Percent of what? Please give the change in psi.",
    "Flexion pressure is already at that value. Did you want a different value?",
    "Extension pressure is already at that value. Did you want a different value?",
] + [text.format(channel) for channel in ("flexion pressure", "extension pressure") for text in (
    "How much should {} change, in psi or approved steps?",
    "Should {} go up or down?",
    "Those directions conflict. Should {} go up or down?",
)]


class Unexpected(Exception):
    """The model wrote something outside the known choices."""


class Guide:
    """One guided answer: `text` grows from the model's choices and the parts the app fills in."""

    def __init__(self, url, prompt, prefix, cache, timeout):
        self.url, self.prompt, self.text, self.cache, self.timeout = url, prompt, prefix, cache, timeout
        self.timing = {"prompt_n": 0, "prompt_ms": 0.0, "predicted_n": 0, "predicted_ms": 0.0}

    def generate(self, tokens, stop=()):
        reply = post(self.url + "/completion", {
            "prompt": self.prompt + self.text, "n_predict": tokens, "temperature": 0,
            "cache_prompt": self.cache, "stop": list(stop)}, self.timeout)
        self.cache = True  # later steps always continue this answer
        for key in self.timing:
            self.timing[key] += reply["timings"][key]
        return reply["content"], reply.get("stopping_word", "")

    def choose(self, options):
        """Let the model pick one of `options`, asking only where they differ."""
        start, written = self.text, ""
        while True:
            left = [option for option in options if option.startswith(written)]
            if not left:
                raise Unexpected()
            if len(left) == 1:
                self.text = start + left[0]
                return left[0]
            shared = os.path.commonprefix(left)
            if len(shared) > len(written) and " " in shared[len(written):]:
                # Stop before the last space: a word and the space before it form one token.
                written = shared[:shared.rindex(" ")]
            self.text = start + written
            token = self.generate(1)[0]
            if not token:
                raise Unexpected()
            written += token


def guided_answer(url, messages, cache, max_tokens, timeout):
    """Return (answer JSON, timings), asking the model only for its choices."""
    parameters = json.loads(messages[0]["content"].split("TRUSTED_DEVICE_CONTEXT:\n", 1)[1])["parameters"]
    prefix = short_prefix(messages)
    guide = Guide(url, render(messages), prefix, cache, timeout)
    try:
        status = guide.choose(sorted(MESSAGES))
        guide.text += '", "changes": ['
        question = None
        if status == "propose_update":
            names = sorted(parameters)
            while True:
                guide.text += '{"parameter": "'
                name = guide.choose(names)
                names.remove(name)
                guide.text += '", "unit": %s, "value":' % json.dumps(parameters[name]["unit"])
                value, stop = guide.generate(12, ("}]", "},"))
                if not stop:
                    raise Unexpected()
                guide.text += value
                if stop == "}]":
                    guide.text += "}"
                    break
                if not names:
                    raise Unexpected()
                guide.text += "}, "
        guide.text += "]"
        if status == "clarify":
            guide.text += ', "question": "'
            question = guide.choose(QUESTIONS)
            guide.text += '"'
        else:
            guide.text += ', "question": null'
        answer = json.loads(guide.text + "}")
        answer["message"] = MESSAGES[status]
        return json.dumps(answer), guide.timing
    except (Unexpected, ValueError):
        # Fall back to the ordinary short answer from the start.
        guide.text = prefix
        text, stop = guide.generate(max_tokens, SHORT_STOPS)
        return complete_short(prefix, text.strip(), stop), guide.timing


def ask_guided(url, messages, cache, max_tokens, timeout):
    start = time.time()
    text, timing = guided_answer(url, messages, cache, max_tokens, timeout)
    return text, {
        "seconds": time.time() - start,
        "prompt_tokens": timing["prompt_n"],
        "prompt_seconds": timing["prompt_ms"] / 1000.0,
        "answer_tokens": timing["predicted_n"],
        "answer_seconds": timing["predicted_ms"] / 1000.0,
    }


def post(url, body, timeout):
    request = urllib.request.Request(
        url, data=json.dumps(body).encode("utf-8"), headers={"Content-Type": "application/json"}
    )
    with urllib.request.urlopen(request, timeout=timeout) as reply:
        return json.loads(reply.read().decode("utf-8"))


def ask(url, prompt, cache, max_tokens, timeout, prefix=""):
    body = {"prompt": prompt + prefix, "n_predict": max_tokens, "temperature": 0, "cache_prompt": cache}
    if prefix:
        body["stop"] = SHORT_STOPS
    start = time.time()
    reply = post(url + "/completion", body, timeout)
    timing = reply["timings"]
    text = reply["content"].strip()
    if prefix:
        text = complete_short(prefix, text, reply.get("stopping_word", ""))
    return text, {
        "seconds": time.time() - start,
        "prompt_tokens": timing["prompt_n"],
        "prompt_seconds": timing["prompt_ms"] / 1000.0,
        "answer_tokens": timing["predicted_n"],
        "answer_seconds": timing["predicted_ms"] / 1000.0,
    }


def memory():
    """Available memory and used swap in MB, or None where /proc is missing (macOS)."""
    try:
        with open("/proc/meminfo") as handle:
            info = {line.split(":")[0]: int(line.split()[1]) // 1024 for line in handle}
    except IOError:
        return None
    return info["MemAvailable"], info["SwapTotal"] - info["SwapFree"]


class MemoryWatch(threading.Thread):
    def __init__(self):
        super(MemoryWatch, self).__init__()
        self.daemon = True
        self.samples = []
        self.stopped = threading.Event()

    def run(self):
        while not self.stopped.is_set():
            sample = memory()
            if sample is None:
                return
            self.samples.append(sample)
            self.stopped.wait(1.0)


def middle(values):
    ordered = sorted(values)
    half = len(ordered) // 2
    return ordered[half] if len(ordered) % 2 else (ordered[half - 1] + ordered[half]) / 2.0


def summarize(timings, samples):
    def rate(tokens, seconds):
        total = sum(t[seconds] for t in timings)
        return round(sum(t[tokens] for t in timings) / total, 2) if total else None

    seconds = [t["seconds"] for t in timings]
    summary = {
        "requests": len(timings),
        "median_seconds": round(middle(seconds), 2),
        "fastest_seconds": round(min(seconds), 2),
        "slowest_seconds": round(max(seconds), 2),
        "median_prompt_tokens_processed": middle([t["prompt_tokens"] for t in timings]),
        "prompt_tokens_per_second": rate("prompt_tokens", "prompt_seconds"),
        "median_answer_tokens": middle([t["answer_tokens"] for t in timings]),
        "answer_tokens_per_second": rate("answer_tokens", "answer_seconds"),
    }
    if samples:
        summary["lowest_available_memory_mb"] = min(s[0] for s in samples)
        summary["highest_swap_used_mb"] = max(s[1] for s in samples)
    return summary


def main():
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--data", required=True, help="A dataset .jsonl, such as validation.jsonl")
    parser.add_argument("--output", required=True, help="New .jsonl for answers and timings")
    parser.add_argument("--scenario", choices=("cold", "session"), default="cold")
    parser.add_argument("--short", action="store_true", help="Generate only the decision")
    parser.add_argument("--guided", action="store_true", help="Ask the model only for its choices")
    parser.add_argument("--limit", type=int, default=10, help="Requests, spread over the file; 0 means all")
    parser.add_argument("--url", default="http://127.0.0.1:8080")
    parser.add_argument("--max-new-tokens", type=int, default=256)
    parser.add_argument("--timeout", type=int, default=3600, help="Seconds allowed per request")
    parser.add_argument("--workers", type=int, default=1, help="Keep 1 when measuring speed")
    args = parser.parse_args()

    summary_path = os.path.splitext(args.output)[0] + ".summary.json"
    if os.path.exists(args.output) or os.path.exists(summary_path):
        parser.error("Choose a new output path; results will not be overwritten.")
    if args.guided and args.scenario == "cold":
        parser.error("--guided needs --scenario session: it continues the answer in several steps.")
    if args.limit < 0 or args.workers < 1:
        parser.error("limit must be 0 or more and workers at least 1.")
    with open(args.data, encoding="utf-8") as handle:
        rows = [json.loads(line) for line in handle if line.strip()]
    if args.limit and args.limit < len(rows):
        rows = [rows[i * len(rows) // args.limit] for i in range(args.limit)]

    session = args.scenario == "session"
    shared = rows[0]["messages"][0]
    if session:
        # Read the shared instructions and device context once, as the app would at start-up.
        warm = ask(args.url, render([shared, rows[0]["messages"][-2]]), True, 1, args.timeout)[1]
        print("Start-up read of the shared context: %.1f s" % warm["seconds"])

    def run(row):
        messages = [shared, row["messages"][-2]] if session else row["messages"][:-1]
        if args.guided:
            return row, ask_guided(args.url, messages, session, args.max_new_tokens, args.timeout)
        prefix = short_prefix(messages) if args.short else ""
        return row, ask(args.url, render(messages), session, args.max_new_tokens, args.timeout, prefix)

    watch = MemoryWatch()
    watch.start()
    timings = []
    folder = os.path.dirname(args.output)
    if folder and not os.path.isdir(folder):
        os.makedirs(folder)
    with open(args.output, "w", encoding="utf-8") as handle, ThreadPoolExecutor(args.workers) as pool:
        for row, (text, timing) in pool.map(run, rows):
            result = {"id": row["id"], "kind": row.get("kind", "manual"), "request": row["messages"][-2]["content"],
                      "response": text, "timing": timing}
            if not session:  # in a session the context differs from the row's, so its answer does not apply
                result["expected"] = json.loads(row["messages"][-1]["content"])
            handle.write(json.dumps(result) + "\n")
            handle.flush()
            timings.append(timing)
            print("%d/%d %.1f s (read %d tokens in %.1f s, wrote %d in %.1f s)" % (
                len(timings), len(rows), timing["seconds"], timing["prompt_tokens"], timing["prompt_seconds"],
                timing["answer_tokens"], timing["answer_seconds"]))
    watch.stopped.set()

    summary = dict(summarize(timings, watch.samples), scenario=args.scenario, short=args.short, guided=args.guided, workers=args.workers)
    if session:
        summary["startup_seconds"] = round(warm["seconds"], 2)
    with open(summary_path, "w", encoding="utf-8") as handle:
        handle.write(json.dumps(summary, indent=2) + "\n")
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
