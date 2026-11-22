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
    is_private = forms.BooleanField(
        required=False,
        label="Make private",
        help_text="Only people you add can see a private channel. It can't be made public later.",
    )

    def clean_name(self) -> str:
        name = "-".join(self.cleaned_data["name"].strip().lstrip("#").lower().split())
        if not CHANNEL_NAME_RE.match(name):
            raise forms.ValidationError(
                "Use lowercase letters, numbers, hyphens and underscores, starting with a letter or number."
            )
        return name


class MessageForm(forms.Form):
    body = forms.CharField(max_length=8000, strip=True)


class ChannelSettingsForm(ChannelForm):
    """Rename a channel and change its topic. #general keeps its name."""

    def __init__(self, *args, channel, **kwargs):
        kwargs.setdefault("initial", {"name": channel.name, "topic": channel.topic})
        super().__init__(*args, **kwargs)
        self.channel = channel
        self.fields["name"].widget.attrs.pop("autofocus", None)
        del self.fields["is_private"]  # Changed with its own button (chat.views.channel_make_private).
        if channel.name == "general":
            self.fields["name"].disabled = True
            self.fields["name"].help_text = "#general can't be renamed."

    def clean_name(self) -> str:
        if self.fields["name"].disabled:
            return self.channel.name
        return super().clean_name()
