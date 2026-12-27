"""Dedicated RQ worker. No account database, cloud credentials or production queues."""
import os
from urllib.request import build_opener, ProxyHandler

from redis import Redis
from rq import Worker, get_current_job
from rq.serializers import JSONSerializer

QUEUE = "queue_image_to_pet"
HIGH_QUEUE = "high_" + QUEUE
INPUT_PREFIX = "pet-photo:input:"


def generate(job_id: str):
    from pet_inference import infer_pet

    # Only the opaque receipt ID is in the job (and thus RQ logs/results).
    # Atomically consume the ephemeral image before contacting the model.
    image = get_current_job().connection.getdel(INPUT_PREFIX + job_id)
    if image is None:
        return {"error": "photo_expired"}
    try:
        return infer_pet(image)
    except ValueError:
        return {"error": "not_a_single_pet"}
    except RuntimeError:
        return {"error": "pet_model_unavailable"}


def main():
    base = os.environ.get("PET_QWEN_BASE_URL", "http://127.0.0.1:8796/v1").rstrip("/")
    with build_opener(ProxyHandler({})).open(base.removesuffix("/v1") + "/health", timeout=4):
        pass
    connection = Redis.from_url(os.environ["PET_PHOTO_REDIS_URL"])
    worker = Worker([HIGH_QUEUE, QUEUE], connection=connection, serializer=JSONSerializer,
                    worker_ttl=60, log_job_description=False)
    worker.work()


if __name__ == "__main__":
    main()
