"""Forward only the mounted payload writer's bounded, body-free JSON records."""
import re
import sys


CAPTURE = re.compile(
    rb'\{"event":"payload_capture","llm\.payload\.ref":"[a-f0-9]{32}",'
    rb'"llm\.payload\.status":"(?:pending|available|failed)","bytes":[0-9]{1,10}'
    rb'(?:,"trace_id":"[a-f0-9]{32}")?(?:,"span_id":"[a-f0-9]{16}")?\}\n'
)


def forward(source, destination):
    while line := source.readline(1024):
        if not line.endswith(b"\n"):
            while line and not line.endswith(b"\n"):
                line = source.readline(1024)
        elif CAPTURE.fullmatch(line):
            destination.write(line)
            destination.flush()


if __name__ == "__main__":
    forward(sys.stdin.buffer, sys.stdout.buffer)
