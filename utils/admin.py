"""Shared bits for the project's ModelAdmin classes."""

from typing import TYPE_CHECKING, Any, ClassVar, cast

from django import forms
from django.contrib.admin import ActionLocation
from django.contrib.admin.models import CHANGE, LogEntry


if TYPE_CHECKING:
    from collections.abc import Iterable

    from django.db.models import Model
    from django.http import HttpRequest

    from users.models import CustomUser

    _FormBase = forms.ModelForm[Any]
else:
    _FormBase = object


#: Offer an action in the change list and on a single object's change form (Django 6.1). On the form
#: the action runs on that one object and the admin returns to it.
LIST_AND_FORM = (ActionLocation.CHANGE_LIST, ActionLocation.CHANGE_FORM)


class _JoinedHiddenInput(forms.HiddenInput):
    """
    A hidden input that holds a whole selection as one comma-separated value.

    Django's own writes one input per entry. An event has thousands of users, and that many extra
    fields would run into ``DATA_UPLOAD_MAX_NUMBER_FIELDS``.
    """

    def format_value(self, value: Any) -> str:
        """
        Join the ids.

        A form shown again after an error passes the joined text back in.
        """
        if isinstance(value, str):
            return value
        return ",".join(str(entry) for entry in value or ())

    def value_from_datadict(self, data: Any, files: Any, name: str) -> list[str]:  # noqa: ARG002
        """Split the ids again."""
        return [entry for entry in (data.get(name) or "").split(",") if entry]


class KeepConcurrentChangesMixin(_FormBase):
    """
    Save only what the admin changed in a many-to-many field, not the whole selection.

    The form posts the full selection as it was when the page was opened. Saving that would undo
    whatever happened to the relation in the meantime, for example take away the access of everyone
    who logged in since. The page therefore also carries the selection it started from, and only the
    difference between the two is applied to what is stored now.
    """

    #: Names of the form fields to guard; each is also the name of the relation on the object.
    guarded_relations: ClassVar[tuple[str, ...]] = ()

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        """Make the guarded fields send the selection they started from along."""
        super().__init__(*args, **kwargs)
        for name in self.guarded_relations:
            if name in self.fields:
                self.fields[name].show_hidden_initial = True
                self.fields[name].hidden_widget = _JoinedHiddenInput

    def _save_m2m(self) -> None:
        """Turn each guarded selection into "stored now, plus added, minus removed", then save."""
        for name in self.guarded_relations:
            # Without the starting selection, as from a script, the posted one is taken as it is.
            initial_name = self.add_initial_prefix(name)
            if name not in self.cleaned_data or initial_name not in self.data:
                continue
            posted = _JoinedHiddenInput().value_from_datadict(self.data, self.files, initial_name)
            before = {int(pk) for pk in posted if pk.isdecimal()}
            chosen = {row.pk for row in self.cleaned_data[name]}
            relation = getattr(self.instance, name)
            now = set(relation.values_list("pk", flat=True))
            wanted = (now - (before - chosen)) | (chosen - before)
            self.cleaned_data[name] = relation.model.objects.filter(pk__in=wanted)
        super()._save_m2m()  # type: ignore[misc]


def log_changes(request: HttpRequest, objects: Iterable[Model], message: str) -> None:
    """
    Record in the admin history that *message* happened to each object.

    Django does this for what somebody saves in a form, but not for admin actions.
    """
    LogEntry.objects.log_actions(cast("CustomUser", request.user).pk, objects, CHANGE, message)
