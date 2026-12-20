"""Unit tests for the M1 ownership/visibility helpers."""

from services import model_visibility as mod


def _model(**overrides):
    doc = {"model_id": "m1", "state": "research"}
    doc.update(overrides)
    return doc


def test_legacy_missing_visibility_is_public():
    legacy = {"model_id": "legacy"}
    assert mod.visibility_of(legacy) == "public"
    assert mod.can_view(legacy, {"id": "u1"}) is True
    assert mod.owner_user_id(legacy) is None


def test_private_model_is_owner_or_admin_only():
    doc = _model(visibility="private", owner_user_id="u1")
    assert mod.can_view(doc, {"id": "u1"}) is True
    assert mod.can_view(doc, {"id": "u2"}) is False
    assert mod.can_view(doc, None) is False
    assert mod.can_view(doc, {"id": "admin", "is_admin": True}) is True
    assert mod.can_view(doc, {"id": "u2"}, is_admin=True) is True


def test_owner_user_ids_fallback():
    doc = _model(visibility="private", owner_user_ids=["u2"])
    assert mod.owner_user_id(doc) == "u2"
    assert mod.can_view(doc, {"id": "u2"}) is True


def test_private_parent_model_hides_public_child_set():
    model = _model(visibility="private", owner_user_id="u1")
    set_doc = {
        "prediction_set_id": "ps-1",
        "model_id": "m1",
        "visibility": "public",
    }
    assert mod.can_use_prediction_set(set_doc, {"id": "u1"}, model_doc=model)
    assert not mod.can_use_prediction_set(set_doc, {"id": "u2"}, model_doc=model)


def test_private_set_on_public_model_is_owner_only():
    model = _model(visibility="public")
    set_doc = {
        "prediction_set_id": "ps-1",
        "model_id": "m1",
        "visibility": "private",
        "owner_user_id": "u1",
    }
    assert mod.can_use_prediction_set(set_doc, {"id": "u1"}, model_doc=model)
    assert not mod.can_use_prediction_set(set_doc, {"id": "u2"}, model_doc=model)


def test_visible_model_ids_none_when_registry_unavailable():
    assert mod.visible_model_ids(None, {"id": "u1"}) is None


def test_private_parent_owner_can_use_child_set_without_owner_fields():
    model = _model(visibility="private", owner_user_id="u1")
    set_doc = {"prediction_set_id": "ps-legacy", "visibility": "private"}
    assert mod.can_use_prediction_set(set_doc, {"id": "u1"}, model_doc=model)
    assert not mod.can_use_prediction_set(set_doc, {"id": "u2"}, model_doc=model)
