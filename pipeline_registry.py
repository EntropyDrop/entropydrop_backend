from dataclasses import dataclass, replace
from types import MappingProxyType


SKING_DDJ_V137 = "SKING_DDJ_v137"
SKING_DDJ_V131 = "SKING_DDJ_v131"
SKING_DDJ_V130 = "SKING_DDJ_v130"
SKING_DDJ_V101C = "SKING_DDJ_v101c"
SKING_DDJ_V104B = "SKING_DDJ_v104b"
SKING_DDJ_V104 = "SKING_DDJ_v104"
SKING_DDJ_V61B = "SKING_DDJ_v61b"
SKING_DDJ_MODEL_PREFIX = "SKING_DDJ_"

# These input modes have exactly one supported preparation model each.
Q8_AUX_MODELS = {
    "aigc_text_to_skin": "z_image",
    "aigc_image_edit_to_skin": "flux_4b",
}
Q8_STAGES = {
    "aigc_text_to_skin": "text_to_image",
    "aigc_image_edit_to_skin": "image_edit",
}


def is_q8_generation(log) -> bool:
    # Paid jobs still need recovery and withdrawal after an admission gate closes.
    return (
        log.mode in Q8_AUX_MODELS
        and log.model_version == SKING_DDJ_V137
        and log.aux_model_version == Q8_AUX_MODELS[log.mode]
    )


def q8_intermediate_key(log) -> str:
    folder = "text_to_image_intermediate" if Q8_STAGES[log.mode] == "text_to_image" else "image_edit"
    return f"{folder}/{log.id}.jpg"


# Queue names are internal constants. Never interpolate untrusted model names.
# v137 polling, retries and UV repair stay on the dedicated render worker.
REAL_TO_RENDER = "queue_real_to_render"
RENDER_TO_UV = "queue_render_to_uv"
V137_RENDER = "queue_real_to_render_v137"
V137_REPAIR = "queue_render_to_uv_v137"
SKIN_QUEUE_NAMES = tuple(
    prefix + queue
    for queue in (REAL_TO_RENDER, RENDER_TO_UV, V137_RENDER, V137_REPAIR)
    for prefix in ("", "high_")
)


def skin_queues(model_version: str | None) -> tuple[str, str]:
    if model_version == SKING_DDJ_V137:
        return V137_RENDER, V137_REPAIR
    return REAL_TO_RENDER, RENDER_TO_UV


@dataclass(frozen=True)
class SkinPipelineSpec:
    prompt_file: str
    template_files: tuple[str, ...]
    provider_model: str
    image_size: str
    aspect_ratio: str
    dense_uv_checkpoint_file: str
    DMR_mappings_dir: str

    def to_task_payload(self) -> dict[str, object]:
        """Return primitives that can safely cross the RQ boundary."""
        return {
            "prompt_file": self.prompt_file,
            "template_files": list(self.template_files),
            "provider_model": self.provider_model,
            "image_size": self.image_size,
            "aspect_ratio": self.aspect_ratio,
            "dense_uv_checkpoint_file": self.dense_uv_checkpoint_file,
            "DMR_mappings_dir": self.DMR_mappings_dir,
        }


_V104B_PIPELINE = SkinPipelineSpec(
    prompt_file="real_to_render3.zh-hans.txt",
    template_files=(
        "template51.png",
        "template66.png",
        "template67.png",
        "template68.png",
        "template73.png",
    ),
    provider_model="nano-banana-pro",
    image_size="1K",
    aspect_ratio="1:1",
    dense_uv_checkpoint_file="SKING_DDJ_v104/parser.pt",
    DMR_mappings_dir="mappings_256x512",
)

# Keep the retired pipeline available for callbacks and recovery of in-flight jobs.
# v101c changes only the UV release; generation assets and settings stay identical.
MODEL_PIPELINES = MappingProxyType(
    {
        SKING_DDJ_V131: replace(
            _V104B_PIPELINE,
            dense_uv_checkpoint_file="SKING_DDJ_v131/parser.pt",
            DMR_mappings_dir="SKING_DDJ_v131/mappings",
        ),
        SKING_DDJ_V137: replace(
            _V104B_PIPELINE,
            provider_model=SKING_DDJ_V137,
            dense_uv_checkpoint_file="SKING_DDJ_v131/parser.pt",
            DMR_mappings_dir="SKING_DDJ_v131/mappings",
        ),
        SKING_DDJ_V130: replace(
            _V104B_PIPELINE,
            dense_uv_checkpoint_file="SKING_DDJ_v130/parser.pt",
            DMR_mappings_dir="SKING_DDJ_v130/mappings",
        ),
        SKING_DDJ_V101C: replace(
            _V104B_PIPELINE,
            dense_uv_checkpoint_file="SKING_DDJ_v101c/parser.pt",
        ),
        SKING_DDJ_V104B: _V104B_PIPELINE,
    }
)


def is_sking_ddj_model(model_version: str | None) -> bool:
    return bool(model_version and model_version in MODEL_PIPELINES)


def get_pipeline(model_version: str) -> SkinPipelineSpec:
    try:
        return MODEL_PIPELINES[model_version]
    except KeyError as exc:
        raise ValueError(
            f"Unsupported skin pipeline model: {model_version!r}"
        ) from exc
