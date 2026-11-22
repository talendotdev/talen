import re

from django import forms

CHANNEL_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")


class ChannelForm(forms.Form):
    name = forms.CharField(
        max_length=80,
        widget=forms.TextInput(attrs={"placeholder": "e.g. design-review", "autofocus": True, "autocomplete": "off"}),
        help_text="Lowercase letters, numbers, hyphens and underscores. Spaces become hyphens.",
    )
    topic = forms.CharField(max_length=250, required=False, widget=forms.TextInput(attrs={"autocomplete": "off"}))

    def clean_name(self) -> str:
        name = "-".join(self.cleaned_data["name"].strip().lstrip("#").lower().split())
        if not CHANNEL_NAME_RE.match(name):
            raise forms.ValidationError(
                "Use lowercase letters, numbers, hyphens and underscores, starting with a letter or number."
            )
        return name


class MessageForm(forms.Form):
    body = forms.CharField(max_length=8000, strip=True)
