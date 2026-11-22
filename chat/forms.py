import re

from django import forms

CHANNEL_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
NAME_HELP = "Lowercase letters, numbers, hyphens and underscores. Spaces become hyphens."


def normalize_channel_name(value: str) -> str:
    name = "-".join(value.strip().lstrip("#").lower().split())
    if not CHANNEL_NAME_RE.match(name):
        raise forms.ValidationError(
            "Use lowercase letters, numbers, hyphens and underscores, starting with a letter or number."
        )
    return name


def name_field() -> forms.CharField:
    return forms.CharField(
        max_length=80,
        widget=forms.TextInput(attrs={"placeholder": "e.g. plan-budget", "autofocus": True, "autocomplete": "off"}),
        help_text=NAME_HELP,
    )


def topic_field() -> forms.CharField:
    return forms.CharField(
        max_length=250,
        required=False,
        widget=forms.TextInput(attrs={"autocomplete": "off", "placeholder": "Add a topic"}),
        help_text="Shown in the channel header. Let people know what the channel is focused on right now.",
    )


def description_field() -> forms.CharField:
    return forms.CharField(
        max_length=500,
        required=False,
        widget=forms.Textarea(attrs={"rows": 3, "placeholder": "What's this channel about?"}),
        help_text="Shown in the channel details and when someone browses channels.",
    )


# The channel fields the About tab edits one at a time (chat.views.channel_field).
CHANNEL_FIELDS = {"name": name_field, "topic": topic_field, "description": description_field}


class ChannelForm(forms.Form):
    name = name_field()
    description = description_field()
    is_private = forms.BooleanField(
        required=False,
        label="Make private",
        help_text="Only people you add can see a private channel.",
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["description"].label = "Description (optional)"

    def clean_name(self) -> str:
        return normalize_channel_name(self.cleaned_data["name"])


class ChannelFieldForm(forms.Form):
    """Edit one of a channel's name, topic or description. #general keeps its name."""

    def __init__(self, *args, channel, field: str, **kwargs):
        kwargs.setdefault("initial", {field: getattr(channel, field)})
        super().__init__(*args, **kwargs)
        self.channel, self.field_name = channel, field
        self.fields[field] = CHANNEL_FIELDS[field]()

    def clean_name(self) -> str:
        return normalize_channel_name(self.cleaned_data["name"])

    @property
    def bound(self):
        return self[self.field_name]


class MessageForm(forms.Form):
    # May be empty when the message has files (chat.uploads); the views check.
    body = forms.CharField(max_length=8000, strip=True, required=False)
