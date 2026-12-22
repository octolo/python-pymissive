"""Public provider accessors on MissiveProviderModel."""

from __future__ import annotations

from unittest.mock import Mock

import pytest

from django_pymissive.models.provider import MissiveProviderModel


def test_get_provider_is_the_public_backend_accessor():
    row = MissiveProviderModel(name="brevo")
    backend = object()
    row.__class__.objects._providers_by_name = {"brevo": backend}
    try:
        assert row.get_provider() is backend
        assert row.get_provider() is row._provider
    finally:
        row.__class__.objects._providers_by_name = {}


def test_retrieve_events_delegates_to_the_backend():
    row = MissiveProviderModel(name="brevo")
    backend = Mock()
    backend.retrieve_events.return_value = {"events": [{"id": 1}]}
    row.__class__.objects._providers_by_name = {"brevo": backend}
    try:
        assert row.retrieve_events("2026-01-01", "2026-01-31", missive_type="email") == {
            "events": [{"id": 1}]
        }
        backend.retrieve_events.assert_called_once_with(
            "2026-01-01",
            "2026-01-31",
            missive_type="email",
        )
    finally:
        row.__class__.objects._providers_by_name = {}


def test_retrieve_events_raises_when_backend_is_missing():
    row = MissiveProviderModel(name="missing")
    row.__class__.objects._providers_by_name = {}
    with pytest.raises(LookupError, match="missing"):
        row.retrieve_events("2026-01-01", "2026-01-02", missive_type="email")


def test_retrieve_events_raises_when_backend_lacks_the_service():
    row = MissiveProviderModel(name="brevo")
    row.__class__.objects._providers_by_name = {"brevo": Mock(spec=[])}
    try:
        with pytest.raises(NotImplementedError, match="retrieve_events"):
            row.retrieve_events("2026-01-01", "2026-01-02", missive_type="email")
    finally:
        row.__class__.objects._providers_by_name = {}
