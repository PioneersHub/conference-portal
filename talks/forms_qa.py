"""Forms for the Q&A views."""

from typing import Any, ClassVar

from django import forms
from django.utils.translation import gettext_lazy as _

from utils import turnstile

from .models_qa import Answer, Question


class QuestionForm(forms.ModelForm[Question]):
    """
    Create form for a question, with an optional Turnstile challenge.

    The captcha field only exists when Turnstile is configured, so an environment without keys binds
    and validates exactly as it did before, with no hidden field and no verification call.
    """

    class Meta:
        """Metadata for QuestionForm."""

        model = Question
        fields: ClassVar[list[str]] = ["content"]

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        """Add the Turnstile response field when the captcha is enabled."""
        super().__init__(*args, **kwargs)
        if turnstile.is_enabled():
            self.fields[turnstile.RESPONSE_FIELD_NAME] = turnstile.TurnstileField()


class AnswerForm(forms.ModelForm[Answer]):
    """Form for moderators and speakers to post an official Q&A answer."""

    class Meta:
        """Metadata for AnswerForm."""

        model = Answer
        fields: ClassVar[list[str]] = ["content"]

    def clean_content(self) -> str:
        """Strip surrounding whitespace and reject blank answers."""
        content = (self.cleaned_data.get("content") or "").strip()
        if not content:
            raise forms.ValidationError(_("Please enter an answer."))
        return content
