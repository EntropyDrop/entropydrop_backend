from credit_balance import lock_balance
from fastapi import APIRouter, Depends, HTTPException, File, UploadFile, Form, BackgroundTasks, Query, Request, Response
import hashlib
import json
import logging
import os
import time
from media_validation import validate_image
from typing import Literal, Optional
from sqlalchemy import and_, case, func, or_
from sqlalchemy.exc import DataError, IntegrityError
from sqlalchemy.orm import Session
import models
import schemas
import auth
from database import get_db
from s3_utils import get_cdn_url, get_s3_url, delete_from_s3, upload_to_s3, generate_presigned_url_get
import backend_utils
import generation_timing
import licenses
from generation_priority import STAGE_QUEUES
from config import settings
from pipeline_registry import (
    MODEL_PIPELINES,
    Q8_AUX_MODELS,
    Q8_STAGES,
    SKING_DDJ_V137,
    SKIN_QUEUE_NAMES,
    skin_queues,
    SKING_DDJ_MODEL_PREFIX,
    get_pipeline,
    is_sking_ddj_model,
    is_q8_generation,
    q8_intermediate_key,
)
from redis import Redis
from rq import Queue, Retry
from rq.exceptions import InvalidJobOperation, NoSuchJobError
from rq.job import Callback, Job
import httpx
from rate_limit import limiter, get_authenticated_or_remote_address

redis_conn = Redis.from_url(
    settings.REDIS_URL,
    health_check_interval=20,
    socket_timeout=12,
    socket_connect_timeout=12,
    retry_on_timeout=True
)

router = APIRouter(prefix="/api", tags=["generate"])
logger = logging.getLogger(__name__)
ACTIVE_GENERATION_STATUSES = ["pending", "processing", "pending_skin", "processing_skin"]
RECOVERABLE_GENERATION_STATUSES = ACTIVE_GENERATION_STATUSES
SECOND_STAGE_STATUSES = {"pending_skin", "processing_skin"}
TWO_STAGE_GENERATION_MODES = {
    *Q8_AUX_MODELS,
    "aigc_image_to_skin",
}
LEGACY_SKIN_MODEL_VERSION = "sking_v73_flux_4b_000027000"
REAL_TO_RENDER_JOB_TIMEOUT_SECONDS = int(
    os.getenv("REAL_TO_RENDER_JOB_TIMEOUT_SECONDS", "3600")
)
RENDER_TO_UV_JOB_TIMEOUT_SECONDS = int(
    os.getenv("RENDER_TO_UV_JOB_TIMEOUT_SECONDS", "600")
)
RENDER_TO_UV_RETRY_MAX = int(os.getenv("RENDER_TO_UV_RETRY_MAX", "5"))
RENDER_TO_UV_RETRY_INTERVALS_SECONDS = [
    int(item.strip())
    for item in os.getenv(
        "RENDER_TO_UV_RETRY_INTERVALS_SECONDS",
        "5,15,30,60,120",
    ).split(",")
    if item.strip()
]
RESULT_QUEUE_KEY = os.getenv("GENERATE_RESULT_QUEUE_KEY", "generate_results")
RESULT_PROCESSING_QUEUE_KEY = os.getenv("GENERATE_RESULT_PROCESSING_QUEUE_KEY", "generate_results_processing")
RESULT_DLQ_KEY = os.getenv("GENERATE_RESULT_DLQ_KEY", "generate_results_dlq")
RESULT_DLQ_MAX_LEN = int(os.getenv("GENERATE_RESULT_DLQ_MAX_LEN", "1000"))
RESULT_MAX_RETRIES = int(os.getenv("GENERATE_RESULT_MAX_RETRIES", "5"))
RESULT_RETRY_TTL_SECONDS = int(os.getenv("GENERATE_RESULT_RETRY_TTL_SECONDS", "86400"))
VALID_RESULT_STATUSES = frozenset({
    "pending",
    "processing",
    "pending_skin",
    "processing_skin",
    "success",
    "failed",
})
GENERATION_RECOVERY_MIN_AGE_SECONDS = int(os.getenv("GENERATION_RECOVERY_MIN_AGE_SECONDS", "300"))
GENERATION_CANCELLATION_TTL_SECONDS = int(
    os.getenv("GENERATION_CANCELLATION_TTL_SECONDS", str(7 * 24 * 3600))
)
# image_to_skin performs its own infinite S3 failover/retry loop. RQ's
# timeout must therefore be disabled, otherwise it interrupts that loop and
# advances the worker to the next queued job while S3 is temporarily down.
IMAGE_TO_SKIN_JOB_TIMEOUT = -1

import random
import time
import asyncio
from database import SessionLocal

def make_generation_job_id(log_id: str, stage: str) -> str:
    return f"generation_{log_id}_{stage}"


def generation_cancellation_key(log_id: str) -> str:
    return f"generation:cancelled:{log_id}"


def cancel_generation_jobs(log_id: str) -> list[str]:
    """Stop queued retries and signal an in-flight GPU task to exit safely."""
    try:
        redis_conn.set(
            generation_cancellation_key(log_id),
            "1",
            ex=GENERATION_CANCELLATION_TTL_SECONDS,
        )
    except Exception as exc:
        print(f"[!] Failed to mark generation {log_id} as cancelled: {exc}")

    job_ids = {
        make_generation_job_id(log_id, stage)
        for stage in (
            "text_to_image",
            "image_edit",
            "image_to_skin",
            "real_to_render",
            "real_to_render_resume",
            "render_to_uv",
        )
    }

    # Provider polling uses numbered job IDs, so discover any outstanding
    # poll jobs belonging to this generation as well.
    try:
        redis_prefix = "rq:job:"
        for raw_key in redis_conn.scan_iter(
            match=f"{redis_prefix}real_to_render_poll_{log_id}_*"
        ):
            key = (
                raw_key.decode("utf-8")
                if isinstance(raw_key, bytes)
                else str(raw_key)
            )
            if key.startswith(redis_prefix):
                job_ids.add(key[len(redis_prefix):])
    except Exception as exc:
        print(f"[!] Failed to discover poll jobs for generation {log_id}: {exc}")

    cancelled = []
    for job_id in sorted(job_ids):
        try:
            job = Job.fetch(job_id, connection=redis_conn)
            # Never call job.cancel() on an already-started job: RQ removes it from
            # StartedJobRegistry without stopping the worker, which breaks single-GPU
            # mutual exclusion between stage-1 FIBO2 and stage-2 Dense UV. The
            # Redis cancellation marker set above signals running workers to exit safely.
            get_status = getattr(job, "get_status", None)
            if callable(get_status):
                raw_status = get_status(refresh=False)
                if str(getattr(raw_status, "value", raw_status)) == "started":
                    continue
            job.cancel()
            cancelled.append(job_id)
        except NoSuchJobError:
            continue
        except InvalidJobOperation:
            # Already cancelled is the desired state.
            continue
        except Exception as exc:
            print(f"[!] Failed to cancel RQ job {job_id}: {exc}")

    if cancelled:
        print(f"[*] Cancelled generation jobs for {log_id}: {cancelled}")
    return cancelled


def get_generation_retry_policy() -> Retry:
    return Retry(max=99999, interval=[5, 10, 30, 60])


def get_generation_retry_policy_for_log(log: models.GenerationLog) -> Optional[Retry]:
    """Return the ordinary RQ retry policy for a generation."""
    if not log.recoverable:
        return None
    return get_generation_retry_policy()


def get_render_to_uv_retry_policy() -> Retry:
    return Retry(
        max=RENDER_TO_UV_RETRY_MAX,
        interval=RENDER_TO_UV_RETRY_INTERVALS_SECONDS,
    )


def uses_real_to_render_pipeline(log: models.GenerationLog) -> bool:
    return (
        log.mode == "aigc_image_to_skin"
        and is_sking_ddj_model(log.model_version)
    ) or is_q8_generation(log)


def render_source(log: models.GenerationLog, content_type: str) -> tuple[str | None, str]:
    if is_q8_generation(log):
        return log.edited_result, "image/jpeg"
    return log.source, content_type


def sking_ddj_model_filter():
    return (
        func.substr(
            models.GenerationLog.model_version,
            1,
            len(SKING_DDJ_MODEL_PREFIX),
        )
        == SKING_DDJ_MODEL_PREFIX
    )


def uses_image_to_skin_intermediate(log: models.GenerationLog) -> bool:
    if log.mode not in TWO_STAGE_GENERATION_MODES:
        return False
    return log.mode != "aigc_image_to_skin" or uses_real_to_render_pipeline(log)


def generation_queue_prefix(log, is_pro_active):
    return "high_" if (is_pro_active or log.pro_priority or log.is_pro) else ""


def enqueue_image_to_skin_task(log: models.GenerationLog, is_pro_active: bool, content_type: str = "image/png"):
    prefix = generation_queue_prefix(log, is_pro_active)
    q_skin = Queue(f'{prefix}queue_image_to_skin', connection=redis_conn)
    retry_policy = get_generation_retry_policy_for_log(log)

    source = log.source
    skin_content_type = content_type
    intermediate_filename = None

    if uses_image_to_skin_intermediate(log):
        if uses_real_to_render_pipeline(log):
            source = log.image_to_skin_edited_result
            skin_content_type = "image/png"
        else:
            source = log.edited_result
            skin_content_type = "image/jpeg"
        intermediate_filename = source

    if not source:
        raise Exception(f"Cannot enqueue image_to_skin for {log.id}: missing source image")

    kwargs = {
        "model_version": log.model_version,
        "aux_model_version": log.aux_model_version,
        "seed": log.seed,
        "n_step": log.n_step,
        "guidance": log.guidance
    }
    if intermediate_filename:
        kwargs["intermediate_filename"] = intermediate_filename

    return q_skin.enqueue(
        "worker_tasks.task_image_to_skin",
        args=(log.id, log.is_public, source, skin_content_type, log.prompt),
        kwargs=kwargs,
        job_timeout=IMAGE_TO_SKIN_JOB_TIMEOUT,
        retry=retry_policy,
        result_ttl=10,
        job_id=make_generation_job_id(log.id, "image_to_skin")
    )


def real_to_render_task_payload(log: models.GenerationLog) -> dict[str, object]:
    payload = get_pipeline(log.model_version).to_task_payload()
    seed = getattr(log, "seed", None)
    if seed is not None:
        if type(seed) is not int or not 0 <= seed <= 0x7FFFFFFF:
            raise ValueError("seed must be an integer in [0, 2147483647]")
        payload["seed"] = seed
    return payload


def enqueue_real_to_render_task(
    log: models.GenerationLog,
    is_pro_active: bool,
    content_type: str,
):
    if not uses_real_to_render_pipeline(log):
        raise ValueError(
            f"Generation {log.id} is not a SKING_DDJ "
            "image-to-skin task"
        )
    source, content_type = render_source(log, content_type)
    if not source:
        raise ValueError(
            f"Cannot enqueue real_to_render for {log.id}: missing source image"
        )

    prefix = generation_queue_prefix(log, is_pro_active)
    render_queue, _ = skin_queues(log.model_version)
    queue = Queue(prefix + render_queue, connection=redis_conn)
    return queue.enqueue(
        "tasks.submit_real_to_render",
        args=(
            log.id,
            log.is_public,
            source,
            content_type,
            prefix,
            log.model_version,
            real_to_render_task_payload(log),
        ),
        job_timeout=REAL_TO_RENDER_JOB_TIMEOUT_SECONDS,
        retry=None,
        on_failure=Callback(
            "tasks.real_to_render_job_failure",
            timeout=20,
        ),
        on_stopped=Callback(
            "tasks.real_to_render_job_stopped",
            timeout=20,
        ),
        result_ttl=10,
        failure_ttl=86400,
        job_id=make_generation_job_id(log.id, "real_to_render"),
    )


def enqueue_real_to_render_resume_task(
    log: models.GenerationLog,
    is_pro_active: bool,
):
    """Resume an accepted provider task without issuing another POST."""
    if not log.provider_task_id:
        raise ValueError(
            f"Cannot resume real_to_render for {log.id}: missing provider task id"
        )
    source, content_type = render_source(log, "image/png")
    prefix = generation_queue_prefix(log, is_pro_active)
    render_queue, _ = skin_queues(log.model_version)
    queue = Queue(prefix + render_queue, connection=redis_conn)
    return queue.enqueue(
        "tasks.resume_real_to_render",
        args=(
            log.id,
            log.is_public,
            source or "",
            content_type,
            prefix,
            log.provider_task_id,
            log.model_version,
            real_to_render_task_payload(log),
        ),
        job_timeout=REAL_TO_RENDER_JOB_TIMEOUT_SECONDS,
        retry=Retry(max=5, interval=[5, 15, 30, 60, 120]),
        on_failure=Callback(
            "tasks.real_to_render_job_failure",
            timeout=20,
        ),
        on_stopped=Callback(
            "tasks.real_to_render_job_stopped",
            timeout=20,
        ),
        result_ttl=10,
        failure_ttl=86400,
        job_id=make_generation_job_id(log.id, "real_to_render_resume"),
    )


def enqueue_render_to_uv_task(
    log: models.GenerationLog,
    is_pro_active: bool,
):
    """Resume Dense UV from the persisted stage-1 image without resubmitting."""
    if not uses_real_to_render_pipeline(log):
        raise ValueError(
            f"Generation {log.id} is not a SKING_DDJ "
            "image-to-skin task"
        )
    if not log.image_to_skin_edited_result:
        raise ValueError(
            f"Cannot recover render_to_uv for {log.id}: "
            "missing image_to_skin_edited_result"
        )

    pipeline = get_pipeline(log.model_version)

    prefix = generation_queue_prefix(log, is_pro_active)
    _, uv_queue = skin_queues(log.model_version)
    queue = Queue(
        prefix + uv_queue,
        connection=redis_conn,
    )
    return queue.enqueue(
        "worker_tasks.task_render_to_uv",
        args=(
            log.id,
            log.is_public,
            log.image_to_skin_edited_result,
            "image/png",
            log.model_version,
            pipeline.dense_uv_checkpoint_file,
            pipeline.DMR_mappings_dir,
        ),
        job_timeout=RENDER_TO_UV_JOB_TIMEOUT_SECONDS,
        retry=get_render_to_uv_retry_policy(),
        result_ttl=60,
        failure_ttl=86400,
        job_id=make_generation_job_id(log.id, "render_to_uv"),
    )


def enqueue_generation_task(log: models.GenerationLog, is_pro_active: bool, content_type: str = "image/png"):
    prefix = generation_queue_prefix(log, is_pro_active)

    if is_q8_generation(log) and not log.edited_result:
        stage = Q8_STAGES[log.mode]
        if not log.prompt or not log.prompt.strip() or (stage == "image_edit" and not log.source):
            raise ValueError(f"Missing Q8 input for {log.id}")
        render_queue, _ = skin_queues(log.model_version)
        queue = Queue(prefix + STAGE_QUEUES[stage], connection=redis_conn)
        return queue.enqueue(
            "q8_tasks.prepare_skin",
            args=(log.id, log.is_public, log.mode, log.source, log.prompt, log.seed,
                  render_queue, real_to_render_task_payload(log)),
            description=f"Q8 {stage} {log.id}",
            job_id=make_generation_job_id(log.id, stage),
            job_timeout=600,
            on_failure=Callback("q8_tasks.prepare_skin_failure", timeout=20),
            on_stopped=Callback("q8_tasks.prepare_skin_stopped", timeout=20),
            result_ttl=10,
            failure_ttl=10,
        )

    if is_sking_ddj_model(log.model_version):
        return enqueue_real_to_render_task(
            log,
            is_pro_active,
            content_type,
        )
    
    q_t2i = Queue(f'{prefix}queue_text_to_image', connection=redis_conn)
    q_edit = Queue(f'{prefix}queue_image_edit', connection=redis_conn)
    
    retry_policy = get_generation_retry_policy_for_log(log)

    if log.mode == "aigc_text_to_skin":
        q_t2i.enqueue(
            "worker_tasks.task_text_to_image",
            args=(log.id, log.is_public, log.prompt, log.model_version, log.aux_model_version, log.seed, log.n_step, log.guidance),
            job_timeout='400s',
            retry=retry_policy,
            result_ttl=10,
            job_id=make_generation_job_id(log.id, "text_to_image")
        )
    elif log.mode == "aigc_image_edit_to_skin":
        q_edit.enqueue(
            "worker_tasks.task_image_edit",
            args=(log.id, log.is_public, log.source, content_type, log.prompt, log.model_version, log.aux_model_version, log.seed, log.n_step, log.guidance),
            job_timeout='400s',
            retry=retry_policy,
            result_ttl=10,
            job_id=make_generation_job_id(log.id, "image_edit")
        )
    elif log.mode == "aigc_image_to_skin":
        enqueue_image_to_skin_task(log, is_pro_active, content_type)
    else:
        raise Exception("Unsupported mode")


QUEUE_POSITION_SCRIPT = """
local high = redis.call('lrange', KEYS[1], 0, -1)
for i, id in ipairs(high) do
    if id == ARGV[1] then return i - 1 end
end
local normal = redis.call('lrange', KEYS[2], 0, -1)
for i, id in ipairs(normal) do
    if id == ARGV[1] then return #high + i - 1 end
end
return 0
"""

# Stage 1 (real_to_render) and Stage 2 (render_to_uv) execute as a single task
# group: any queued stage-2 UV work always drains ahead of queued stage-1 tasks.
TASK_GROUP_QUEUE_POSITION_SCRIPT = """
local high_uv = redis.call('lrange', KEYS[1], 0, -1)
for i, id in ipairs(high_uv) do
    if id == ARGV[3] then return i - 1 end
end
local normal_uv = redis.call('lrange', KEYS[2], 0, -1)
for i, id in ipairs(normal_uv) do
    if id == ARGV[3] then return #high_uv + i - 1 end
end
local high_r2r = redis.call('lrange', KEYS[3], 0, -1)
for i, id in ipairs(high_r2r) do
    if id == ARGV[1] or id == ARGV[2] then return #high_uv + #normal_uv + i - 1 end
end
local normal_r2r = redis.call('lrange', KEYS[4], 0, -1)
for i, id in ipairs(normal_r2r) do
    if id == ARGV[1] or id == ARGV[2] then return #high_uv + #normal_uv + #high_r2r + i - 1 end
end
return 0
"""


def get_queue_position(db: Session, log_id: str) -> int:
    """Count waiting jobs ahead in the actual queues, including Pro priority."""
    log = db.query(models.GenerationLog).filter(models.GenerationLog.id == log_id).first()
    if not log or log.status not in ACTIVE_GENERATION_STATUSES:
        return 0
    if uses_real_to_render_pipeline(log) and (
        not is_q8_generation(log) or log.edited_result or log.provider_task_id or log.status in SECOND_STAGE_STATUSES
    ):
        try:
            render_queue, uv_queue = skin_queues(log.model_version)
            # One Redis snapshot counts queued stage-2 UV work ahead of queued
            # stage-1 task groups and avoids double-counting during promotion.
            return int(redis_conn.eval(
                TASK_GROUP_QUEUE_POSITION_SCRIPT, 4,
                f"rq:queue:high_{uv_queue}",
                f"rq:queue:{uv_queue}",
                f"rq:queue:high_{render_queue}",
                f"rq:queue:{render_queue}",
                make_generation_job_id(log.id, "real_to_render"),
                make_generation_job_id(log.id, "real_to_render_resume"),
                make_generation_job_id(log.id, "render_to_uv"),
            ))
        except Exception:
            # Queue visibility is best effort; history remains available in outages.
            return 0
    if log.status in SECOND_STAGE_STATUSES:
        stage = "image_to_skin"
    else:
        stage = {
            "aigc_text_to_skin": "text_to_image",
            "aigc_image_edit_to_skin": "image_edit",
            "aigc_image_to_skin": "image_to_skin",
        }.get(log.mode)
    if stage is None:
        return 0
    queue_name = STAGE_QUEUES[stage]
    try:
        # One Redis snapshot avoids counting a job twice during promotion.
        return int(redis_conn.eval(
            QUEUE_POSITION_SCRIPT, 2,
            f"rq:queue:high_{queue_name}", f"rq:queue:{queue_name}",
            make_generation_job_id(log.id, stage),
        ))
    except Exception:
        # Queue visibility is best effort; history remains available in outages.
        return 0


def delete_s3_files_task(files: list[tuple[Optional[str], bool]]):
    """
    Background task: batch delete S3 files
    files: [(key, is_public), ...]
    """
    for key, is_public in files:
        if key:
            delete_from_s3(key, is_public)

def display_log_name(log):
    if log.name:
        return log.name
    if log.prompt:
        return log.prompt[:100]
    return "Untitled"

ALLOWED_MODES = TWO_STAGE_GENERATION_MODES

# Retain v131 in the registry for history, recovery and UV, never for new purchases.
AVAILABLE_IMAGE_TO_SKIN_MODELS = [SKING_DDJ_V137]

AVAILABlE_TEXT_TO_IMAGE_MODELS = [Q8_AUX_MODELS["aigc_text_to_skin"]]

AVAILABLE_IMAGE_EDIT_MODELS = [Q8_AUX_MODELS["aigc_image_edit_to_skin"]]


def q8_mode_enabled(mode: str) -> bool:
    if mode == "aigc_text_to_skin":
        return backend_utils.is_text_to_skin_enabled()
    if mode == "aigc_image_edit_to_skin":
        return backend_utils.is_image_edit_to_skin_enabled()
    return False


def get_model_pricing_tiers(model_version: str, aux_model_version: str | None = None) -> list[str]:
    model_versions = [model_version] + ([aux_model_version] if aux_model_version else [])
    if any(backend_utils.is_model_pro_exclusive(model) for model in model_versions):
        return ["pro"]
    free_cost = sum(backend_utils.get_model_credit_cost(model, is_pro=False) for model in model_versions)
    pro_cost = sum(backend_utils.get_model_credit_cost(model, is_pro=True) for model in model_versions)
    return ["pro", "standard"] if free_cost != pro_cost else []


def generation_model_pricing(model_version, aux_model_version, is_pro, pricing_tier=None):
    if pricing_tier is not None:
        if not aux_model_version:
            available = model_version in AVAILABLE_IMAGE_TO_SKIN_MODELS
        elif model_version == LEGACY_SKIN_MODEL_VERSION:
            available = aux_model_version in AVAILABlE_TEXT_TO_IMAGE_MODELS + AVAILABLE_IMAGE_EDIT_MODELS
        else:
            available = model_version == SKING_DDJ_V137 and any(
                aux_model_version == aux and q8_mode_enabled(mode)
                for mode, aux in Q8_AUX_MODELS.items()
            )
        if pricing_tier not in ("pro", "standard") or not available:
            raise HTTPException(status_code=400, detail="Invalid pricing option for this model")
        # Open tabs may still send an explicit tier after the prices become equal.
        # Explicit options have fixed prices; model-wide permissions still apply.
        price_is_pro = pricing_tier == "pro"
    else:
        # Preserve membership-based pricing for older clients without an option.
        price_is_pro = is_pro
    pro_only = pricing_tier == "pro" or backend_utils.is_model_pro_exclusive(model_version)
    cost = backend_utils.get_model_credit_cost(model_version, is_pro=price_is_pro)
    maintenance = backend_utils.is_model_under_maintenance(model_version)
    if aux_model_version:
        cost += backend_utils.get_model_credit_cost(aux_model_version, is_pro=price_is_pro)
        pro_only = pro_only or backend_utils.is_model_pro_exclusive(aux_model_version)
        maintenance = maintenance or backend_utils.is_model_under_maintenance(aux_model_version)
    return {"credits": cost, "is_pro": pro_only, "under_maintenance": maintenance}


def generation_model_options(model_versions, aux_model_versions=None):
    options = []
    for aux in ([None] if aux_model_versions is None else aux_model_versions):
        for model in model_versions:
            name = f"{aux} + {model}" if aux else model
            for tier in get_model_pricing_tiers(model, aux) or [None]:
                option = {"id": f"{name}:{tier}" if tier else name, "model_version": model}
                if aux:
                    option["aux_model_version"] = aux
                if tier:
                    option["pricing_tier"] = tier
                options.append(option)
    return options


@router.get("/models")
async def get_models(current_user: models.User = Depends(auth.get_current_user)):
    """
    Get the list of available models, grouped by generation mode
    """
    
    # Sort models before expanding pricing tiers so Pro/Free options stay adjacent.
    # Python's stable sort preserves the catalog order for equal priorities.
    image_models = sorted(AVAILABLE_IMAGE_TO_SKIN_MODELS, key=backend_utils.get_model_display_priority, reverse=True)
    text_models = sorted(AVAILABlE_TEXT_TO_IMAGE_MODELS, key=backend_utils.get_model_display_priority, reverse=True)
    edit_models = sorted(AVAILABLE_IMAGE_EDIT_MODELS, key=backend_utils.get_model_display_priority, reverse=True)
    return {
        "text_to_image_models": text_models,
        "image_edit_models": edit_models,
        "image_to_skin_models": image_models,
        "image_to_skin_options": generation_model_options(image_models),
        "text_to_skin_options": generation_model_options([SKING_DDJ_V137], text_models)
        if backend_utils.is_text_to_skin_enabled() else [],
        "image_edit_to_skin_options": generation_model_options([SKING_DDJ_V137], edit_models)
        if backend_utils.is_image_edit_to_skin_enabled() else [],
    }


@router.get("/credits/usage-example")
def credit_usage_example(response: Response):
    """Quote one currently usable standard image-to-skin option, without an account."""
    response.headers["Cache-Control"] = "no-store"
    if backend_utils.is_image_to_skin_enabled():
        for model in sorted(AVAILABLE_IMAGE_TO_SKIN_MODELS, key=backend_utils.get_model_display_priority, reverse=True):
            price = generation_model_pricing(model, None, False, "standard")
            if not price["under_maintenance"] and not price["is_pro"] and price["credits"] > 0:
                return {"model": model, "credits": price["credits"]}
    return {"model": None, "credits": None}


@router.get("/generation_credit_cost")
async def get_generation_credit_cost(
    model_version: Optional[str] = Query(None),
    aux_model_version: Optional[str] = Query(None),
    pricing_tier: Optional[Literal["standard", "pro"]] = Query(None),
    current_user: models.User = Depends(auth.get_current_user)
):
    if model_version:
        return generation_model_pricing(
            model_version, aux_model_version, current_user.is_pro_active, pricing_tier
        )
    if pricing_tier is not None:
        raise HTTPException(status_code=400, detail="A model is required for a pricing option")
    return {"credits": backend_utils.get_generation_credit_cost(), "is_pro": False, "under_maintenance": False}


_QUEUE_STATUS_CACHE: dict[str, dict] = {}
QUEUE_STATUS_CACHE_MAXSIZE = 128
QUEUE_STATUS_CACHE_TTL_SECONDS = 3.0


def _is_cacheable_queue_status_filter(
    model_version: Optional[str],
    aux_model_version: Optional[str],
    mode: Optional[str],
) -> bool:
    known_models = (
        set(MODEL_PIPELINES)
        | set(AVAILABLE_IMAGE_TO_SKIN_MODELS)
        | {LEGACY_SKIN_MODEL_VERSION}
    )
    known_aux_models = (
        set(AVAILABlE_TEXT_TO_IMAGE_MODELS) | set(AVAILABLE_IMAGE_EDIT_MODELS)
    )
    if model_version and model_version not in known_models:
        return False
    if aux_model_version and aux_model_version not in known_aux_models:
        return False
    if mode and mode not in ALLOWED_MODES:
        return False
    return True


def _prune_and_store_queue_status_cache(cache_key: str, data: dict, now: float) -> None:
    expired_keys = [
        k for k, v in _QUEUE_STATUS_CACHE.items()
        if now >= v.get("expires_at", 0.0)
    ]
    for k in expired_keys:
        _QUEUE_STATUS_CACHE.pop(k, None)
    while len(_QUEUE_STATUS_CACHE) >= QUEUE_STATUS_CACHE_MAXSIZE and cache_key not in _QUEUE_STATUS_CACHE:
        oldest_key = next(iter(_QUEUE_STATUS_CACHE))
        _QUEUE_STATUS_CACHE.pop(oldest_key, None)
    _QUEUE_STATUS_CACHE[cache_key] = {
        "expires_at": now + QUEUE_STATUS_CACHE_TTL_SECONDS,
        "data": data,
    }


@router.get("/generate/queue_status")
@router.get("/queue_status")
@limiter.limit("20/minute; 500/hour", override_defaults=False)
def get_queue_status(
    request: Request,
    model_version: Optional[str] = Query(None, max_length=50),
    aux_model_version: Optional[str] = Query(None, max_length=50),
    mode: Optional[str] = Query(None, max_length=50),
    db: Session = Depends(get_db)
):
    """
    Get the generation queue status for waiting and processing tasks.
    Can be filtered by model_version, aux_model_version, and/or mode.
    Cached for 3 seconds per valid filter combination to prevent database load spikes.
    """
    global _QUEUE_STATUS_CACHE
    model_version = model_version or None
    aux_model_version = aux_model_version or None
    mode = mode or None
    if mode is not None and mode not in ALLOWED_MODES:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid mode. Allowed: {', '.join(sorted(ALLOWED_MODES))}",
        )

    now = time.time()
    cacheable = _is_cacheable_queue_status_filter(model_version, aux_model_version, mode)
    cache_key = f"{model_version or ''}:{aux_model_version or ''}:{mode or ''}"
    if cacheable:
        cached_entry = _QUEUE_STATUS_CACHE.get(cache_key)
        if cached_entry and now < cached_entry.get("expires_at", 0.0):
            return cached_entry.get("data")

    query = (
        db.query(models.GenerationLog.status, func.count(models.GenerationLog.id))
        .filter(models.GenerationLog.status.in_(ACTIVE_GENERATION_STATUSES))
    )
    if model_version:
        query = query.filter(models.GenerationLog.model_version == model_version)
    if aux_model_version:
        query = query.filter(models.GenerationLog.aux_model_version == aux_model_version)
    if mode:
        query = query.filter(models.GenerationLog.mode == mode)

    results = query.group_by(models.GenerationLog.status).all()
    counts = {status: count for status, count in results}
    queued_count = counts.get("pending", 0) + counts.get("pending_skin", 0)
    processing_count = counts.get("processing", 0) + counts.get("processing_skin", 0)
    total_queue_count = queued_count + processing_count

    data = {
        "queued_count": queued_count,
        "processing_count": processing_count,
        "total_queue_count": total_queue_count,
    }
    if cacheable:
        _prune_and_store_queue_status_cache(cache_key, data, now)
    return data


@router.get("/generate/active")
async def get_active_generation(
    db: Session = Depends(get_db),
    current_user: models.User = Depends(auth.get_current_user)
):
    """
    Get the user's current pending or processing generation tasks
    """
    log = db.query(models.GenerationLog).filter(
        models.GenerationLog.user_id == current_user.id,
        models.GenerationLog.status.in_(ACTIVE_GENERATION_STATUSES)
    ).order_by(models.GenerationLog.created_at.desc()).first()
    
    if not log:
        return {"has_active_task": False}
        
    queue_pos = get_queue_position(db, log.id)
    
    return {
        "has_active_task": True,
        "task": {
            "id": log.id,
            "status": log.status,
            "pro_priority": log.pro_priority,
            "queue_position": queue_pos,
            "prompt": log.prompt,
            "mode": log.mode,
            "timestamp": log.created_at.replace(tzinfo=None).isoformat() + "Z"
        }
    }

@router.post("/generate")
@limiter.limit(
    "5/minute; 30/hour",
    key_func=get_authenticated_or_remote_address,
    override_defaults=False,
)
async def generate_image(
    request: Request,
    background_tasks: BackgroundTasks,
    prompt: Optional[str] = Form(None, max_length=500),
    is_public: bool = Form(True),
    file: UploadFile = File(None),
    model_version: str = Form(..., alias="model_version", max_length=50),
    aux_model_version: Optional[str] = Form(None, alias="aux_model_version", max_length=50),
    pricing_tier: Optional[Literal["standard", "pro"]] = Form(None),
    mode: Optional[str] = Form(None, max_length=50),
    parent: Optional[str] = Form(None),
    source_rights: Optional[Literal["original", "external"]] = Form(None),
    public_license_consent: bool = Form(
        False, description="Consent to publish the generation, share the skin under CC BY-NC 4.0 "
                           "and allow EntropyDrop to use any public reference image for model training. "
                           "The skin license does not cover the reference image.",
    ),
    seed: Optional[int] = Form(None, ge=0, le=2147483647),
    n_step: Optional[int] = Form(None),
    guidance: Optional[float] = Form(None),
    measure_stages: bool = Form(False),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(auth.get_current_user)
):
    log_id = models.generate_base58_id()
    if not mode:
        mode = "aigc_image_to_skin" if file else "aigc_text_to_skin"
    if mode not in ALLOWED_MODES:
        raise HTTPException(status_code=400, detail=f"Invalid mode. Allowed: {', '.join(ALLOWED_MODES)}")

    if mode == "aigc_image_to_skin" and not backend_utils.is_image_to_skin_enabled():
        raise HTTPException(status_code=403, detail="Image to skin generation is temporarily under maintenance.")

    aux = aux_model_version if aux_model_version else None

    # Calculate allowed combinations set of (aux, skin) pairs
    if mode == "aigc_image_to_skin":
        allowed_combinations = {(None, skin) for skin in AVAILABLE_IMAGE_TO_SKIN_MODELS}
    else:
        allowed_combinations = {(Q8_AUX_MODELS[mode], SKING_DDJ_V137)}

    if (aux, model_version) not in allowed_combinations:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid model version combination: aux_model_version='{aux}', model_version='{model_version}' for mode '{mode}'."
        )

    if mode in Q8_AUX_MODELS:
        if not q8_mode_enabled(mode):
            name = "Text" if mode == "aigc_text_to_skin" else "Image edit"
            raise HTTPException(status_code=403, detail=f"{name} to skin generation is temporarily under maintenance.")
        prompt = (prompt or "").strip()
        if not prompt or "\x00" in prompt:
            raise HTTPException(status_code=400, detail="A non-empty prompt is required for this mode")
        if mode == "aigc_text_to_skin" and (file is not None or parent):
            raise HTTPException(status_code=400, detail="Text to skin does not accept a reference image")
        # Keep replays deterministic even for clients that do not send a seed.
        if seed is None:
            seed = random.randrange(1 << 31)
        
    parent_log = None
    if parent:
        parent_log = db.query(models.GenerationLog).filter(
            models.GenerationLog.id == parent,
            models.GenerationLog.is_deleted == False,
            models.GenerationLog.withdrawal.is_(None),
            models.GenerationLog.status == "success",
        ).first()
        if not parent_log:
            raise HTTPException(status_code=404, detail="Parent skin not found")
        if not parent_log.is_public and parent_log.user_id != current_user.id:
            raise HTTPException(status_code=403, detail="Permission denied")
        # Derivatives retain the source visibility; previews use the same rule.
        is_public = parent_log.is_public
    if is_public and not public_license_consent:
        raise HTTPException(status_code=400, detail="Public sharing requires consent to CC BY-NC 4.0")

    # Pro Quota Check
    if not is_public:
        if not current_user.is_pro_active:
             raise HTTPException(status_code=403, detail="Free users have no private quota, please subscribe to Pro")
        total_private_files = db.query(models.GenerationLog).filter(
            models.GenerationLog.user_id == current_user.id,
            models.GenerationLog.is_public == False,
            models.GenerationLog.is_deleted == False
        ).count()
        private_limit = 5000 if current_user.pro_level == "pro-max" else 1000
        if total_private_files >= private_limit:
             raise HTTPException(status_code=400, detail=f"Total private assets limit reached ({private_limit} items)")

    # Queue Limit Check
    user_queue_count = db.query(models.GenerationLog).filter(
        models.GenerationLog.user_id == current_user.id,
        models.GenerationLog.status.in_(ACTIVE_GENERATION_STATUSES)
    ).count()

    if current_user.is_pro_active:
        queue_max_len = 2
    else:
        queue_max_len = 1
        
    if user_queue_count >= queue_max_len:
        raise HTTPException(status_code=429, detail=f"You already have {queue_max_len} task(s) in the queue. Please wait for them to finish.")

    global_queue_count = db.query(models.GenerationLog).filter(
        models.GenerationLog.status.in_(ACTIVE_GENERATION_STATUSES)
    ).count()
    if global_queue_count > 10000:
        raise HTTPException(status_code=429, detail="Server is busy. The queue is full, please try again later.")

    pricing = generation_model_pricing(
        model_version, aux_model_version, current_user.is_pro_active, pricing_tier
    )

    # Maintenance Check
    if pricing["under_maintenance"]:
        raise HTTPException(
            status_code=403,
            detail="The selected model is under maintenance. Please choose another model."
        )

    # Pro Exclusive Check
    if pricing["is_pro"] and not current_user.is_pro_active:
        raise HTTPException(
            status_code=403,
            detail="The selected model is exclusive to Pro users. Please upgrade your subscription to access this model."
        )

    # Validation and Defaults BEFORE file I/O, S3 upload, or acquiring the user DB row lock.
    if mode in Q8_AUX_MODELS:
        # Older clients send generic diffusion controls. The Q8 workers use fixed presets.
        guidance = n_step = None
    else:
        if guidance is None:
            guidance = 4.0
        if not (0.1 <= guidance <= 15.0):
            raise HTTPException(status_code=400, detail="Guidance must be between 0.1 and 15.0")
        if n_step is not None and not (20 <= n_step <= 120):
            raise HTTPException(status_code=400, detail="n_step must be between 20 and 120")

    requires_file = mode in {"aigc_image_to_skin", "aigc_image_edit_to_skin"}
    if requires_file and file is None:
        raise HTTPException(status_code=400, detail="Source image file is required for this mode")

    file_content = None
    content_type = None
    extension = None
    if file is not None:
        file_content = await file.read()
        if not file_content:
            raise HTTPException(status_code=400, detail="Source image file is required for this mode")
        if len(file_content) > 512 * 1024:
            raise HTTPException(status_code=400, detail="File too large (Max 512KB)")
        content_type, extension = await asyncio.to_thread(validate_image, file_content, skin=False)

    license_code = licenses.generated_license(
        current_user, parent_log, source_rights or ("external" if file else None)
    )

    source_filename = None
    if file_content:
        source_filename = f"uploads/{log_id}.{extension}"
        try:
            await asyncio.to_thread(
                upload_to_s3,
                file_content,
                source_filename,
                is_public,
                content_type or "image/png",
            )
        except Exception as e:
            import traceback
            err_detail = traceback.format_exc()
            print(f"S3 upload error for {log_id}: {err_detail}")
            raise HTTPException(status_code=500, detail="Image upload failed, please try again later")

    # Quota, queue/private limits, and credit deduction are verified under the user row lock
    # AFTER slow file validation and S3 upload so the row lock and event loop are never stalled.
    generation_credit_cost = pricing["credits"]
    owner_id = current_user.id
    committing = False
    try:
        remaining = lock_balance(db, current_user)

        if not is_public:
            if not current_user.is_pro_active:
                raise HTTPException(status_code=403, detail="Free users have no private quota, please subscribe to Pro")
            total_private_files = db.query(models.GenerationLog).filter(
                models.GenerationLog.user_id == current_user.id,
                models.GenerationLog.is_public == False,
                models.GenerationLog.is_deleted == False,
            ).count()
            private_limit = 5000 if current_user.pro_level == "pro-max" else 1000
            if total_private_files >= private_limit:
                raise HTTPException(status_code=400, detail=f"Total private assets limit reached ({private_limit} items)")

        user_queue_count = db.query(models.GenerationLog).filter(
            models.GenerationLog.user_id == current_user.id,
            models.GenerationLog.status.in_(ACTIVE_GENERATION_STATUSES),
        ).count()
        queue_max_len = 2 if current_user.is_pro_active else 1
        if user_queue_count >= queue_max_len:
            raise HTTPException(
                status_code=429,
                detail=f"You already have {queue_max_len} task(s) in the queue. Please wait for them to finish.",
            )

        if remaining < generation_credit_cost:
            raise HTTPException(status_code=403, detail="Insufficient credits")

        # Deduct credit
        current_user.credits = max(0, (current_user.credits or 0) - generation_credit_cost)
        # Record credit log
        log_entry = models.CreditLog(
            user_id=current_user.id,
            amount=-generation_credit_cost,
            action="generation",
            source=f"Skin Generation: {log_id}"
        )
        db.add(log_entry)

        log = models.GenerationLog(
            id=log_id,
            prompt=prompt,
            name= f"{display_log_name(parent_log)[:20]}...{(prompt or '')[:20]} " if mode == "aigc_image_edit_to_skin" and parent_log else (prompt[:100] if prompt else "Untitled"),
            mode=mode,
            user_id=current_user.id,
            is_public=is_public,
            model_version=model_version,
            aux_model_version=aux_model_version,
            credits_charged=generation_credit_cost,
            recoverable=(model_version == LEGACY_SKIN_MODEL_VERSION),
            provider_submission_state=(
                "not_started"
                if is_sking_ddj_model(model_version)
                else None
            ),
            parent=parent,
            seed=seed,
            n_step=n_step,
            guidance=guidance,
            status="pending",
            is_pro=current_user.is_pro_active,
            pro_priority=current_user.is_pro_active,
            license=license_code,
            public_license=licenses.public_license_for(license_code, is_public, consent=public_license_consent),
            license_version=licenses.LICENSE_VERSION,
            source=source_filename
        )
        db.add(log)
        committing = True
        db.commit()
    except BaseException:
        db.rollback()
        remove_source = bool(source_filename)
        if committing:
            # A lost COMMIT acknowledgement can leave a paid, unqueued task.
            # Preserve its source and refund it in a new, locked transaction.
            try:
                stored = _fail_unqueued_generation(db, log_id, owner_id, "Unconfirmed database commit")
                remove_source = bool(source_filename) and not stored
            except Exception:
                remove_source = False
                db.rollback()
                logger.exception("Could not verify source ownership for %s", log_id)
        if remove_source:
            try:
                await asyncio.to_thread(delete_from_s3, source_filename, is_public)
            except Exception:
                logger.exception("Failed to clean up unused source for %s", log_id)
        raise

    try:
        db.refresh(log)
        if measure_stages is True and not current_user.is_admin:
            generation_timing.mark(log_id, "queued")
        enqueue_generation_task(log, current_user.is_pro_active, content_type or "image/png")
    except Exception as e:
        db.rollback()
        _fail_unqueued_generation(db, log_id, owner_id, str(e))
        raise HTTPException(status_code=500, detail="Failed to push to queue")

    return {
        "id": log.id,
        "status": "pending",
        "message": "Task queued"
    }

def _fail_unqueued_generation(db: Session, log_id: str, owner_id: str, reason: str) -> bool:
    """Return whether the log is durable. Never overwrite a worker's progress."""
    stored = db.query(models.GenerationLog).filter_by(id=log_id).with_for_update().populate_existing().first()
    if not stored or stored.user_id != owner_id or stored.status != "pending":
        db.rollback()
        return stored is not None
    stored.status = "failed"
    stored.recoverable = False
    stored.error_msg = f"Failed to enqueue: {reason}"
    refund_generation_credits(db, stored)
    db.commit()
    return True


def decode_result_message(raw_message):
    if isinstance(raw_message, bytes):
        return raw_message.decode("utf-8")
    if isinstance(raw_message, str):
        return raw_message
    raise TypeError(f"Unsupported result message type: {type(raw_message).__name__}")


def _result_retry_key(raw_message) -> str:
    raw_bytes = (
        raw_message
        if isinstance(raw_message, bytes)
        else str(raw_message).encode("utf-8", errors="surrogateescape")
    )
    return f"generate_results:retries:{hashlib.sha256(raw_bytes).hexdigest()}"


def _validate_optional_result_str(
    data: dict,
    field: str,
    max_len: int,
) -> Optional[str]:
    if field not in data or data[field] is None:
        return None
    val = data[field]
    if not isinstance(val, str):
        return f"{field} must be a string"
    if "\x00" in val:
        return f"{field} contains null byte"
    if len(val) > max_len:
        return f"{field} exceeds max length {max_len}"
    return None


def validate_result_payload(data) -> tuple[bool, Optional[str]]:
    if not isinstance(data, dict):
        return False, f"expected JSON object, got {type(data).__name__}"

    log_id = data.get("log_id")
    if not isinstance(log_id, str) or not log_id.strip() or "\x00" in log_id or len(log_id) > 64:
        return False, "invalid log_id"

    status = data.get("status")
    if not isinstance(status, str) or status not in VALID_RESULT_STATUSES:
        return False, "invalid status"

    field_limits = (
        ("result", 500),
        ("edited_result", 500),
        ("image_to_skin_edited_result", 500),
        ("provider_task_id", 100),
        ("provider_submission_state", 20),
        ("model_version", 50),
        ("stage", 50),
        ("error_msg", 10000),
    )
    for field, max_len in field_limits:
        err = _validate_optional_result_str(data, field, max_len)
        if err:
            return False, err

    return True, None


def recover_inflight_result_messages():
    """Atomically move unacked result messages back to the main queue after a listener restart."""
    recovered = 0
    use_lmove = hasattr(redis_conn, "lmove")
    while True:
        if use_lmove:
            raw_message = redis_conn.lmove(
                RESULT_PROCESSING_QUEUE_KEY,
                RESULT_QUEUE_KEY,
                "RIGHT",
                "LEFT",
            )
        else:
            raw_message = redis_conn.rpoplpush(
                RESULT_PROCESSING_QUEUE_KEY,
                RESULT_QUEUE_KEY,
            )
        if not raw_message:
            break
        recovered += 1
    if recovered:
        print(f"[*] Recovered {recovered} unacked generation result message(s).")


def ack_result_message(raw_message):
    retry_key = _result_retry_key(raw_message)
    with redis_conn.pipeline() as pipe:
        pipe.lrem(RESULT_PROCESSING_QUEUE_KEY, 1, raw_message)
        pipe.delete(retry_key)
        pipe.execute()


def dead_letter_result_message(raw_message, reason: str):
    retry_key = _result_retry_key(raw_message)
    if isinstance(raw_message, bytes):
        preview = raw_message[:1024].decode("utf-8", errors="replace")
    else:
        preview = str(raw_message)[:1024]
    dlq_entry = json.dumps(
        {
            "reason": reason,
            "payload": preview,
            "timestamp": time.time(),
        }
    )
    with redis_conn.pipeline() as pipe:
        pipe.lrem(RESULT_PROCESSING_QUEUE_KEY, 1, raw_message)
        pipe.lpush(RESULT_DLQ_KEY, dlq_entry)
        pipe.ltrim(RESULT_DLQ_KEY, 0, RESULT_DLQ_MAX_LEN - 1)
        pipe.delete(retry_key)
        pipe.execute()


def requeue_result_message(raw_message, reason: str = "processing_error") -> bool:
    """Requeue to the tail of the FIFO queue up to RESULT_MAX_RETRIES, then route to DLQ."""
    retry_key = _result_retry_key(raw_message)
    retry_count = int(redis_conn.incr(retry_key))
    if retry_count == 1:
        redis_conn.expire(retry_key, RESULT_RETRY_TTL_SECONDS)

    if retry_count > RESULT_MAX_RETRIES:
        print(f"[!] Generation result exceeded {RESULT_MAX_RETRIES} retries ({reason}); moving to DLQ.")
        dead_letter_result_message(raw_message, f"max_retries_exceeded:{reason}")
        return False

    with redis_conn.pipeline() as pipe:
        pipe.lrem(RESULT_PROCESSING_QUEUE_KEY, 1, raw_message)
        # brpoplpush pops from the RIGHT, so lpush places retries at the tail
        # without starving healthy messages behind a failing one.
        pipe.lpush(RESULT_QUEUE_KEY, raw_message)
        pipe.execute()
    return True


def should_apply_generation_status(log: models.GenerationLog, data: dict) -> bool:
    incoming_status = data.get("status")
    current_status = log.status
    incoming_stage = data.get("stage")

    if not incoming_status:
        return False
    if current_status == "deleted" or log.is_deleted or log.withdrawal:
        return False
    # A retried progress message may arrive after the same task's terminal
    # failure. A paid retry has its own log, never this refunded one.
    if log.credits_refunded:
        return False
    if current_status == "success":
        return incoming_status == "success" and not log.result

    if incoming_status == "success":
        return True

    if incoming_status == "failed":
        if incoming_stage in {"text_to_image", "image_edit", "real_to_render"}:
            return current_status in {"pending", "processing", "failed"}
        if incoming_stage in {"image_to_skin", "render_to_uv"}:
            return current_status in {"pending", "processing", "pending_skin", "processing_skin", "failed"}
        return current_status not in {"success", "deleted"}

    if current_status == "failed":
        return True

    status_rank = {
        "pending": 0,
        "processing": 1,
        "pending_skin": 2,
        "processing_skin": 3,
    }
    return status_rank.get(incoming_status, -1) >= status_rank.get(current_status, -1)


def apply_generation_result_update(log: models.GenerationLog, data: dict) -> bool:
    incoming_model_version = data.get("model_version")
    if (
        incoming_model_version is not None
        and incoming_model_version != log.model_version
    ):
        return False

    # The DS and render workers share the result stream. A listener retry may
    # deliver the intermediate after a render, or a stale failure after handoff.
    if is_q8_generation(log) and data.get("stage") in Q8_STAGES.values():
        stage = Q8_STAGES[log.mode]
        if (data["stage"] != stage or log.credits_refunded or log.withdrawal
                or log.is_deleted or log.status in {"deleted", "failed"}):
            return False
        if data.get("status") == "processing" and data.get("edited_result"):
            key = q8_intermediate_key(log)
            if data["edited_result"] != key or log.edited_result:
                return False
            log.edited_result = key
            if log.status == "pending":
                log.status = "processing"
            return True
        if (log.edited_result or log.provider_task_id or log.provider_submission_state not in (None, "not_started")
                or data.get("status") not in {"processing", "failed"}):
            return False

    if not should_apply_generation_status(log, data):
        return False

    status = data.get("status")
    log.status = status
    if "result" in data:
        log.result = data["result"]
    if "image_to_skin_edited_result" in data:
        log.image_to_skin_edited_result = data[
            "image_to_skin_edited_result"
        ]
    if "edited_result" in data:
        # Accept legacy SKING_DDJ worker payloads during a rolling deploy
        # without allowing their internal image-to-skin artifact to overwrite
        # the text/image-edit intermediate.
        if (
            is_sking_ddj_model(log.model_version)
            and data.get("stage") in {"real_to_render", "render_to_uv"}
        ):
            log.image_to_skin_edited_result = data["edited_result"]
        else:
            log.edited_result = data["edited_result"]
    if "provider_task_id" in data:
        log.provider_task_id = data["provider_task_id"]
    if "provider_submission_state" in data:
        log.provider_submission_state = data[
            "provider_submission_state"
        ]
    if "error_msg" in data:
        log.error_msg = data["error_msg"]
    elif status != "failed":
        log.error_msg = None
    return True


def _charged_credits_from_history(db: Session, log: models.GenerationLog) -> int:
    """Compatibility fallback for rows created before credits_charged existed."""
    debit = (
        db.query(models.CreditLog)
        .filter(
            models.CreditLog.user_id == log.user_id,
            models.CreditLog.action == "generation",
            models.CreditLog.source == f"Skin Generation: {log.id}",
            models.CreditLog.amount < 0,
        )
        .first()
    )
    return abs(debit.amount) if debit else 0


def refund_generation_credits(db: Session, log: models.GenerationLog) -> int:
    """Refund one failed generation exactly once in the caller's transaction."""
    if log.credits_refunded:
        return 0

    charged = log.credits_charged or _charged_credits_from_history(db, log)
    if not log.user_id or charged <= 0:
        log.credits_refunded = True
        return 0

    user = (
        db.query(models.User)
        .filter(models.User.id == log.user_id)
        .with_for_update()
        .first()
    )
    if not user:
        print(
            f"[!] Skipping refund for generation {log.id}: user {log.user_id} was not found"
        )
        log.credits_refunded = True
        return 0

    lock_balance(db, user, allow_frozen=True)
    refund_source = f"Skin Generation Refund: {log.id}"
    existing_refund = (
        db.query(models.CreditLog)
        .filter(
            models.CreditLog.user_id == log.user_id,
            models.CreditLog.action == "refund",
            models.CreditLog.source == refund_source,
        )
        .first()
    )
    if existing_refund:
        log.credits_refunded = True
        return 0

    user.credits = (user.credits or 0) + charged
    db.add(
        models.CreditLog(
            user_id=log.user_id,
            amount=charged,
            action="refund",
            source=refund_source,
        )
    )
    log.credits_refunded = True
    return charged


def process_result_message(raw_message) -> bool:
    """Validate and apply one dequeued result message. Returns False if requeued for backoff."""
    try:
        data_str = decode_result_message(raw_message)
    except (UnicodeDecodeError, TypeError) as decode_error:
        print(f"Malformed UTF-8 generation result moved to DLQ: {decode_error}")
        dead_letter_result_message(raw_message, f"decode_error:{type(decode_error).__name__}")
        return True

    try:
        data = json.loads(data_str)
    except json.JSONDecodeError as json_error:
        print(f"Invalid JSON generation result moved to DLQ: {json_error}")
        dead_letter_result_message(raw_message, "json_decode_error")
        return True

    is_valid, validation_error = validate_result_payload(data)
    if not is_valid:
        print(f"Invalid generation result schema moved to DLQ: {validation_error}")
        dead_letter_result_message(raw_message, f"invalid_payload:{validation_error}")
        return True

    log_id = data["log_id"]
    status = data["status"]

    db = SessionLocal()
    try:
        log = (
            db.query(models.GenerationLog)
            .filter(models.GenerationLog.id == log_id)
            .with_for_update()
            .first()
        )
        if log:
            previous_status = log.status
            updated = apply_generation_result_update(log, data)
            applied_status = log.status
            refunded = (
                refund_generation_credits(db, log)
                if updated and status == "failed" and not log.recoverable
                else 0
            )
            db.commit()
            if updated:
                if applied_status != previous_status:
                    generation_timing.mark(log_id, applied_status)
                print(f"[*] Task {log_id} status updated to {applied_status}")
                if refunded:
                    print(f"[*] Task {log_id} refunded {refunded} credits")
            else:
                print(f"[*] Task {log_id} stale status {status} ignored")
        ack_result_message(raw_message)
        return True
    except DataError as data_err:
        db.rollback()
        print(f"Non-retryable DB data error on result message moved to DLQ: {data_err}")
        dead_letter_result_message(raw_message, "db_data_error")
        return True
    except Exception as dbe:
        db.rollback()
        print(f"Result write error: {dbe}")
        requeue_result_message(raw_message, reason=type(dbe).__name__)
        return False
    finally:
        db.close()


async def start_result_listener():
    """Listen to Redis results in the background and write to the database."""
    await asyncio.to_thread(recover_inflight_result_messages)

    while True:
        raw_message = None
        try:
            raw_message = await asyncio.to_thread(
                redis_conn.brpoplpush,
                RESULT_QUEUE_KEY,
                RESULT_PROCESSING_QUEUE_KEY,
                timeout=10,
            )
            if not raw_message:
                continue

            handled = await asyncio.to_thread(process_result_message, raw_message)
            raw_message = None
            if not handled:
                await asyncio.sleep(1)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            print(f"Result Listener loop error: {e}")
            if raw_message is not None:
                try:
                    await asyncio.to_thread(requeue_result_message, raw_message, type(e).__name__)
                except Exception as requeue_error:
                    print(f"Result requeue error: {requeue_error}")
            await asyncio.sleep(1)

@router.post("/like/{log_id}")
async def toggle_like(
    log_id: str,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(auth.get_current_user)
):
    log = db.query(models.GenerationLog).filter(
        models.GenerationLog.id == log_id,
        models.GenerationLog.is_deleted == False,
        models.GenerationLog.withdrawal.is_(None),
    ).first()
    if not log:
        raise HTTPException(status_code=404, detail="Log not found")
    if not log.is_public and log.user_id != current_user.id:
        raise HTTPException(status_code=403, detail="Permission denied")

    deleted = (
        db.query(models.UserLike)
        .filter(
            models.UserLike.user_id == current_user.id,
            models.UserLike.log_id == log_id,
        )
        .delete(synchronize_session=False)
    )
    if deleted:
        db.query(models.GenerationLog).filter(
            models.GenerationLog.id == log_id
        ).update(
            {
                models.GenerationLog.likes_count: case(
                    (
                        func.coalesce(models.GenerationLog.likes_count, 0) > deleted,
                        func.coalesce(models.GenerationLog.likes_count, 0) - deleted,
                    ),
                    else_=0,
                )
            },
            synchronize_session=False,
        )
        db.commit()
        action = "unliked"
    else:
        try:
            with db.begin_nested():
                db.add(models.UserLike(user_id=current_user.id, log_id=log_id))
                db.flush()
            db.query(models.GenerationLog).filter(
                models.GenerationLog.id == log_id
            ).update(
                {
                    models.GenerationLog.likes_count: func.coalesce(
                        models.GenerationLog.likes_count, 0
                    ) + 1
                },
                synchronize_session=False,
            )
            db.commit()
            action = "liked"
        except IntegrityError:
            db.rollback()
            action = "liked"

    db.expire_all()
    likes_count = (
        db.query(models.GenerationLog.likes_count)
        .filter(models.GenerationLog.id == log_id)
        .scalar()
    )

    return {"status": "success", "action": action, "likes_count": int(likes_count or 0)}

@router.get("/history")
@limiter.limit(
    "20/minute; 500/hour",
    key_func=get_authenticated_or_remote_address,
    override_defaults=False,
)
async def get_history(
    request: Request,
    response: Response,
    timings: bool = False,
    page: int = Query(1, ge=1),
    page_size: int = Query(10, ge=1, le=100),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(auth.get_current_user)
):
    skip = (page - 1) * page_size
    query = db.query(models.GenerationLog).filter(
        models.GenerationLog.user_id == current_user.id,
        models.GenerationLog.is_deleted == False,
        models.GenerationLog.mode.notin_(["human_edit", "human_upload"])
    )
    total = query.count()
    logs = query.order_by(models.GenerationLog.created_at.desc()).offset(skip).limit(page_size).all()
    stages = {}
    if timings:
        response.headers["Cache-Control"] = "private, no-store"
        completed = [log.id for log in logs if log.status == "success"]
        if completed:
            stages = await asyncio.to_thread(generation_timing.read, completed)

    results = []
    for log in logs:
        result_url = log.result_url
        source_url = log.source_url
        edited_image_url = log.edited_image_url
        image_to_skin_edited_image_url = (
            log.image_to_skin_edited_image_url
        )
        
        queue_pos = get_queue_position(db, log.id) if log.status in ACTIVE_GENERATION_STATUSES else 0
        
        results.append({
            "id": log.id,
            **({"stage_timing": stages[log.id]} if log.id in stages else {}),
            "name": display_log_name(log),
            "prompt": log.prompt,
            "mode": log.mode,
            "source": source_url,
            "result": result_url,
            "edited_image_url": edited_image_url,
            "image_to_skin_edited_image_url": (
                image_to_skin_edited_image_url
            ),
            "is_public": log.is_public,
            "status": log.status or "success",
            "error_msg": log.error_msg,
            "queue_position": queue_pos,
            "creator": {
                "id": log.user_id,
                "username": current_user.username,
                "avatar_url": current_user.public_picture,
                "skin_url": current_user.skin_url
            },
            "timestamp": log.created_at.replace(tzinfo=None).isoformat() + "Z",
            "likes_count": log.likes_count or 0,
            "is_liked": db.query(models.UserLike).filter(models.UserLike.user_id == current_user.id, models.UserLike.log_id == log.id).first() is not None,
            "model_version": f"{log.aux_model_version} + {log.model_version}" if log.aux_model_version else log.model_version,
            "parent": log.parent,
            "seed": log.seed,
            "n_step": log.n_step,
            "guidance": log.guidance,
            "is_pro": log.is_pro,
            "pro_priority": log.pro_priority,
            "license": licenses.license_payload(log)
        })

        
    return backend_utils.paginate_response(results, total, page, page_size)

# Discovery page cache is written to Redis by the singleton background service
# and mirrored locally in each API process for cheap reads.
DISCOVERY_CACHE_KEY = os.getenv("DISCOVERY_CACHE_KEY", "ed:discovery:cache:v2")
DISCOVERY_CACHE_TTL_SECONDS = int(os.getenv("DISCOVERY_CACHE_TTL_SECONDS", "900"))
DISCOVERY_LOCAL_CACHE_MAX_AGE_SECONDS = int(os.getenv("DISCOVERY_LOCAL_CACHE_MAX_AGE_SECONDS", "60"))
discovery_cache_items = []
discovery_cache_last_updated = 0.0

def set_local_discovery_cache(items):
    global discovery_cache_items, discovery_cache_last_updated
    discovery_cache_items = items
    discovery_cache_last_updated = time.time() if items else 0.0


def invalidate_discovery_cache():
    set_local_discovery_cache([])
    try:
        redis_conn.delete(DISCOVERY_CACHE_KEY)
    except Exception as e:
        print("Discovery cache Redis invalidation error:", e)

def write_discovery_cache_to_redis(items):
    try:
        redis_conn.set(
            DISCOVERY_CACHE_KEY,
            json.dumps(items),
            ex=DISCOVERY_CACHE_TTL_SECONDS,
        )
    except Exception as e:
        print("Discovery cache Redis write error:", e)

def read_discovery_cache_from_redis():
    try:
        cached = redis_conn.get(DISCOVERY_CACHE_KEY)
        if not cached:
            return []

        items = json.loads(cached)
        if not isinstance(items, list):
            return []

        set_local_discovery_cache(items)
        return items
    except Exception as e:
        print("Discovery cache Redis read error:", e)
        return []

def get_discovery_cache_items():
    local_cache_fresh = (
        discovery_cache_items
        and time.time() - discovery_cache_last_updated < DISCOVERY_LOCAL_CACHE_MAX_AGE_SECONDS
    )
    if local_cache_fresh:
        return discovery_cache_items

    items = read_discovery_cache_from_redis()
    if items:
        return items

    update_discovery_cache()
    return discovery_cache_items

def update_discovery_cache():
    """Active refresh of discovery page cache"""
    db = SessionLocal()
    try:
        # 1. Query IDs of all eligible records first
        eligible_ids_query = db.query(models.GenerationLog.id).filter(
            models.GenerationLog.is_public == True,
            models.GenerationLog.is_deleted == False,
            models.GenerationLog.withdrawal.is_(None),
            models.GenerationLog.status == "success",
            sking_ddj_model_filter()
        )
        all_ids = [row[0] for row in eligible_ids_query.all()]
        
        logs = []
        if all_ids:
            # 2. Randomly pick up to 180 IDs in Python
            sample_size = min(180, len(all_ids))
            sampled_ids = random.sample(all_ids, sample_size)

            # 3. Batch query details based on selected IDs
            logs = db.query(models.GenerationLog).filter(
                models.GenerationLog.id.in_(sampled_ids)
            ).all()
        
        results = []
        for log in logs:
            result_url = get_cdn_url(log.result, bucket=settings.AWS_BUCKET_NAME)
                
            results.append({
                "id": log.id,
                "prompt": log.prompt or "",
                "name": display_log_name(log),
                "result": result_url,
                "is_public": log.is_public,
                "likes_count": log.likes_count or 0,
                "creator": {"id": log.user_id},
                "license": licenses.license_payload(log)
            })
            
        if results and len(results) < 180:
            needed = 180 - len(results)
            more = [random.choice(results) for _ in range(needed)]
            results.extend(more)

        random.shuffle(results)

        set_local_discovery_cache(results)
        write_discovery_cache_to_redis(results)
        return results
    finally:
        db.close()

async def start_discovery_cache_job():
    """Periodic task to trigger discovery cache update"""
    while True:
        try:
            await asyncio.to_thread(update_discovery_cache)
        except Exception as e:
            print("Discovery cache job error:", e)
        await asyncio.sleep(300)

@router.get("/discovery")
def get_discovery_logs(response: Response, db: Session = Depends(get_db)):
    response.headers["Cache-Control"] = "no-store"
    items = get_discovery_cache_items()
    item_ids = {item.get("id") for item in items if item.get("id")}
    if item_ids:
        inactive_ids = {
            row[0]
            for row in db.query(models.GenerationLog.id)
            .filter(
                models.GenerationLog.id.in_(item_ids),
                or_(
                    models.GenerationLog.is_public == False,
                    models.GenerationLog.is_deleted == True,
                    models.GenerationLog.withdrawal.isnot(None),
                    models.GenerationLog.status != "success",
                ),
            )
            .all()
        }
        if inactive_ids:
            items = [item for item in items if item.get("id") not in inactive_ids]
    creator_ids = {item["creator"]["id"] for item in items} - {None}
    creators = {
        user.id: {
            "id": user.id,
            "username": user.public_username or "Unknown",
            "avatar_url": user.public_picture,
            "skin_url": user.skin_url,
        }
        for user in db.query(models.User).filter(models.User.id.in_(creator_ids)).all()
    } if creator_ids else {}
    # Older cache entries may still contain unconfirmed Google account images.
    return [
        {**item, "creator": creators.get(item["creator"]["id"], {"id": None, "username": "Unknown"})}
        for item in items
    ]

@router.get("/discovery/search")
@limiter.limit(
    "1/second; 30/minute; 300/hour; 1000/day",
    key_func=get_authenticated_or_remote_address,
    override_defaults=False,
)
async def search_discovery_logs(
    request: Request,
    q: Optional[str] = Query(None, max_length=100),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=30),
    sort_by: str = Query("created_at"),
    model_series: Literal["", "SKING_DDJ", "sking"] = Query(""),
    db: Session = Depends(get_db),
    current_user: Optional[models.User] = Depends(auth.get_current_user_optional)
):
    import re
    query = db.query(models.GenerationLog).filter(
        models.GenerationLog.is_public == True,
        models.GenerationLog.is_deleted == False,
        models.GenerationLog.status == "success"
    )

    if model_series:
        query = query.filter(
            func.substr(
                models.GenerationLog.model_version,
                1,
                len(model_series),
            ) == model_series
        )

    if q:
        q_stripped = q.strip()
        if q_stripped:
            has_chinese = bool(re.search(r"[\u4e00-\u9fa5]", q_stripped))
            min_len = 1 if has_chinese else 3
            if len(q_stripped) < min_len:
                raise HTTPException(
                    status_code=400,
                    detail=f"Search query must be at least {min_len} character(s)"
                )
            safe_q = q_stripped.replace('%', '\\%').replace('_', '\\_')
            query = query.filter(models.GenerationLog.name.ilike(f"%{safe_q}%"))

    # Sorting
    if sort_by == "likes":
        query = query.order_by(models.GenerationLog.likes_count.desc(), models.GenerationLog.created_at.desc())
    else:
        query = query.order_by(models.GenerationLog.created_at.desc())

    skip = (page - 1) * page_size
    total = query.count()
    logs = query.offset(skip).limit(page_size).all()
    
    results = []
    for log in logs:
        result_url = log.result_url
        
        user = db.query(models.User).filter(models.User.id == log.user_id).first()
        username = (user.public_username if user else None) or "Unknown"
        avatar_url = user.public_picture if user else None
        skin_url = user.skin_url if user else None
        
        is_liked = False
        if current_user:
            is_liked = db.query(models.UserLike).filter(
                models.UserLike.user_id == current_user.id,
                models.UserLike.log_id == log.id
            ).first() is not None
        
        results.append({
            "id": log.id,
            "prompt": log.prompt,
            "name": display_log_name(log),
            "result": result_url,
            "is_public": log.is_public,
            "likes_count": log.likes_count or 0,
            "is_liked": is_liked,
            "creator": {
                "id": log.user_id,
                "username": username,
                "avatar_url": avatar_url,
                "skin_url": skin_url
            },
            "timestamp": log.created_at.replace(tzinfo=None).isoformat() + "Z",
            "license": licenses.license_payload(log)
        })
        
    return backend_utils.paginate_response(results, total, page, page_size)



@router.get("/logs/{id}")
async def get_log(
    id: str,
    response: Response,
    timings: bool = False,
    db: Session = Depends(get_db),
    current_user: Optional[models.User] = Depends(auth.get_current_user_optional)
):
    """Get details for a single generation log"""
    log = db.query(models.GenerationLog).filter(
        models.GenerationLog.id == id,
        models.GenerationLog.is_deleted == False
    ).first()
    if not log:
        raise HTTPException(status_code=404, detail="Log not found")
        
    if not log.is_public:
        if not current_user or log.user_id != current_user.id:
            raise HTTPException(status_code=403, detail="Permission denied")
            
    # Get creator info
    user = db.query(models.User).filter(models.User.id == log.user_id).first()
    username = (user.public_username if user else None) or "Unknown"
    
    result_url = log.result_url
    source_url = log.source_url
    edited_image_url = log.edited_image_url
    image_to_skin_edited_image_url = log.image_to_skin_edited_image_url
            
    queue_pos = get_queue_position(db, log.id) if log.status in ACTIVE_GENERATION_STATUSES else 0
    has_feedback = False
    if current_user:
        has_feedback = db.query(models.UserFeedback.id).filter(
            models.UserFeedback.user_id == current_user.id,
            models.UserFeedback.log_id == log.id,
        ).first() is not None

    stages = {}
    if timings:
        response.headers["Cache-Control"] = "private, no-store"
        if current_user and current_user.id == log.user_id and log.status == "success":
            stages = await asyncio.to_thread(generation_timing.read, [log.id])
    return {
        "id": log.id,
        **({"stage_timing": stages[log.id]} if log.id in stages else {}),
        "name": display_log_name(log),
        "prompt": log.prompt,
        "mode": log.mode,
        "result": result_url,
        "source": source_url,
        "edited_image_url": edited_image_url,
        "image_to_skin_edited_image_url": image_to_skin_edited_image_url,
        "is_public": log.is_public,
        "status": log.status or "success",
        "error_msg": log.error_msg,
        "creator": {
            "id": log.user_id,
            "username": username,
            "avatar_url": user.public_picture if user else None,
            "skin_url": user.skin_url if user else None
        },
        "timestamp": log.created_at.replace(tzinfo=None).isoformat() + "Z",
        "likes_count": log.likes_count or 0,
        "is_liked": db.query(models.UserLike).filter(models.UserLike.user_id == current_user.id, models.UserLike.log_id == log.id).first() is not None if current_user else False,
        "model_version": f"{log.aux_model_version} + {log.model_version}" if log.aux_model_version else log.model_version,
        "parent": log.parent,
        "seed": log.seed,
        "n_step": log.n_step,
        "guidance": log.guidance,
        "queue_position": queue_pos,
        "is_pro": log.is_pro,
        "pro_priority": log.pro_priority,
        "license": licenses.license_payload(log),
        "has_feedback": has_feedback
    }

@router.get("/logs/{id}/derived")
async def get_derived_logs(
    id: str,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(auth.get_current_user)
):
    """Get all public skins derived from this skin (includes private if you are the owner)"""
    logs = db.query(models.GenerationLog).filter(
        models.GenerationLog.parent == id,
        models.GenerationLog.is_deleted == False,
        models.GenerationLog.status == "success"
    ).all()
    results = []
    for log in logs:
        if not log.is_public:
            if not current_user or log.user_id != current_user.id:
                continue
                
        result_url = log.result_url
            
        results.append({
            "id": log.id,
            "log_id": log.id,
            "name": display_log_name(log),
            "type": "image",
            "data": {
                "id": log.id,
                "result": result_url
            }
        })
    return {"items": results}

CONSUME_DELETE_QUOTA_SCRIPT = """
local current = redis.call('INCR', KEYS[1])
if current == 1 then
    redis.call('EXPIRE', KEYS[1], tonumber(ARGV[1]))
end
if current > tonumber(ARGV[2]) then
    redis.call('DECR', KEYS[1])
    return 0
end
return current
"""


def _consume_delete_quota_atomic(day_key: str, *, ttl_seconds: int = 2 * 24 * 3600, limit: int = 1) -> bool:
    try:
        result = redis_conn.eval(CONSUME_DELETE_QUOTA_SCRIPT, 1, day_key, ttl_seconds, limit)
        if isinstance(result, int):
            return result > 0
        # Fallback for unit-test FakeRedis doubles that do not execute Lua scripts.
        count = int(redis_conn.incr(day_key))
        if count == 1:
            redis_conn.expire(day_key, ttl_seconds)
        if count > limit:
            redis_conn.incr(day_key, -1)
            return False
        return True
    except Exception as exc:
        raise HTTPException(
            status_code=503,
            detail="Deletion quota service is temporarily unavailable.",
        ) from exc


def _rollback_delete_quota(day_key: str) -> None:
    try:
        redis_conn.incr(day_key, -1)
    except Exception:
        pass


@router.delete("/logs/{id}")
def delete_log(
    id: str,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(auth.get_current_user)
):
    from skin_withdrawal import begin, resume, validate_begin
    log = db.query(models.GenerationLog).filter_by(id=id).with_for_update().populate_existing().first()
    if not log:
        raise HTTPException(status_code=404, detail="Log not found")
    if log.user_id != current_user.id:
        raise HTTPException(status_code=403, detail="Permission denied")
    if log.is_deleted and not log.withdrawal:
        return {"message": "Creation deleted"}

    # Validate withdrawal preconditions before consuming daily free deletion quota.
    validate_begin(log)

    day_key = None
    if not current_user.is_pro_active and not log.withdrawal and not log.is_deleted:
        import datetime
        now = datetime.datetime.now(datetime.timezone.utc)
        day_key = f"delete_quota:{current_user.id}:{now.date()}"
        if not _consume_delete_quota_atomic(day_key):
            raise HTTPException(
                status_code=403,
                detail="Free users can only delete 1 skin per day. Please subscribe to Pro for unlimited deletions.",
            )

    was_public = bool(log.is_public)
    try:
        begin(db, log)
    except Exception:
        if day_key is not None:
            _rollback_delete_quota(day_key)
        raise

    if was_public:
        invalidate_discovery_cache()

    cancel_generation_jobs(log.id)
    resume(db, log)
    return {"message": "Creation deleted and public files withdrawn"}

@router.patch("/logs/{id}/name")
async def update_log_name(
    id: str,
    request: schemas.LogNameUpdateRequest,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(auth.get_current_user)
):
    log = db.query(models.GenerationLog).filter(models.GenerationLog.id == id).first()
    if not log:
        raise HTTPException(status_code=404, detail="Log not found")
    if log.user_id != current_user.id:
        raise HTTPException(status_code=403, detail="Permission denied")
    
    log.name = request.name
    db.commit()
    return {"message": "Name updated successfully"}

@router.post("/logs/{id}/feedback")
@limiter.limit(
    "5/minute; 50/day",
    key_func=get_authenticated_or_remote_address,
    override_defaults=False,
)
async def create_log_feedback(
    request: Request,
    id: str,
    payload: schemas.FeedbackCreate,
    db: Session = Depends(get_db),
    current_user: Optional[models.User] = Depends(auth.get_current_user_optional)
):
    log = db.query(models.GenerationLog).filter(
        models.GenerationLog.id == id,
        models.GenerationLog.is_deleted == False,
        models.GenerationLog.withdrawal.is_(None),
    ).first()
    if not log:
        raise HTTPException(status_code=404, detail="Log not found")
    if not log.is_public and (not current_user or log.user_id != current_user.id):
        raise HTTPException(status_code=403, detail="Permission denied")

    if current_user:
        existing_feedback = db.query(models.UserFeedback).filter(
            models.UserFeedback.user_id == current_user.id,
            models.UserFeedback.log_id == id,
        ).first()
        if existing_feedback:
            return {
                "status": "success",
                "message": "Feedback already submitted",
                "already_submitted": True
            }

    feedback = models.UserFeedback(
        user_id=current_user.id if current_user else None,
        log_id=id,
        is_good=payload.is_good
    )
    db.add(feedback)
    db.commit()
    db.refresh(feedback)
    
    print(f"[*] Quality Feedback received for log {id}: is_good={payload.is_good}")
    return {"status": "success", "message": "Feedback submitted successfully"}


def collect_active_generation_log_ids(queues, registry_classes, job_class):
    active_log_ids = set()

    def add_job_log_id(job):
        if job and job.args:
            active_log_ids.add(job.args[0])

    def add_registered_job(job_id, conn):
        try:
            job = job_class.fetch(job_id, connection=conn)
        except NoSuchJobError:
            # The job disappeared after enumeration. Redis errors, in contrast,
            # must reach the caller so deletion and duplicate recovery stop.
            return
        add_job_log_id(job)

    for q in queues:
        conn = getattr(q, "connection", None) or redis_conn
        for job in q.jobs:
            add_job_log_id(job)

        # RQ moves a dequeued job through an intermediate list before it is
        # registered as started. Treat that list as active too, otherwise a
        # recovery pass can duplicate a job during this short transition.
        intermediate_queue = getattr(q, "intermediate_queue", None)
        if intermediate_queue:
            for job_id in intermediate_queue.get_job_ids():
                add_registered_job(job_id, conn)

        for RegistryCls in registry_classes:
            registry = RegistryCls(name=q.name, connection=conn)
            try:
                registry_job_ids = registry.get_job_ids(cleanup=False)
            except TypeError:
                registry_job_ids = registry.get_job_ids()
            for job_id in registry_job_ids:
                add_registered_job(job_id, conn)
    return active_log_ids


def requeue_existing_dense_uv_stage_one_job(log: models.GenerationLog) -> bool:
    """Put an orphaned queued job hash back on its original RQ queue.

    Returns False only when the job hash no longer exists, allowing the caller
    to recreate the deterministic job from the database record. Existing jobs
    in any non-queued state are deliberately not resubmitted because stage one
    calls a billable external provider.
    """
    job_id = make_generation_job_id(log.id, "real_to_render")
    try:
        job = Job.fetch(job_id, connection=redis_conn)
    except NoSuchJobError:
        return False

    status = job.get_status(refresh=True)
    status_value = getattr(status, "value", status)
    if status_value != "queued":
        raise RuntimeError(
            f"Refusing to resubmit {job_id}: existing job status is "
            f"{status_value!r}"
        )
    if job.func_name != "tasks.submit_real_to_render":
        raise RuntimeError(
            f"Refusing to resubmit {job_id}: unexpected function "
            f"{job.func_name!r}"
        )
    render_queue, _ = skin_queues(log.model_version)
    if job.origin not in {render_queue, f"high_{render_queue}"}:
        raise RuntimeError(
            f"Refusing to resubmit {job_id}: unexpected queue "
            f"{job.origin!r}"
        )

    Queue(job.origin, connection=redis_conn).enqueue_job(job)
    print(f"[*] Requeued orphaned RQ job {job_id} on {job.origin}.")
    return True


def enqueue_recovered_generation_task(log: models.GenerationLog, is_pro_active: bool):
    if log.status in SECOND_STAGE_STATUSES:
        if uses_real_to_render_pipeline(log):
            return enqueue_render_to_uv_task(log, is_pro_active)
        if uses_image_to_skin_intermediate(log) and log.edited_result:
            return enqueue_image_to_skin_task(log, is_pro_active, "image/jpeg")
        if log.mode == "aigc_image_to_skin" and log.source:
            return enqueue_image_to_skin_task(log, is_pro_active, "image/png")

        # The DB says stage 2, but we do not have the stage-2 input. Fall back
        # to the persisted source and rerun stage 1 so the pipeline can rebuild it.
        log.status = "pending"

    if uses_real_to_render_pipeline(log) and log.provider_task_id:
        return enqueue_real_to_render_resume_task(log, is_pro_active)

    return enqueue_generation_task(log, is_pro_active, "image/png")


def _is_generation_log_recoverable(log: models.GenerationLog) -> bool:
    if (
        log is None
        or log.is_deleted
        or log.credits_refunded
        or log.withdrawal is not None
        or log.status not in RECOVERABLE_GENERATION_STATUSES
    ):
        return False
    if log.recoverable:
        return True
    if not uses_real_to_render_pipeline(log):
        return False
    if log.status in SECOND_STAGE_STATUSES:
        return True
    if (
        log.status in {"pending", "processing"}
        and log.image_to_skin_edited_result is None
        and log.result is None
    ):
        if log.provider_task_id is not None:
            return True
        if log.provider_submission_state in (None, "not_started"):
            return True
    return False


def _is_generation_cancelled_in_redis(log_id: str) -> bool:
    return bool(redis_conn.get(generation_cancellation_key(log_id)))


def _recover_q8_receipt(db: Session, log: models.GenerationLog) -> bool:
    """Recover a missing DS receipt. Return True if no queue submission is needed."""
    # The worker writes this seven-day marker in the same Redis transaction as
    # the result message and render enqueue. Replaying DS after that is a no-op.
    done = redis_conn.get(f"generation:q8:done:{log.id}")
    if done == b"sent":
        log.edited_result = q8_intermediate_key(log)
        if log.status == "pending":
            log.status = "processing"
    elif done == b"failed" and apply_generation_result_update(log, {
        "stage": Q8_STAGES[log.mode], "status": "failed", "error_msg": "Q8 reference generation failed",
    }):
        refund_generation_credits(db, log)
        return True
    return False


def re_enqueue_if_missing():
    import datetime
    from rq.job import Job
    from rq.registry import StartedJobRegistry, DeferredJobRegistry, ScheduledJobRegistry
    
    db = SessionLocal()
    try:
        stale_before = (
            datetime.datetime.now(datetime.timezone.utc)
            - datetime.timedelta(seconds=GENERATION_RECOVERY_MIN_AGE_SECONDS)
        )
        render_pipeline = or_(
            and_(sking_ddj_model_filter(), models.GenerationLog.mode == "aigc_image_to_skin"),
            and_(
                models.GenerationLog.model_version == SKING_DDJ_V137,
                or_(*(
                    and_(models.GenerationLog.mode == mode, models.GenerationLog.aux_model_version == aux)
                    for mode, aux in Q8_AUX_MODELS.items()
                )),
            ),
        )
        sking_ddj_second_stage = and_(
            render_pipeline,
            models.GenerationLog.status.in_(SECOND_STAGE_STATUSES),
        )
        sking_ddj_pending_stage_one = and_(
            render_pipeline,
            models.GenerationLog.status.in_({"pending", "processing"}),
            models.GenerationLog.provider_task_id.is_(None),
            or_(
                models.GenerationLog.provider_submission_state.is_(None),
                models.GenerationLog.provider_submission_state
                == "not_started",
            ),
            models.GenerationLog.image_to_skin_edited_result.is_(None),
            models.GenerationLog.result.is_(None),
        )
        sking_ddj_accepted_stage_one = and_(
            render_pipeline,
            models.GenerationLog.status.in_({"pending", "processing"}),
            models.GenerationLog.provider_task_id.is_not(None),
            models.GenerationLog.image_to_skin_edited_result.is_(None),
            models.GenerationLog.result.is_(None),
        )
        stale_logs = db.query(models.GenerationLog).filter(
            models.GenerationLog.is_deleted == False,
            models.GenerationLog.credits_refunded == False,
            models.GenerationLog.withdrawal.is_(None),
            models.GenerationLog.status.in_(RECOVERABLE_GENERATION_STATUSES),
            or_(
                models.GenerationLog.recoverable == True,
                sking_ddj_pending_stage_one,
                sking_ddj_accepted_stage_one,
                sking_ddj_second_stage,
            ),
            models.GenerationLog.created_at < stale_before,
        ).all()
        
        if not stale_logs:
            return
            
        print(f"[*] Found {len(stale_logs)} stale active task(s). Verifying in Redis...")
        
        queues = [
            Queue("queue_text_to_image", connection=redis_conn),
            Queue("high_queue_text_to_image", connection=redis_conn),
            Queue("queue_image_edit", connection=redis_conn),
            Queue("high_queue_image_edit", connection=redis_conn),
            Queue("queue_image_to_skin", connection=redis_conn),
            Queue("high_queue_image_to_skin", connection=redis_conn),
            *(Queue(name, connection=redis_conn) for name in SKIN_QUEUE_NAMES),
        ]
        
        active_log_ids = collect_active_generation_log_ids(
            queues,
            [StartedJobRegistry, DeferredJobRegistry, ScheduledJobRegistry],
            Job,
        )
                        
        re_enqueued_count = 0
        for candidate in stale_logs:
            if candidate.id in active_log_ids:
                continue

            try:
                if _is_generation_cancelled_in_redis(candidate.id):
                    print(f"[*] Skipping cancelled generation {candidate.id}.")
                    continue
            except Exception as cancel_check_err:
                print(
                    f"[!] Could not verify cancellation state for {candidate.id}: "
                    f"{cancel_check_err}; skipping recovery."
                )
                continue

            try:
                log = (
                    db.query(models.GenerationLog)
                    .filter(models.GenerationLog.id == candidate.id)
                    .with_for_update(skip_locked=True)
                    .populate_existing()
                    .first()
                )
                if log is None or not _is_generation_log_recoverable(log):
                    db.rollback()
                    continue
                if _is_generation_cancelled_in_redis(log.id):
                    db.rollback()
                    continue
                if is_q8_generation(log) and not log.edited_result and _recover_q8_receipt(db, log):
                    db.commit()
                    continue

                print(f"[*] Task {log.id} missing from Redis. Re-enqueueing...")
                user = db.query(models.User).filter(models.User.id == log.user_id).first()

                reused_job = False
                if (
                    uses_real_to_render_pipeline(log)
                    and (not is_q8_generation(log) or log.edited_result)
                    and log.status in {"pending", "processing"}
                    and not log.provider_task_id
                    and not log.image_to_skin_edited_result
                    and not log.result
                ):
                    reused_job = requeue_existing_dense_uv_stage_one_job(log)

                if not reused_job:
                    enqueue_recovered_generation_task(
                        log,
                        bool(user and user.is_pro_active),
                    )
                db.commit()
                re_enqueued_count += 1
            except Exception as e:
                db.rollback()
                print(f"[*] Failed to re-enqueue {candidate.id}: {e}")
                    
        if re_enqueued_count > 0:
            print(f"[*] Successfully recovered {re_enqueued_count} tasks.")
            
    except Exception as e:
        print("Re-enqueue logic error:", e)
    finally:
        db.close()

async def start_pending_recovery_job():
    import asyncio
    while True:
        try:
            await asyncio.to_thread(re_enqueue_if_missing)
        except Exception as e:
            print("Recovery job loop error:", e)
        await asyncio.sleep(60 * 2) # Check every two minutes
