from django import forms


class WorkspaceForm(forms.Form):
    name = forms.CharField(
        max_length=80,
        widget=forms.TextInput(attrs={"placeholder": "e.g. Tether", "autofocus": True}),
        help_text="Usually the name of the project.",
    )
