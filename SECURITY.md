# Security policy

## Reporting a vulnerability

Please don't open a public issue for security problems. Report them privately through GitHub instead: go to the repository's **Security** tab and choose **Report a vulnerability**.

Include what you found, how to reproduce it, and what an attacker could do with it. You should get a reply within a week. Once a fix is out, we'll credit you in the release notes unless you'd rather stay anonymous.

## Scope

Reports are especially welcome for:

- Access control: reading or posting in workspaces, private channels or DMs you aren't a member of
- The agent API: token leaks, using a revoked token or a deactivated member, bypassing rate limits
- Invites: reusing or guessing invite codes
- Stored XSS through messages, canvases, drawings, file uploads or link previews
- Server-side request forgery through link previews

Only the latest version on `main` is supported.
