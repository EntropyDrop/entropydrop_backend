"""Opt-in text pet jobs share the owner lock, receipt, quota and recovery path."""
from datetime import datetime, timedelta, timezone
import json
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest
from redis.exceptions import RedisError
from sqlalchemy import event
from sqlalchemy.exc import StatementError

import pet_photo as jobs
import pet_inference.text as direct
import pet_text_worker as worker
from models import CreditLog, Pet, PetPhotoJob, PetReferenceImage, PetTextPrompt
from test_pet_photo import URL, queue, status, submit, sweep
from test_pets import CAT, DOG, login, payload, set_plan

TEXT = "/api/pets/text-jobs"
SECRET = "Do not persist these words"


def request(client, **values):
    data = {"request_id": str(uuid4()), "is_public": "true", "species": "dog",
            "public_license_consent": "true", "prompt": SECRET, **values}
    return client.post(TEXT, data=data)


@pytest.fixture()
def text_queue(queue, monkeypatch):
    monkeypatch.setattr(jobs.settings, "PET_TEXT_ENABLED", True)
    queue.text = Mock()
    queue.high_text = Mock()
    monkeypatch.setattr(jobs, "_text_queue", lambda high: queue.high_text if high else queue.text)
    return queue


def test_text_disabled_by_default(client, db, queue, monkeypatch):
    monkeypatch.setattr(jobs.settings, "PET_TEXT_ENABLED", False)
    assert "text_enabled" not in client.get(URL).json()
    assert request(client).status_code == 503
    assert client.get(URL + "/queue-status?mode=text").status_code == 503
    assert queue.owner.credits == 20 and not db.query(PetPhotoJob).count()
    assert not queue.redis.mock_calls
    assert submit(client).status_code == 202


@pytest.mark.parametrize("fields,expected", [
    ({"prompt": "   "}, 422), ({"prompt": "x" * 301}, 422), ({"prompt": "x\x00y"}, 422),
    ({"prompt": "\u200e"}, 422), ({"species": "rabbit"}, 422),
    ({"public_license_consent": "false"}, 400), ({"is_public": "false"}, 403),
])
def test_validate_before_charge(client, db, text_queue, fields, expected):
    response = request(client, **fields)
    assert response.status_code == expected
    assert not db.query(PetPhotoJob).count() and not db.query(CreditLog).count()
    assert not text_queue.redis.mock_calls


@pytest.mark.parametrize("extra", [
    ("file", ("private.jpg", b"private content", "image/jpeg")),
    ("is_public", (None, "false")),
    ("public_license_consent", (None, "false")),
    ("retain_reference", (None, "true")),
])
def test_text_rejects_mixed_or_ambiguous_form_before_charging(client, db, text_queue, extra):
    fields = {"request_id": str(uuid4()), "is_public": "true", "public_license_consent": "true",
              "species": "dog", "prompt": SECRET}
    response = client.post(TEXT, files=[*((k, (None, v)) for k, v in fields.items()), extra])
    assert response.status_code == 422 and response.json() == {"detail": "invalid_pet_prompt"}
    assert not db.query(PetPhotoJob).count() and not db.query(CreditLog).count()
    assert not text_queue.redis.mock_calls


@pytest.mark.parametrize("pro", [False, True])
def test_text_receipt_does_not_publish_or_persist_prompt(client, db, text_queue, pro, login, monkeypatch, sweep):
    q = text_queue
    if pro:
        set_plan(db, q.owner, "active")
    assert client.get(URL).json()["text_enabled"] is True
    args = {"request_id": str(uuid4()), "is_public": str(not pro).lower(), "species": "cat"}
    response = request(client, **args)
    receipt = response.json()
    assert response.status_code == 202 and receipt["species"] == "cat" and receipt["mode"] == "text"
    assert "no-store" in response.headers["cache-control"] and SECRET not in response.text
    assert request(client, **args).json() == receipt
    assert request(client, request_id=receipt["request_id"], species="dog").status_code == 409
    assert submit(client, receipt["request_id"]).status_code == 409
    assert q.owner.credits == 15 and db.query(CreditLog).one().amount == -5
    if not pro:
        assert submit(client).status_code == 429
    job = db.query(PetPhotoJob).one()
    assert job.text_species == "cat" and job.auto_save and job.pro_priority == pro
    assert SECRET not in repr(vars(job))
    pipe = q.redis.pipeline.return_value
    pipe.set.assert_called_once()
    key, raw = pipe.set.call_args.args
    assert key == worker.INPUT_PREFIX + job.id and pipe.set.call_args.kwargs["ex"] == jobs.WAIT_SECONDS
    assert json.loads(raw) == {"species": "cat", "prompt": SECRET}
    target = q.high_text if pro else q.text
    target.enqueue_call.assert_called_once()
    call = target.enqueue_call.call_args
    assert call.args == ("pet_text_worker.generate",) and call.kwargs["args"] == (job.id,)
    assert call.kwargs["timeout"] == worker.RUN_SECONDS and SECRET not in repr(call)
    assert call.kwargs["job_id"] == f"generation_{job.id}_text_to_pet"
    assert "rq:queue:" + worker.QUEUE in q.redis.eval.call_args.args
    monkeypatch.setattr(jobs.settings, "PET_TEXT_ENABLED", False)
    assert request(client, **args).json() == receipt
    q.task.get_status.return_value = "finished"
    q.task.return_value.return_value = {"species": "cat", "config": CAT, "prompt": SECRET}
    sweep()
    saved = status(client, receipt).json()
    pet = db.query(Pet).one()
    assert pet.source_type == "text-to-pet" and pet.is_public is (not pro)
    assert saved["status"] == "completed" and saved["saved_pet_id"] == pet.id
    assert not db.query(PetReferenceImage).count() and not db.query(PetTextPrompt).count()
    q.redis.get.assert_not_called()
    q.redis.delete.assert_called_once_with(key)
    assert SECRET not in repr(saved) + repr(pet.config)
    history = client.get(URL).json()
    assert history["items"][0]["mode"] == "text" and SECRET not in repr(history)
    detail = client.get("/api/pets/" + pet.id)
    assert detail.json()["source_type"] == "text-to-pet" and not detail.json().get("has_reference")
    assert SECRET not in detail.text and job.id not in detail.text
    assert client.get(f"/api/pets/{pet.id}/reference").status_code == 404
    login("B")
    assert status(client, receipt).status_code == 404 and not client.get(URL).json()["items"]
    assert client.get("/api/pets/" + pet.id).status_code == (404 if pro else 200)
    assert client.post("/api/pets", json={**payload(), "photo_job_id": job.id}).status_code == 422
    login("A")
    new = client.post("/api/pets", json={**payload(), "photo_job_id": job.id, "is_public": not pro})
    assert new.status_code == 201 and new.json()["source_type"] == "text-to-pet"


@pytest.mark.parametrize("result,diagnostic", [
    ({"species": "cat", "config": CAT}, "pet_species_mismatch"),
    ({"species": "dog", "config": {**DOG, "prompt": SECRET}}, "invalid_result"),
    ({"error": "pet_reference_unavailable"}, "pet_reference_unavailable"),
    ({"error": "pet_reference_rejected"}, "pet_reference_rejected"),
    ({"error": "pet_text_rejected"}, "pet_text_rejected"),
    ({"error": "pet_model_unavailable"}, "pet_model_unavailable"),
    ({"error": "pet_text_expired"}, "pet_text_expired"),
    ({"error": SECRET}, None),
])
def test_invalid_results_refund_once_and_keep_private_diagnostics(client, db, text_queue, result, diagnostic):
    receipt = request(client).json()
    text_queue.task.get_status.return_value = "finished"
    text_queue.task.return_value.return_value = result
    for _ in range(2):
        output = status(client, receipt).json()
        assert output["credits_refunded"] and output["status"] == "failed"
        assert SECRET not in repr(output)
    row = db.query(PetPhotoJob).one()
    assert row.monitor_failure == diagnostic and row.result is None and text_queue.owner.credits == 20
    assert sorted(log.amount for log in db.query(CreditLog)) == [-5, 5]
    assert db.query(Pet).count() == 0


def test_worker_absent_or_enqueue_failure(client, db, text_queue, caplog):
    text_queue.workers.return_value = []
    assert request(client).status_code == 503
    assert not db.query(CreditLog).count()
    text_queue.workers.return_value = [object()]
    text_queue.redis.pipeline.return_value.execute.side_effect = RedisError(SECRET)
    output = request(client).json()
    assert output["status"] == "failed" and output["credits_refunded"] and text_queue.owner.credits == 20
    assert SECRET not in caplog.text


def test_text_upgrade_timeout_and_independent_polling(client, db, text_queue, monkeypatch):
    receipt = request(client).json()
    set_plan(db, text_queue.owner, "active")
    promote = Mock(return_value=True)
    monkeypatch.setattr(jobs, "promote_job", promote)
    row = db.query(PetPhotoJob).one()
    status(client, receipt)
    promote.assert_called_once_with(text_queue.redis, row.id, jobs._rq_id(row.id, True), worker.QUEUE)
    assert row.pro_priority
    row.created_at -= timedelta(seconds=jobs.WAIT_SECONDS + 3)
    db.commit()
    text_queue.task.get_status.return_value = "started"
    assert status(client, receipt).json()["status"] == "processing"
    assert not status(client, receipt).json()["credits_refunded"]
    row.created_at -= timedelta(seconds=worker.RUN_SECONDS + 15)
    db.commit()
    assert status(client, receipt).json()["credits_refunded"]
    assert text_queue.owner.credits == 20


@pytest.mark.parametrize("public", [True, False])
def test_text_details_stay_on_original_pet_and_follow_visibility(client, db, text_queue, login, sweep, public):
    queue = text_queue
    if not public:
        set_plan(db, queue.owner, "active")
    prompt = "Blue eyes  & fluffy tail\n小猫 <test>"
    args = dict(request_id=str(uuid4()), is_public=str(public).lower(), species="cat",
                prompt=prompt.replace("\n", "\r\n"), retain_generation_details="true",
                public_license_consent=str(public).lower())
    receipt = request(client, **args).json()
    assert "prompt" not in receipt and "has_reference" not in receipt
    row = db.query(PetPhotoJob).one()
    assert row.retain_generation_details and "Blue eyes" not in repr(vars(row))
    # A replay cannot switch retention, replace the input or change visibility.
    assert request(client, **{**args, "prompt": SECRET, "retain_generation_details": "false"}).json() == receipt
    original, task = queue.redis.pipeline.return_value.set.call_args_list
    assert original.args == (jobs.TEXT_PROMPT_PREFIX + row.id, prompt)
    assert original.kwargs["ex"] == jobs.TEXT_SETTLEMENT_TIMEOUT
    assert json.loads(task.args[1]) == {"species": "cat", "prompt": prompt}
    assert not db.query(PetReferenceImage).count() and not db.query(PetTextPrompt).count()
    queue.redis.get.return_value = prompt.encode()
    queue.redis.mget.side_effect = AssertionError("text settlement must not wait for a JPEG")
    queue.task.get_status.return_value = "finished"
    queue.task.return_value.return_value = {"species": "cat", "config": CAT, "prompt": SECRET, "image": SECRET}
    sweep()
    sweep()
    pet = db.query(Pet).one()
    assert db.query(CreditLog).one().amount == -5
    assert db.query(PetReferenceImage).count() == 0
    attachment = db.query(PetTextPrompt).one()
    assert attachment.pet_id == pet.id and attachment.prompt == prompt
    queue.redis.get.assert_called_once_with(jobs.TEXT_PROMPT_PREFIX + row.id)
    queue.redis.delete.assert_called_once_with(worker.INPUT_PREFIX + row.id, jobs.TEXT_PROMPT_PREFIX + row.id)
    path = "/api/pets/" + pet.id
    for response in (client.get(URL), status(client, receipt), client.get("/api/pets?scope=mine"),
                     client.get("/api/pets?scope=discover")):
        assert "Blue eyes" not in response.text and "has_reference" not in response.text
    assert "Blue eyes" not in repr(row.result) and SECRET not in repr(row.result)

    def verify_access(viewer, allowed):
        login(viewer)
        detail, reference = client.get(path), client.get(path + "/reference")
        assert detail.status_code == (200 if allowed else 404)
        assert reference.status_code == 404
        assert reference.headers["cache-control"] == "private, no-store"
        if allowed:
            assert detail.headers["cache-control"] == "private, no-store"
            assert detail.json()["prompt"] == prompt and "has_reference" not in detail.json()
            assert SECRET not in detail.text and row.id not in detail.text
        else:
            assert "Blue eyes" not in detail.text

    verify_access("A", True)
    verify_access("B", public)
    verify_access(None, public)
    login("A")
    set_plan(db, queue.owner, "active")
    for source in ({"parent_id": pet.id}, {"photo_job_id": row.id}):
        copy = client.post("/api/pets", json={**payload(), **source, "is_public": True})
        assert copy.status_code == 201
        other = "/api/pets/" + copy.json()["id"]
        other_details = client.get(other).json()
        assert "prompt" not in other_details and "has_reference" not in other_details
        assert client.get(other + "/reference").status_code == 404
    assert client.patch(path, json={"name": "Moon", "revision": 1}).json()["prompt"] == prompt
    assert client.patch(path, json={"is_public": not public, "revision": 2}).status_code == 200
    verify_access(None, not public)
    verify_access("B", not public)
    queue.owner.deletion_frozen_at = datetime.now(timezone.utc)
    db.commit()
    for viewer in (None, "B", "A"):
        verify_access(viewer, False)
    queue.owner.deletion_frozen_at = None
    db.commit()
    verify_access("A", True)
    assert client.delete(path + "?revision=2").status_code == 409
    assert client.get(URL).json()["items"][0]["saved_pet_id"] == pet.id
    assert client.delete(path + "?revision=3").status_code == 204
    verify_access("A", False)
    assert not db.query(PetReferenceImage).count() and not db.query(PetTextPrompt).count()
    assert not client.get(URL).json()["items"]
    assert row.result is None and row.saved_pet_id is None
    assert client.get(other).status_code == 200 and db.query(Pet).count() == 2
    deleted = status(client, receipt).json()
    assert deleted["status"] == "completed" and deleted["deleted"] and deleted["result"] is None
    assert request(client, **args).json() == deleted
    assert client.post("/api/pets", json={**payload(), "photo_job_id": row.id}).status_code == 422
    assert db.query(CreditLog).one().amount == -5 and not row.credits_refunded
    queue.redis.pipeline.assert_called_once()


@pytest.mark.parametrize("raw", [None, bytes([255]), b" ", b"cat" * 101, b"bad\0input"])
def test_missing_or_invalid_saved_prompt_refunds_once(client, db, text_queue, sweep, raw):
    receipt = request(client, retain_generation_details="true").json()
    text_queue.redis.get.return_value = raw
    text_queue.task.get_status.return_value = "finished"
    text_queue.task.return_value.return_value = {"species": "dog", "config": DOG}
    sweep()
    sweep()
    assert status(client, receipt).json()["credits_refunded"] is True
    assert sorted(log.amount for log in db.query(CreditLog)) == [-5, 5]
    assert not db.query(Pet).count() and not db.query(PetReferenceImage).count()
    assert not db.query(PetTextPrompt).count()
    assert db.query(PetPhotoJob).one().monitor_failure == "pet_prompt_unavailable"
    assert len(text_queue.redis.delete.call_args.args) == 2


def test_redis_retry_does_not_drop_the_prompt(client, db, text_queue, sweep):
    receipt = request(client, retain_generation_details="true").json()
    text_queue.redis.get.side_effect = [RedisError("offline"), b"Dog"]
    text_queue.task.get_status.return_value = "finished"
    text_queue.task.return_value.return_value = {"species": "dog", "config": DOG}
    sweep()
    text_queue.redis.delete.assert_not_called()
    assert not db.query(Pet).count()
    sweep()
    assert status(client, receipt).json()["status"] == "completed"
    assert db.query(PetTextPrompt).one().prompt == "Dog"
    assert db.query(CreditLog).one().amount == -5


def test_prompt_insert_failure_keeps_input_out_of_logs_and_retries(client, db, text_queue, sweep, caplog):
    receipt = request(client, retain_generation_details="true").json()
    text_queue.redis.get.return_value = SECRET.encode()
    text_queue.task.get_status.return_value = "finished"
    text_queue.task.return_value.return_value = {"species": "dog", "config": DOG}

    def interrupt(conn, cursor, statement, parameters, context, executemany):
        if statement.startswith("INSERT INTO pet_text_prompts"):
            raise StatementError("insert interrupted", statement, parameters, RuntimeError(SECRET))

    event.listen(db.bind, "before_cursor_execute", interrupt)
    try:
        sweep()
    finally:
        event.remove(db.bind, "before_cursor_execute", interrupt)
    assert "Pet attachment commit failed" in caplog.text and SECRET not in caplog.text
    assert not db.query(Pet).count() and not db.query(PetReferenceImage).count()
    text_queue.redis.delete.assert_not_called()
    sweep()
    assert status(client, receipt).json()["status"] == "completed"
    assert db.query(PetTextPrompt).one().prompt == SECRET
    assert db.query(CreditLog).one().amount == -5


def test_old_text_details_still_show_the_prompt_without_an_image(client, db, text_queue, login, sweep):
    receipt = request(client).json()
    text_queue.task.get_status.return_value = "finished"
    text_queue.task.return_value.return_value = {"species": "dog", "config": DOG}
    sweep()
    pet = db.query(Pet).one()
    db.add(PetReferenceImage(pet_id=pet.id, jpeg=b"historical image", prompt=SECRET))
    db.commit()
    path = "/api/pets/" + pet.id
    for actor in ("A", None):
        login(actor)
        obj = client.get(path).json()
        assert obj["prompt"] == SECRET and "has_reference" not in obj
        assert client.get(path + "/reference").status_code == 404
    login("A")
    assert not status(client, receipt).json()["credits_refunded"]
    assert client.delete(path + "?revision=1").status_code == 204
    assert not db.query(PetReferenceImage).count()


def test_direct_worker_calls_qwen_once_with_text_only_and_filters_output(monkeypatch):
    redis = Mock()
    monkeypatch.setenv("PET_TEXT_WORKER_ENABLED", "1")
    rq = SimpleNamespace(origin=worker.HIGH_QUEUE, id="generation_abc_text_to_pet", connection=redis)
    monkeypatch.setattr(worker, "get_current_job", lambda: rq)
    redis.getdel.return_value = json.dumps({"prompt": "  " + SECRET + "\n here ", "species": "cat"})
    raw = {"species": "cat", "preset": "white-odd", "coat": "#FFFFFF", "eyes": "odd", "accessory": "bow",
           "accessoryColor": "#0000FF", "samples": {"coat": [[10, 10]]}, "prompt": SECRET, "url": SECRET}
    local = Mock(return_value={"choices": [{"finish_reason": "stop", "message": {"content": json.dumps(raw)}}]})
    monkeypatch.setattr(direct, "_local_request", local)
    result = worker.generate("abc")
    assert result["species"] == "cat" and set(result) == {"species", "config"}
    assert not {"samples", "url", "prompt"}.intersection(result["config"])
    assert result["config"]["eyes"] == "odd"
    assert result["config"]["accessory"] == "bowtie"
    assert result["config"]["accessoryColor"] == "#0000ff"
    assert SECRET not in repr(result)
    redis.getdel.assert_called_once_with(worker.INPUT_PREFIX + "abc")
    redis.set.assert_not_called()
    local.assert_called_once()
    endpoint, body = local.call_args.args
    assert endpoint == "/chat/completions" and body["model"] == "qwen4-35b"
    system, user = body["messages"]
    assert "bowtie" in system["content"] and SECRET not in system["content"]
    assert user == {"role": "user", "content": SECRET + " here"}
    assert body["temperature"] == 0 and body["response_format"] == {"type": "json_object"}
    assert "image_url" not in repr(body)
    rq.origin = jobs.QUEUE
    with pytest.raises(RuntimeError):
        worker.generate("abc")
    monkeypatch.delenv("PET_TEXT_WORKER_ENABLED")
    with pytest.raises(SystemExit):
        worker.main()


@pytest.mark.parametrize("word", ["bow", "bowtie", "Bow Tie", "bow-tie", "bow_tie"])
def test_bowtie_alias_is_only_for_cats(monkeypatch, word):
    for species, preset in [("cat", "american"), ("dog", "shiba")]:
        traits = {"species": species, "preset": preset, "coat": "#222222",
                  "accessory": word, "accessoryColor": "#5588FF"}
        monkeypatch.setattr(direct, "_traits", Mock(return_value=traits))
        result = direct.infer_text(species, "Blue bow tie")
        config = jobs.validate_config(species, result["config"])
        if species == "cat":
            assert config["accessory"] == "bowtie" and config["accessoryColor"] == "#5588ff"
        else:
            assert config["accessory"] != "bowtie"


@pytest.mark.parametrize("output, expected", [
    ({"species": "multiple"}, "pet_text_rejected"),
    ({"species": "other"}, "pet_text_rejected"),
    ({"species": "cat"}, "pet_species_mismatch"),
    ({"species": "dog", "preset": SECRET}, "pet_model_unavailable"),
    ([], "pet_model_unavailable"),
])
def test_worker_rejects_invalid_responses_with_fixed_codes(monkeypatch, output, expected):
    monkeypatch.setenv("PET_TEXT_WORKER_ENABLED", "1")
    redis = Mock()
    job = SimpleNamespace(origin=worker.QUEUE, id="generation_a_text_to_pet", connection=redis)
    monkeypatch.setattr(worker, "get_current_job", lambda: job)
    raw = json.dumps({"prompt": SECRET, "species": "dog"})
    redis.getdel.side_effect = [raw, None, raw, raw, b"{"]
    item = {"message": {"content": json.dumps(output)}, "finish_reason": "stop"}
    local = Mock(side_effect=[{"choices": [item]}, RuntimeError(SECRET),
                              {"choices": [{**item, "finish_reason": "length"}]}])
    monkeypatch.setattr(direct, "_local_request", local)
    for error in (expected, "pet_text_expired", "pet_model_unavailable", "pet_model_unavailable", "pet_text_rejected"):
        assert worker.generate("a") == {"error": error}
    redis.set.assert_not_called()


def test_readiness_requires_the_local_qwen_model(monkeypatch):
    monkeypatch.setenv("PET_QWEN_BASE_URL", "https://example.invalid/v1")
    with pytest.raises(RuntimeError, match="pet_model_unavailable"):
        worker.check_ready()
    local = Mock(side_effect=[{"data": []}, {"data": [{"id": "qwen4-35b"}]}])
    monkeypatch.setattr(direct, "_local_request", local)
    with pytest.raises(RuntimeError):
        worker.check_ready()
    worker.check_ready()
    local.assert_called_with("/models")


def test_text_rejection_clears_both_keys_and_refunds_once_on_replay(client, db, text_queue, sweep):
    receipt = request(client, retain_generation_details="true").json()
    task = text_queue.task
    task.get_status.return_value = "finished"
    task.return_value.return_value = {"error": "pet_text_rejected"}
    sweep()
    sweep()
    for response in (status(client, receipt), request(client, request_id=receipt["request_id"])):
        result = response.json()
        assert result["status"] == "failed" and result["error"] == "pet_text_rejected"
        assert result["credits_refunded"] and not result.get("result")
    assert sorted(row.amount for row in db.query(CreditLog)) == [-5, 5]
    assert text_queue.owner.credits == 20 and not db.query(PetTextPrompt).count()
    text_queue.redis.get.assert_not_called()
    text_queue.redis.delete.assert_called_once_with(
        worker.INPUT_PREFIX + receipt["id"], jobs.TEXT_PROMPT_PREFIX + receipt["id"])
