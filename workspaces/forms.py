from django import forms


class WorkspaceForm(forms.Form):
    name = forms.CharField(
        max_length=80,
        widget=forms.TextInput(attrs={"placeholder": "e.g. Tether", "autofocus": True}),
        help_text="Usually the name of the project.",
    )


def field_key(field) -> str:
    return f"field_{field.pk}"


class ProfileForm(forms.Form):
    """
    A member's profile: names, title, managers and the workspace's custom fields.
    `candidates` are the (pk, name) pairs that can be picked as managers, so validation
    needs no database queries (it runs in async views).
    """

    display_name = forms.CharField(
        max_length=80, help_text="Shown on your messages and in the sidebar. It can be a nickname."
    )
    full_name = forms.CharField(max_length=120, required=False)
    title = forms.CharField(
        max_length=150,
        required=False,
        widget=forms.TextInput(attrs={"placeholder": "e.g. Backend engineer"}),
        help_text="Let people know what you do. Shown under your name.",
    )
    managers = forms.TypedMultipleChoiceField(coerce=int, required=False)

    def __init__(self, *args, member, fields, values: dict[int, str], candidates, **kwargs):
        from workspaces.models import ProfileField

        initial = {
            "display_name": member.display_name,
            "full_name": member.full_name,
            "title": member.title,
            "managers": [m.pk for m in getattr(member, "manager_list", [])],
        }
        initial.update({field_key(f): values.get(f.pk, "") for f in fields})
        kwargs.setdefault("initial", initial)
        super().__init__(*args, **kwargs)
        self.profile_fields = fields
        self.candidates = candidates
        self.fields["managers"].choices = [(pk, name) for pk, name in candidates]
        for f in fields:
            if f.kind == ProfileField.Kind.DATE:
                field = forms.DateField(required=False, widget=forms.DateInput(attrs={"type": "date"}))
            elif f.kind == ProfileField.Kind.LINK:
                field = forms.URLField(
                    required=False, max_length=500, assume_scheme="https", widget=forms.URLInput(attrs={"placeholder": "https://"})
                )
            else:
                field = forms.CharField(
                    required=False, max_length=2000, help_text="Markdown and emoji work here."
                )
            field.label = f.label
            self.fields[field_key(f)] = field

    def custom_fields(self):
        return [self[field_key(f)] for f in self.profile_fields]

    def manager_ids(self) -> set[str]:
        return {str(v) for v in (self["managers"].value() or [])}


class ProfileFieldForm(forms.Form):
    label = forms.CharField(max_length=60, widget=forms.TextInput(attrs={"placeholder": "e.g. Pronouns, Team, Birthday"}))
    kind = forms.ChoiceField(choices=[("text", "Text"), ("date", "Date"), ("link", "Link")], initial="text")
