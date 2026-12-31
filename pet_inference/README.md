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
pixels. Inference uses an oriented, metadata-free RGB thumbnail of at most
800 pixels on the long side for requests to the configured endpoint. It never writes
the original or the thumbnail to disk.

Qwen selects a starting preset, visible traits and fur colors. The worker
checks those values against the workshop options and samples local color
medians at the suggested fur positions. The original point format is
`[x,y]`. For multiple points, inspect up to eight pairs per region, discard
duplicates, background outliers and points that fit the other color better,
then combine the local medians per channel. Limit multi-point corrections
to 20 levels per channel and preserve estimated daylight whites in shade.
Hidden parts and proportions usually retain the preset defaults. A cropped
tabby with a pigmented muzzle and underside and no visible paws may inherit
the coat color on its paws. Cats use the editor's pattern masks. Dogs can also
carry individual markings, including asymmetric patches. Breed and hidden
features are estimates and remain editable.

The dog `husky` mask uses `coat` for the outer forehead and back and `accent`
for the blaze, muzzle, chest and legs. The model labels its sampling points
`cap` and `chest` for this pattern. Both patches must clearly match the
opposite estimates before the worker swaps them. Fur brightness alone cannot
establish which color belongs to which region.

The first prompt stays unchanged. The worker can send the same thumbnail to
the same model at most once more for a region check. This request uses a
15-second socket timeout and is skipped after a slow first request. Failure
keeps the first design.

- On tabby and spotted cats, check the muzzle, cheeks, bib and paws separately.
  A small white muzzle does not imply a white chest. To override a reported
  white bib, require colored fur across neighborhoods of the chest samples.
  For conflicting tuxedo colors, check where the dark cap ends. The worker
  can also check a missing ginger patch on a calico. Optional cat colors are
  `bellyColor`, `pawColor`, `backColor`, `muzzleColor` and `cheekColor`.
- For a two-color calico face, require ordered samples on both sides of the
  image before setting `calicoFace` to `flipped`. The body keeps its colors.
- Derive `faceStyle` (hound, bulldog or chihuahua), `earStyle` (butterfly,
  pointed, drop or button), `bodyLength` and `headHeight` from compatible
  traits. Hounds can get a second look at the hanging ears and muzzle.
  Spotted dogs, bulldog faces and masked dogs with button ears can use
  paired outer-ear samples. All checks share one follow-up request.

Omitted fields preserve the original rendering. See
[schema and rollout order](../docs/pets.md#rollout-order-for-optional-fields).

The worker raises `ValueError` for an invalid image or a subject other than
one pet, and `RuntimeError` for an unavailable service or unusable response.

## Development

Run `python -m pytest pet_inference` without a model service.
When editor presets change, run `node pet_inference/export_presets.mjs`
with the frontend checkout beside the backend. Refresh `data/pet-v1.json`
with the frontend schema exporter if the option lists change.
