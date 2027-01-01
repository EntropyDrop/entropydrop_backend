"""Private text-to-pet test with no API, Redis, S3, account or credit activity."""
import argparse
import json
import os
from pathlib import Path
import sys
import time
from urllib.request import build_opener, ProxyHandler

from pet_text_worker import check_ready, clean_prompt, infer_text


def wait_for_idle():
    """Allow the existing photo service to go first on the shared DS endpoint."""
    url = "http://127.0.0.1:8796/metrics"
    client = build_opener(ProxyHandler({}))
    for _ in range(120):
        with client.open(url, timeout=5) as response:
            lines = response.read().decode().splitlines()
        counts = [float(line.rsplit(" ", 1)[1]) for line in lines
                  if line.startswith(("vllm:num_requests_running{", "vllm:num_requests_waiting{"))]
        if len(counts) >= 2 and max(counts) == 0:
            return
        time.sleep(1)
    raise TimeoutError("Photo service busy")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("species", choices=("dog", "cat"))
    parser.add_argument("--out", type=Path, required=True, help="New private output directory")
    args = parser.parse_args()
    os.umask(0o077)
    prompt = clean_prompt(sys.stdin.read(302).removesuffix("\n"))
    check_ready()
    args.out.mkdir(parents=True, mode=0o700, exist_ok=False)
    wait_for_idle()
    start = time.monotonic()
    design = infer_text(args.species, prompt)
    report = {"species": args.species, "model": "qwen4-35b",
              "inference_seconds": round(time.monotonic() - start, 3)}
    (args.out / "pet.json").write_text(json.dumps(design["config"], indent=2) + "\n")
    (args.out / "report.json").write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps(report), design["config"]["preset"])


if __name__ == "__main__":
    main()
