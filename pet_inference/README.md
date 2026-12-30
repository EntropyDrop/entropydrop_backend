# Photo to Voxel Pet

From the backend root, install `pet_inference/requirements.txt` and keep
`data/pet-v1.json` alongside the package. The worker needs a local Qwen4
vision service. `PET_QWEN_BASE_URL` defaults to `http://127.0.0.1:8796/v1`.

```python
from pet_inference import infer_pet

design = infer_pet(image_bytes)
species, config = design["species"], design["config"]
```

The input must be one JPEG, PNG or WebP frame up to 20 MiB and 25 million
pixels. Inference sends one oriented, metadata-free RGB thumbnail, at most
800 pixels on the long side, to the configured endpoint. It never writes
the original or the thumbnail to disk.

Qwen selects a starting preset, visible traits and fur colors. The worker
checks those values against the workshop options and samples local color
medians at the suggested fur positions. Hidden parts and proportions retain
the preset defaults. Cats use the editor's pattern masks. Dogs can also
carry individual markings, including asymmetric patches. Breed and hidden
features are estimates and remain editable.

The dog `husky` mask uses `coat` for the outer forehead and back and `accent`
for the blaze, muzzle, chest and legs. The model labels its sampling points
`cap` and `chest` for this pattern. Both patches must clearly match the
opposite estimates before the worker swaps them. Fur brightness alone cannot
establish which color belongs to which region. Existing saved designs and
the export format are unchanged.

The worker raises `ValueError` for an invalid image or a subject other than
one pet, and `RuntimeError` for an unavailable service or unusable response.

## Development

Run `python -m unittest pet_inference.test_inference` without a model service.
When editor presets change, run `node pet_inference/export_presets.mjs`
with the frontend checkout beside the backend. Refresh `data/pet-v1.json`
with the frontend schema exporter if the option lists change.
