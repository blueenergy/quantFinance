"""Ownership and visibility helpers for models and prediction sets.

M1 introduces two additive fields on ``quant_ml.models``,
``quant_ml.prediction_sets`` and ``quant_ml.model_shadow_profiles``:
``owner_user_id`` and ``visibility`` (``private`` / ``public``).

Backwards compatibility is deliberate: documents created before M1 have no
``visibility`` field and are treated as **public**, so an unmigrated database
keeps its current behaviour. New training models are written as ``private``.
Non-owners of a private document get a 404 (existence is not disclosed);
admins can read any document for audit.
"""

from __future__ import annotations

from typing import Any, Dict, Iterable, List, Optional

VISIBILITY_PUBLIC = "public"
VISIBILITY_PRIVATE = "private"
_VALID = {VISIBILITY_PUBLIC, VISIBILITY_PRIVATE}


def user_id_of(user: Optional[Dict[str, Any]]) -> str:
    if not user:
        return ""
    for key in ("id", "_id", "user_id"):
        value = user.get(key)
        if value:
            return str(value)
    return ""


def is_admin_user(user: Optional[Dict[str, Any]] = None, *, is_admin: bool = False) -> bool:
    return bool(is_admin or (user or {}).get("is_admin"))


def owner_user_id(doc: Optional[Dict[str, Any]]) -> Optional[str]:
    if not doc:
        return None
    owner = str(doc.get("owner_user_id") or "").strip()
    if owner:
        return owner
    for value in doc.get("owner_user_ids") or []:
        text = str(value or "").strip()
        if text:
            return text
    return None


def visibility_of(
    doc: Optional[Dict[str, Any]],
    *,
    parent: Optional[Dict[str, Any]] = None,
) -> str:
    """Return ``private``/``public``; missing visibility is legacy-public."""
    if doc:
        value = str(doc.get("visibility") or "").strip().lower()
        if value in _VALID:
            return value
    if parent is not None:
        value = str(parent.get("visibility") or "").strip().lower()
        if value in _VALID:
            return value
    return VISIBILITY_PUBLIC


def can_view(
    doc: Optional[Dict[str, Any]],
    user: Optional[Dict[str, Any]] = None,
    *,
    user_id: Optional[str] = None,
    is_admin: bool = False,
    parent: Optional[Dict[str, Any]] = None,
) -> bool:
    if not doc:
        return False
    if is_admin_user(user, is_admin=is_admin):
        return True
    if visibility_of(doc, parent=parent) == VISIBILITY_PUBLIC:
        return True
    viewer = str(user_id or user_id_of(user) or "").strip()
    if not viewer:
        return False
    # Child sets/profiles may omit ownership; inherit it from the parent model.
    owners = [
        owner_user_id(doc),
        owner_user_id(parent) if parent is not None else None,
    ]
    owners.extend(str(value) for value in (doc.get("owner_user_ids") or []) if value)
    if parent is not None:
        owners.extend(
            str(value) for value in (parent.get("owner_user_ids") or []) if value
        )
    return viewer in {owner for owner in owners if owner}


def can_view_model(doc: Optional[Dict[str, Any]], user: Optional[Dict[str, Any]] = None, *, is_admin: bool = False) -> bool:
    return can_view(doc, user, is_admin=is_admin)


def can_use_prediction_set(
    set_doc: Optional[Dict[str, Any]],
    user: Optional[Dict[str, Any]] = None,
    *,
    user_id: Optional[str] = None,
    model_doc: Optional[Dict[str, Any]] = None,
    is_admin: bool = False,
) -> bool:
    if not can_view(
        set_doc, user, user_id=user_id, is_admin=is_admin, parent=model_doc
    ):
        return False
    # A private parent model hides all of its sets even when a child set is
    # tagged public; only an explicit public model can carry shared sets.
    if model_doc is not None and visibility_of(model_doc) == VISIBILITY_PRIVATE:
        return can_view(model_doc, user, user_id=user_id, is_admin=is_admin)
    return True


def find_model_doc(models, model_id: str) -> Optional[Dict[str, Any]]:
    if models is None or not str(model_id or "").strip():
        return None
    doc = models.find_one({"model_id": model_id})
    if doc is None:
        doc = models.find_one({"_id": model_id})
    return doc


def find_prediction_set(sets, prediction_set_id: str) -> Optional[Dict[str, Any]]:
    if sets is None or not str(prediction_set_id or "").strip():
        return None
    doc = sets.find_one({"_id": prediction_set_id})
    if doc is None:
        doc = sets.find_one({"prediction_set_id": prediction_set_id})
    return doc


def visible_docs(
    docs: Iterable[Dict[str, Any]],
    user: Optional[Dict[str, Any]] = None,
    *,
    is_admin: bool = False,
) -> List[Dict[str, Any]]:
    return [
        doc for doc in docs or [] if can_view(doc, user, is_admin=is_admin)
    ]


def visible_model_ids(
    models,
    user: Optional[Dict[str, Any]] = None,
    *,
    is_admin: bool = False,
) -> Optional[set]:
    """Model ids visible to the user; ``None`` when the registry is unavailable.

    ``None`` means "cannot determine visibility" — callers should preserve the
    legacy unfiltered behaviour rather than hiding every row.
    """
    if models is None:
        return None
    try:
        docs = list(
            models.find(
                {},
                {"model_id": 1, "owner_user_id": 1, "owner_user_ids": 1, "visibility": 1},
            )
        )
    except Exception:
        return None
    visible = set()
    for doc in docs:
        if can_view(doc, user, is_admin=is_admin):
            model_id = doc.get("model_id") or doc.get("_id")
            if model_id:
                visible.add(str(model_id))
    return visible


def annotate_visibility(
    doc: Dict[str, Any],
    *,
    parent: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    out = dict(doc)
    out["visibility"] = visibility_of(doc, parent=parent)
    out["owner_user_id"] = owner_user_id(doc) or (owner_user_id(parent) if parent else None)
    return out
