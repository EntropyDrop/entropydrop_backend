"""DS entry point. The local check never reads credentials or connects to Redis."""
from importlib.util import module_from_spec, spec_from_file_location
import os
from pathlib import Path
import sys

import pet_text_worker

ROOT = Path(__file__).resolve().parent
PHOTO = ROOT.parent / "pet-photo-prod"


def main():
    if sys.argv[1:] == ["--check"]:
        pet_text_worker.check_ready()
        print("Qwen4 direct text-to-pet ready. Activation file exists:", (ROOT / "run/worker.env").is_file())
        return
    if sys.argv[1:] or os.environ.get("PET_TEXT_WORKER_ENABLED") != "1":
        raise SystemExit("Text pet worker disabled")
    # Use the existing local tunnel and permissions check. No copied credentials
    # or fallback to the main application Redis. Import does not start the worker.
    spec = spec_from_file_location("pet_photo_prod_launch", PHOTO / "launch.py")
    production = module_from_spec(spec)
    spec.loader.exec_module(production)
    os.environ["PET_PHOTO_REDIS_URL"] = production.production_url()
    pet_text_worker.main()


if __name__ == "__main__":
    main()
