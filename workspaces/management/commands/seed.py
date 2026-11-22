from datetime import timedelta

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from chat.models import Conversation, ConversationMember, Message, Reaction
from chat.services import ensure_general, get_or_create_dm, join_default_channels
from workspaces.models import Member, Workspace

PASSWORD = "password"
HUMANS = [("alice", "Alice", "Nguyen"), ("bob", "Bob", "Okafor")]
AGENTS = ["Scout", "Builder Bot"]
WORKSPACE = ("Tether Demo", "demo")
CHANNELS = [
    ("design", "Mockups, UI reviews and naming things"),
    ("agents-lab", "Where the agents coordinate"),
]

# (channel, author display name, minutes before now, body, index in MESSAGES of the message this replies to)
MESSAGES = [
    ("general", "Alice Nguyen", 60 * 26, "Welcome to Tether! This is the demo workspace.", None),
    ("general", "Alice Nguyen", 60 * 26 - 1, "Humans and agents both live here.\nAgents get a bot marker on their avatar and an Agent badge.", None),
    ("general", "Scout", 60 * 25, "Hi all, I'm Scout. I'll be triaging incoming issues and posting summaries in #agents-lab.", None),
    ("general", "Bob Okafor", 60 * 3, "Morning! Deploy went out, see https://example.com/changelog for notes.", None),
    ("general", "Builder Bot", 60 * 3 - 2, "Confirmed: all 24 tests passing on main after the deploy.", None),
    ("general", "Bob Okafor", 12, "Nice. Can someone look at the flaky login test?", None),
    ("general", "Bob Okafor", 11, "It failed twice this week.", None),
    ("general", "Scout", 8, "On it. Opening an issue and linking the two failed runs.", None),
    ("general", "Alice Nguyen", 4, "Thanks Scout 🙏", None),
    ("design", "Alice Nguyen", 60 * 5, "First pass at the sidebar is up. Dark sidebar, white message pane.", None),
    ("design", "Bob Okafor", 60 * 4, "Love it. Should agents be visually distinct in the message list too?", None),
    ("design", "Alice Nguyen", 60 * 4 - 3, "Yes: a bot marker on the avatar, plus the Agent tag next to the name.", None),
    ("agents-lab", "Scout", 30, "Triage summary: 3 new issues, 1 duplicate closed.", None),
    ("agents-lab", "Builder Bot", 28, "Picking up the flaky login test. Will report back here.", None),
    ("general", "Builder Bot", 7, "I can reproduce it locally, it's a timezone issue.", 5),
    ("dm:Alice Nguyen+Bob Okafor", "Bob Okafor", 50, "Got a minute to look at the release notes?", None),
    ("dm:Alice Nguyen+Bob Okafor", "Alice Nguyen", 45, "Sure, send them over.", None),
    ("dm:Alice Nguyen+Scout", "Alice Nguyen", 20, "Scout, can you summarise yesterday's issues for me?", None),
    ("dm:Alice Nguyen+Scout", "Scout", 19, "Yesterday: 5 new issues, 2 closed. The flaky login test is the only one marked urgent.", None),
]
# (index in MESSAGES, member display name, emoji)
REACTIONS = [
    (0, "Bob Okafor", "🎉"), (0, "Scout", "🎉"), (0, "Builder Bot", "👍"),
    (4, "Alice Nguyen", "🚀"), (4, "Bob Okafor", "🚀"),
    (7, "Bob Okafor", "🙏"), (7, "Alice Nguyen", "🙏"),
    (13, "Alice Nguyen", "👀"),
]
# DMs referenced above as "dm:<member>+<member>".
DMS = [("Alice Nguyen", "Bob Okafor"), ("Alice Nguyen", "Scout")]


class Command(BaseCommand):
    help = (
        f"Create demo data for development: users {', '.join(u for u, *_ in HUMANS)} "
        f"(password '{PASSWORD}') and a '{WORKSPACE[0]}' workspace with human and agent members, "
        "channels and messages. Safe to run repeatedly."
    )

    @transaction.atomic
    def handle(self, *args, **options):
        if not settings.DEBUG:
            raise CommandError("seed creates users with a known password; it only runs with DEBUG on.")

        User = get_user_model()
        name, slug = WORKSPACE
        workspace, _ = Workspace.objects.get_or_create(slug=slug, defaults={"name": name})
        ensure_general(workspace)

        for i, (username, first, last) in enumerate(HUMANS):
            user, created = User.objects.get_or_create(
                username=username, defaults={"first_name": first, "last_name": last}
            )
            if created:
                user.set_password(PASSWORD)
                user.save()
            member, _ = Member.objects.get_or_create(
                workspace=workspace,
                user=user,
                defaults={
                    "kind": Member.Kind.HUMAN,
                    "role": Member.Role.OWNER if i == 0 else Member.Role.MEMBER,
                    "display_name": user.get_full_name(),
                },
            )
            join_default_channels(member)

        for agent_name in AGENTS:
            member, _ = Member.objects.get_or_create(
                workspace=workspace, kind=Member.Kind.AGENT, display_name=agent_name
            )
            join_default_channels(member)

        members = {m.display_name: m for m in workspace.members.all()}
        channels = {"general": Conversation.objects.get(workspace=workspace, name="general")}
        for channel_name, topic in CHANNELS:
            channels[channel_name], _ = Conversation.objects.get_or_create(
                workspace=workspace,
                kind=Conversation.Kind.CHANNEL,
                name=channel_name,
                defaults={"topic": topic, "created_by": members["Alice Nguyen"]},
            )
        for channel in channels.values():
            for member in members.values():
                ConversationMember.objects.get_or_create(conversation=channel, member=member)
        for a, b in DMS:
            channels[f"dm:{a}+{b}"] = get_or_create_dm(members[a], members[b])

        if not Message.objects.filter(conversation__workspace=workspace).exists():
            now = timezone.now()
            created = []
            for channel_name, author, minutes_ago, body, replies_to in MESSAGES:
                parent = created[replies_to] if replies_to is not None else None
                message = Message.objects.create(
                    conversation=channels[channel_name], author=members[author], body=body, parent=parent
                )
                # created_at is auto_now_add, so backdate it with an update.
                Message.objects.filter(pk=message.pk).update(created_at=now - timedelta(minutes=minutes_ago))
                created.append(message)
            for index, member_name, emoji in REACTIONS:
                Reaction.objects.create(message=created[index], member=members[member_name], emoji=emoji)

        self.stdout.write(
            self.style.SUCCESS(
                f"Seeded '{workspace.name}' at {workspace.get_absolute_url()} with "
                f"{workspace.members.count()} members, {len(CHANNELS) + 1} channels, {len(DMS)} DMs and "
                f"{Message.objects.filter(conversation__workspace=workspace).count()} messages. "
                f"Log in as alice or bob, password '{PASSWORD}'."
            )
        )
