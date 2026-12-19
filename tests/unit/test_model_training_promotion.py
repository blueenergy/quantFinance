from services.model_training_promotion import (
    build_promotion_context,
    evaluate_single_pool_promotion,
    promotion_context_for_model_doc,
    recipe_fingerprint,
)


def _fold_reports(model_ic: float, baseline_ic: float = 0.01):
    return [
        {"fold_id": i, "model": {"mean_ic": model_ic}, "baseline": {"mean_ic": baseline_ic}}
        for i in range(4)
    ]


def test_single_pool_passes_without_universe_count():
    result = {
        "fold_reports": _fold_reports(0.05),
        "baseline_ic": {"mean_ic": 0.03},
        "permutation_p": 0.02,
        "promotion": {"passed": False, "reason": "insufficient_universes"},
    }
    single = evaluate_single_pool_promotion(result)
    assert single["passed"] is True
    assert single["reason"] == "passed"
    assert single["scope"] == "single_pool"
    assert single["model_mean_ic"] == 0.05


def test_group_promotion_two_indices():
    params = {"model_kind": "ridge", "train_days": 60, "test_days": 20, "purge_days": 60}
    fp = recipe_fingerprint(params, code_version="0.1.0")
    assert fp == recipe_fingerprint(params, code_version="0.1.0")

    def job(jid, index_code):
        return {
            "job_id": jid,
            "status": "completed",
            "params": {**params, "index_code": index_code},
        }

    def result(model_ic):
        return {
            "code_version": "0.1.0",
            "fold_reports": _fold_reports(model_ic),
            "baseline_ic": {"mean_ic": 0.03},
            "permutation_p": 0.02,
        }

    job_a = job("a", "hs300")
    job_b = job("b", "a500")
    ctx = build_promotion_context(
        job_a,
        result(0.05),
        [job_a, job_b],
        {"a": result(0.05), "b": result(0.06)},
    )
    assert ctx["single_pool"]["passed"] is True
    assert ctx["group"]["passed"] is True
    assert set(ctx["group"]["passed_index_codes"]) == {"a500", "hs300"}
    assert ctx["effective"]["passed"] is True
    assert ctx["effective"]["reason"] == "passed"
    assert ctx["effective"]["scope"] == "group"
    assert ctx["effective"]["group_passed"] is True


def test_effective_gate_waits_for_second_pool_when_single_pool_passes():
    params = {"model_kind": "ridge", "train_days": 60, "test_days": 20, "purge_days": 60}
    job = {"job_id": "a", "params": {**params, "index_code": "hs300"}}
    good = {
        "code_version": "0.1.0",
        "fold_reports": _fold_reports(0.05),
        "baseline_ic": {"mean_ic": 0.03},
        "permutation_p": 0.02,
        "promotion": {"passed": False, "reason": "insufficient_universes"},
    }
    ctx = build_promotion_context(job, good, [job], {"a": good})
    assert ctx["single_pool"]["passed"] is True
    assert ctx["group"]["passed"] is False
    assert ctx["effective"]["passed"] is False
    assert ctx["effective"]["reason"] == "insufficient_universes"
    assert ctx["effective"]["scope"] == "group"
    assert ctx["effective"]["single_pool_passed"] is True


def test_group_fails_when_one_index_below_baseline():
    params = {"model_kind": "ridge", "train_days": 60, "test_days": 20, "purge_days": 60}
    job_a = {"job_id": "a", "params": {**params, "index_code": "hs300"}}
    job_b = {"job_id": "b", "params": {**params, "index_code": "csi1000"}}
    good = {
        "code_version": "0.1.0",
        "fold_reports": _fold_reports(0.05),
        "baseline_ic": {"mean_ic": 0.03},
        "permutation_p": 0.02,
    }
    bad = {
        "code_version": "0.1.0",
        "fold_reports": _fold_reports(-0.01),
        "baseline_ic": {"mean_ic": 0.03},
        "permutation_p": 0.02,
    }
    ctx = build_promotion_context(job_a, good, [job_a, job_b], {"a": good, "b": bad})
    assert ctx["group"]["passed"] is False
    assert ctx["group"]["passed_pool_count"] == 1
    assert ctx["effective"]["passed"] is False
    assert ctx["effective"]["reason"] == "insufficient_universes"

    ctx_bad_pool = build_promotion_context(job_b, bad, [job_a, job_b], {"a": good, "b": bad})
    assert ctx_bad_pool["single_pool"]["passed"] is False
    assert ctx_bad_pool["effective"]["passed"] is False
    assert ctx_bad_pool["effective"]["reason"] == "ic_below_baseline"
    assert ctx_bad_pool["effective"]["scope"] == "single_pool"


def test_recipe_fingerprint_includes_feature_names_and_label():
    base = {
        "model_kind": "lightgbm",
        "train_days": 500,
        "test_days": 20,
        "purge_days": 60,
        "label_col": "label_fwd_20d",
        "feature_names": ["momentum_20d", "momentum_60d", "volatility_20d"],
    }
    same = dict(base, feature_names=["volatility_20d", "momentum_20d", "momentum_60d"])
    other_features = dict(base, feature_names=["momentum_20d", "volatility_20d"])
    other_label = dict(base, label_col="label_fwd_5d")
    fp = recipe_fingerprint(base, code_version="0.1.0")
    assert fp == recipe_fingerprint(same, code_version="0.1.0")
    assert fp != recipe_fingerprint(other_features, code_version="0.1.0")
    assert fp != recipe_fingerprint(other_label, code_version="0.1.0")


def test_model_doc_context_uses_linked_job():
    params = {
        "model_kind": "ridge",
        "train_days": 60,
        "test_days": 20,
        "purge_days": 60,
        "feature_names": ["momentum_20d"],
        "index_code": "hs300",
    }
    job = {
        "job_id": "j1",
        "user_id": "u1",
        "status": "completed",
        "result_id": "r1",
        "params": params,
    }
    result = {
        "result_id": "r1",
        "code_version": "0.1.0",
        "fold_reports": _fold_reports(0.05),
        "baseline_ic": {"mean_ic": 0.03},
        "permutation_p": 0.02,
    }

    class _Cursor:
        def __init__(self, rows):
            self.rows = rows

        def sort(self, *args, **kwargs):
            return self

        def limit(self, n):
            self.rows = self.rows[:n]
            return self

        def __iter__(self):
            return iter(self.rows)

    class _Coll:
        def __init__(self, docs):
            self.docs = docs

        def find(self, query, projection=None):
            return _Cursor([d for d in self.docs if d.get("user_id") == query.get("user_id")])

        def find_one(self, query, projection=None):
            for doc in self.docs:
                if all(doc.get(k) == v for k, v in query.items() if not str(k).startswith("$")):
                    return dict(doc)
            return None

    collections = {
        "model_training_jobs": _Coll([job]),
        "model_training_results": _Coll([result]),
    }
    doc = {
        "model_id": "research-hs300-ridge",
        "owner_user_ids": ["u1"],
        "training_jobs": [{"job_id": "j1"}],
        "operational_gate": {"job_id": "j1", "passed": False, "reason": "insufficient_universes"},
    }
    ctx = promotion_context_for_model_doc(collections, doc)
    assert ctx["single_pool"]["passed"] is True
    assert ctx["effective"]["passed"] is False
    assert ctx["effective"]["reason"] == "insufficient_universes"
