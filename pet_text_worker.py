"""Text to voxel pet on DS. Only opaque job IDs travel through RQ."""
from __future__ import annotations

import json
import os
import unicodedata

from redis import Redis
from rq import Worker, get_current_job
from rq.serializers import JSONSerializer

from pet_inference.text import check_ready, infer_text

QUEUE = "queue_text_to_pet"
HIGH_QUEUE = "high_" + QUEUE
INPUT_PREFIX = "pet-text:input:"
PROMPT_LIMIT = 300
RUN_SECONDS = 75


def display_prompt(value: str) -> str:
    if not isinstance(value, str):
        raise ValueError("invalid_pet_prompt")
    # FormData serializes newlines as CRLF. Preserve the lines shown in the
    # editor, never the internal model template.
    text = value.replace("\r\n", "\n").replace("\r", "\n")
    if not 0 < len(text) <= PROMPT_LIMIT or not text.strip() or any(
        c not in "\n\t" and unicodedata.category(c) in ("Cc", "Cs", "Cf") for c in text
    ):
        raise ValueError("invalid_pet_prompt")
    return text.strip()


def clean_prompt(value: str) -> str:
    return " ".join(display_prompt(value).split())


def generate(job_id: str):
    """RQ only receives a validated design or a fixed error code."""
    if os.environ.get("PET_TEXT_WORKER_ENABLED") != "1":
        raise RuntimeError("Text pet worker disabled")
    job = get_current_job()
    if not job or job.origin not in (QUEUE, HIGH_QUEUE) or job.id != f"generation_{job_id}_text_to_pet":
        raise RuntimeError("Unexpected text pet task")
    raw = job.connection.getdel(INPUT_PREFIX + job_id)
    if raw is None:
        return {"error": "pet_text_expired"}
    try:
        data = json.loads(raw)
        species = data["species"]
        prompt = clean_prompt(data["prompt"])
        if species not in ("cat", "dog"):
            raise ValueError()
    except (KeyError, TypeError, ValueError, RecursionError):
        return {"error": "pet_text_rejected"}
    try:
        design = infer_text(species, prompt)
        if design["species"] != species:
            return {"error": "pet_species_mismatch"}
        return {"species": species, "config": design["config"]}
    except ValueError as error:
        code = "pet_species_mismatch" if str(error) == "pet_species_mismatch" else "pet_text_rejected"
        return {"error": code}
    except (RuntimeError, KeyError, TypeError, AttributeError, RecursionError):
        return {"error": "pet_model_unavailable"}


def main():
    if os.environ.get("PET_TEXT_WORKER_ENABLED") != "1":
        raise SystemExit("Text pet worker disabled")
    check_ready()
    # This must be the dedicated memory-only photo Redis, never the skin queue.
    connection = Redis.from_url(os.environ["PET_PHOTO_REDIS_URL"], socket_connect_timeout=5)
    if connection.config_get("save", "appendonly") != {"save": "", "appendonly": "no"}:
        raise SystemExit("Refusing persistent pet Redis")
    worker = Worker([HIGH_QUEUE, QUEUE], connection=connection, serializer=JSONSerializer,
                    worker_ttl=60, log_job_description=False)
    worker.work()


if __name__ == "__main__":
    main()
