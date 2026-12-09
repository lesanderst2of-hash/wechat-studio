"""Budgeted fixture collection-to-composition flow; never grants human approval."""

import copy
from pathlib import Path

from .editorial import content_hash, validate_assets
from .safety import WorkflowError, fingerprint, reject_symlink_path, safe_id, screen_secrets
from .workflow import process_lock


def generate_topic(work, topic, evidence, assets, base_dir, output_dir, *, client=None, retry=False,
                   editorial_plan=None):
    from .composition import (FixtureCompositionClient, build_write_request, composition_binding, generate_draft,
                              independent_review)
    from .models import ChatCompletionsClient
    from .planning import build_editorial_plan

    if work.cfg["mode"] != "mock" or work.cfg["paid_model_enabled"]:
        raise WorkflowError("live_capability_unconfirmed")
    if not isinstance(topic, dict) or not isinstance(evidence, list) or not isinstance(assets, list):
        raise WorkflowError("invalid_generation_input")
    screen_secrets({"topic": topic, "evidence": evidence, "assets": assets})
    topic = copy.deepcopy(topic)
    topic_id = safe_id(topic.get("topic_id") or topic.get("id") or fingerprint(topic.get("url")))
    aid = safe_id(topic.get("article_id") or "wx-" + topic_id[:24])
    topic.update(topic_id=topic_id, article_id=aid)
    if editorial_plan is not None:
        topic["editorial_plan"] = copy.deepcopy(editorial_plan)
    if topic.get("category") not in work.cfg["categories"] or work.cfg["categories"][topic["category"]] <= 0:
        raise WorkflowError("category_disabled")
    base = reject_symlink_path(base_dir).resolve()
    resolved_assets = copy.deepcopy(assets)
    for asset in resolved_assets:
        if not isinstance(asset, dict) or not isinstance(asset.get("path"), str):
            raise WorkflowError("invalid_asset")
        relative = Path(asset["path"])
        if relative.is_absolute():
            raise WorkflowError("input_asset_must_be_relative")
        path = reject_symlink_path(base / relative).resolve()
        if not path.is_relative_to(base):
            raise WorkflowError("asset_outside_input")
        asset["path"] = str(path)
    validate_assets(resolved_assets)
    # Validate the source packet before reserving a daily slot or simulating a call.
    build_write_request(topic, evidence, assets, cfg=work.cfg, now=work.clock())
    topic["editorial_plan"] = build_editorial_plan(topic, evidence, cfg=work.cfg, now=work.clock())
    client = client if client is not None else FixtureCompositionClient()
    if type(client) not in (FixtureCompositionClient, ChatCompletionsClient) or client.simulation is not True:
        raise WorkflowError("non_simulated_model_forbidden")
    payload = {"topic": topic, "evidence": evidence, "assets": assets}
    identity = copy.deepcopy(payload)
    identity["composition_binding"] = composition_binding(client, work.cfg)
    for key in ("id", "topic_id", "article_id"):
        identity["topic"].pop(key, None)
    with process_lock(work.store.path, "generation"):
        job, created = work.store.start_generation(
            aid, topic_id, fingerprint(identity), work.day(), payload, work.cfg["daily_candidate_limit"])
        aid, topic = job["id"], job["payload"]["topic"]
        if not created and job["state"] in ("failed", "review_rejected") and not retry:
            return generation_result(work, job)
        if job["state"] == "review_rejected":
            raise WorkflowError("independent_review_rejected")
        if job["state"] in ("prepared", "duplicate"):
            return generation_result(work, job)
        try:
            if job["article"] is None:
                reservation = work.store.reserve(aid, work.day(), "model_writer_mock", .02, work.cfg)
                work.store.change_generation(aid, "writing", reason=None)
                written = generate_draft(topic, evidence, assets, client, cfg=work.cfg, now=work.clock())
                work.store.settle_mock(reservation)
                job = work.store.change_generation(aid, "writer_complete", article=written["article"],
                                                    writer_receipt=written["writer_receipt"])
            if job["independent_review"] is None:
                reservation = work.store.reserve(aid, work.day(), "model_reviewer_mock", .01, work.cfg)
                work.store.change_generation(aid, "reviewing", reason=None)
                review = independent_review(job["article"], topic, evidence, client,
                                            cfg=work.cfg, now=work.clock())
                work.store.settle_mock(reservation)
                job = work.store.change_generation(aid, "review_complete", independent_review=review)
            if job["independent_review"].get("passed") is not True:
                job = work.store.change_generation(aid, "review_rejected", reason="independent_review_rejected")
                return generation_result(work, job)
            try:
                existing = work.store.get(aid)
            except WorkflowError as error:
                if error.code != "candidate_not_found":
                    raise
                existing = None
            if retry and existing and existing["state"] == "skipped":
                row = work.retry_prepare(aid, output_dir, confirmed=True)
            else:
                row = work.prepare(job["article"], base, output_dir)
            state = ("duplicate" if row["id"] != aid else
                     "prepared" if row["state"] == "awaiting_approval" else "failed")
            job = work.store.change_generation(aid, state, reason=row["reason"])
        except WorkflowError as error:
            job = work.store.change_generation(aid, "failed", reason=error.code)
        except Exception:
            job = work.store.change_generation(aid, "failed", reason="mock_generation_unconfirmed")
        return generation_result(work, job)


def generation_result(work, job):
    row = None
    try:
        row = work.store.get(job["id"])
    except WorkflowError:
        if job["state"] == "duplicate" and job["article"]:
            duplicate = work.store.db.execute("SELECT id FROM wc_candidates WHERE fingerprint=?",
                                              (content_hash(job["article"]),)).fetchone()
            if duplicate:
                row = work.store.get(duplicate[0])
    return {"id": job["id"], "generation_state": job["state"],
            "editorial_plan": job["payload"]["topic"].get("editorial_plan"),
            "candidate_id": row["id"] if row else None,
            "duplicate_of": row["id"] if row and row["id"] != job["id"] else None,
            "state": row["state"] if row else job["state"], "reason": job["reason"],
            "writer_receipt": job["writer_receipt"], "independent_review": job["independent_review"],
            "rule_review": row["review"] if row else None, "preview": row["preview"] if row else None,
            "simulation": True, "human_review_required": True, "actual_paid_usd": 0,
            "actual_wechat_uploads": 0}
