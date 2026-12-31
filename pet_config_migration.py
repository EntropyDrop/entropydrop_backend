"""Canonical workshop configuration and in-place migration of the two independent snapshots."""
import json
from pathlib import Path
import re

from sqlalchemy import JSON, Integer, String, column, select, table


SCHEMA = json.loads((Path(__file__).resolve().parent / "data/pet-v1.json").read_text())
CAT_DEFAULTS = {"face": "classic", "head": "standard", "cheeks": "auto", "nose": "auto"}
COLOR = re.compile(r"#[0-9a-fA-F]{6}")


def canonical_config(species: str, config: dict) -> dict:
    """Accept the canonical engine output, never photos, HTML, URLs or arbitrary extra fields."""
    invalid = ValueError("invalid_pet")
    if species not in ("cat", "dog") or not isinstance(config, dict):
        raise invalid
    if species == "cat":
        # Historical defaults, including Ragdolls saved before the face redesign.
        # Explicit nulls are still invalid. Never infer new controls from breed.
        config = {**CAT_DEFAULTS, **config}
    schema = SCHEMA[species]
    fields = {*schema["options"], *schema["colors"], "bodyScale", "legScale"}
    optional_colors = schema.get("optionalColors", ())
    optional_options = schema.get("optionalOptions", {})
    allowed = fields | set(optional_colors) | set(optional_options)
    if species == "dog":
        allowed.update(("marks", "markingMap"))
    if not fields <= config.keys() <= allowed:
        raise invalid
    for key, values in (schema["options"] | optional_options).items():
        if key in config and config[key] not in values:
            raise invalid
    for key in (*schema["colors"], *optional_colors):
        if key not in config:
            continue
        value = config[key]
        if species == "cat" and (key, value) in (("eyes", "odd"), ("nose", "auto")):
            continue
        if not isinstance(value, str) or not COLOR.fullmatch(value):
            raise invalid
    for key, low, high in (("bodyScale", 70, 145), ("legScale", 55, 155)):
        value = config[key]
        if type(value) is not int or not low <= value <= high or value % 5:
            raise invalid
    if "marks" in config:
        marks = config["marks"]
        if not isinstance(marks, dict) or any(
            key not in schema["marks"] or not isinstance(value, str) or not COLOR.fullmatch(value)
            for key, value in marks.items()
        ):
            raise invalid
    if "markingMap" in config:
        grid = config["markingMap"]
        sizes = schema["grids"][config["muzzle"]]
        if not isinstance(grid, dict) or "face" not in grid or grid.keys() - sizes.keys():
            raise invalid
        for key, rows in grid.items():
            w, h = sizes[key]
            if not isinstance(rows, list) or len(rows) != h or any(
                not isinstance(row, str) or len(row) != w or set(row) - set(schema["pixels"])
                for row in rows
            ):
                raise invalid
    return config


# Avoid loading ORM entities, photos, account data or application settings.
_PETS = table("pets", column("id", String), column("species", String),
              column("schema_version", Integer), column("config", JSON))
_RESULTS = table("pet_photo_jobs", column("id", String), column("result", JSON))


def migrate_pet_configs(connection, *, apply=False) -> dict[str, int]:
    """Call inside engine.begin(). Invalid input anywhere prevents all writes.

    Pending counts are measured before writes. A second dry run verifies the
    committed state. Never log identifiers, designs, or malformed raw values.
    """
    if not connection.in_transaction():
        raise RuntimeError("An explicit transaction is required")
    if apply:
        if connection.dialect.name == "postgresql":
            # Permit ordinary reads and serialize backfills, edits and job
            # settlement. Exclude SELECT FOR UPDATE too so the backfill can
            # never wait on a job lock held by a writer waiting on this table.
            connection.exec_driver_sql(
                "LOCK TABLE pet_photo_jobs, pets IN EXCLUSIVE MODE NOWAIT")
        elif connection.dialect.name == "sqlite":
            if not connection.connection.driver_connection.in_transaction:
                connection.exec_driver_sql("BEGIN IMMEDIATE")
        else:
            raise RuntimeError("Unsupported migration database")
    report = {f"{source}_{key}": 0 for source in ("pets", "results")
              for key in ("scanned", "pending", "updated", "invalid")}
    changes = []
    for source, target, query in (
        ("pets", _PETS, select(_PETS)),
        ("results", _RESULTS, select(_RESULTS).where(_RESULTS.c.result.is_not(None))),
    ):
        for row in connection.execute(query.execution_options(yield_per=256)):
            report[source + "_scanned"] += 1
            try:
                if source == "pets":
                    if row.schema_version != 1:
                        raise ValueError("unsupported_schema")
                    before = row.config
                    after = canonical_config(row.species, before)
                else:
                    before = row.result
                    if not isinstance(before, dict):
                        raise ValueError("invalid_result")
                    config = canonical_config(before.get("species"), before.get("config"))
                    after = {**before, "config": config}
            except ValueError:
                report[source + "_invalid"] += 1
                continue
            if before != after:
                report[source + "_pending"] += 1
                if apply:
                    changes.append((source, target, row.id, after))
    report["invalid"] = report["pets_invalid"] + report["results_invalid"]
    if not report["invalid"]:
        for source, target, identifier, after in changes:
            field = "config" if source == "pets" else "result"
            updated = connection.execute(target.update().where(target.c.id == identifier).values({field: after}))
            if updated.rowcount != 1:
                raise RuntimeError("Pet configuration migration lost a row")
            report[source + "_updated"] += 1
    return report
