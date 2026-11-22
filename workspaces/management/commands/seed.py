from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from workspaces.models import Member, Workspace

PASSWORD = "password"
HUMANS = [("alice", "Alice", "Nguyen"), ("bob", "Bob", "Okafor")]
AGENTS = ["Scout", "Builder Bot"]
WORKSPACE = ("Tether Demo", "demo")


class Command(BaseCommand):
    help = (
        f"Create demo data for development: users {', '.join(u for u, *_ in HUMANS)} "
        f"(password '{PASSWORD}') and a '{WORKSPACE[0]}' workspace with human and agent members. "
        "Safe to run repeatedly."
    )

    @transaction.atomic
    def handle(self, *args, **options):
        if not settings.DEBUG:
            raise CommandError("seed creates users with a known password; it only runs with DEBUG on.")

        User = get_user_model()
        name, slug = WORKSPACE
        workspace, _ = Workspace.objects.get_or_create(slug=slug, defaults={"name": name})

        for i, (username, first, last) in enumerate(HUMANS):
            user, created = User.objects.get_or_create(
                username=username, defaults={"first_name": first, "last_name": last}
            )
            if created:
                user.set_password(PASSWORD)
                user.save()
            Member.objects.get_or_create(
                workspace=workspace,
                user=user,
                defaults={
                    "kind": Member.Kind.HUMAN,
                    "role": Member.Role.OWNER if i == 0 else Member.Role.MEMBER,
                    "display_name": user.get_full_name(),
                },
            )

        for agent_name in AGENTS:
            Member.objects.get_or_create(
                workspace=workspace,
                kind=Member.Kind.AGENT,
                display_name=agent_name,
            )

        self.stdout.write(
            self.style.SUCCESS(
                f"Seeded '{workspace.name}' at {workspace.get_absolute_url()} with "
                f"{workspace.members.count()} members. Log in as alice or bob, password '{PASSWORD}'."
            )
        )
