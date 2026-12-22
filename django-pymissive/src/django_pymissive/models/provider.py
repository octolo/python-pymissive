"""Provider model for missive providers."""

from django.db import models
from django.utils.translation import gettext_lazy as _
from virtualqueryset.models import VirtualModel
from django_providerkit.models.define import define_provider_fields, define_service_fields
from django_providerkit.managers import BaseProviderManager
from pymissive.providers.base import MissiveProviderBase


services = list(MissiveProviderBase.services_cfg.keys())


@define_provider_fields(primary_key="name")
@define_service_fields(services)
class MissiveProviderModel(VirtualModel):
    """Virtual model for missive providers."""

    name: models.CharField = models.CharField(
        max_length=255,
        verbose_name=_("Name"),
        help_text=_("Provider name (e.g., sendgrid)"),
        primary_key=True,
    )

    objects = BaseProviderManager(package_name="pymissive")

    class Meta:
        managed = False
        app_label = "django_pymissive"
        verbose_name = _("Provider")
        verbose_name_plural = _("Providers")
        ordering = ["-priority", "name"]

    def __str__(self) -> str:
        display = getattr(self, "display_name", None)
        return str(display or self.name)

    def get_provider(self):
        """Return the concrete pymissive provider instance, or ``None``.

        Public counterpart of ``_provider``. Prefer this in application code.
        """
        return self._provider

    def retrieve_events(self, start, end, *, missive_type):
        """Collect bulk events from the concrete provider backend.

        Uses :meth:`get_provider` rather than the private ``_provider``
        attribute. Raises :class:`LookupError` when the backend cannot be
        resolved, and :class:`NotImplementedError` when that backend does not
        expose ``retrieve_events``.
        """
        provider = self.get_provider()
        if provider is None:
            raise LookupError(_("Provider '%(name)s' is not available.") % {"name": self.name})
        retrieve = getattr(provider, "retrieve_events", None)
        if not callable(retrieve):
            raise NotImplementedError(
                f"retrieve_events is not implemented for provider {self.name!r}"
            )
        return retrieve(start, end, missive_type=missive_type)
