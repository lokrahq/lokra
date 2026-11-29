---
title: Team and roles
description: Bring your team into Lokra Cloud with an invite link or by name, sign in with GitHub or Google, switch between organisations, and what owners, approvers and viewers can each do.
---

Everyone in a Lokra Cloud organisation sees the same gates, agents, requests and activity. What they can change depends on their role: owner, approver or viewer. One person signs up and creates the organisation, then invites the rest with an invite link or by name.

## Your organisation

The first time you sign in to [cloud.lokra.dev](https://cloud.lokra.dev), unless you arrived with an invite, Cloud creates an organisation named after your GitHub username or the part of your Google email before the `@`, and makes you its owner. Rename it on the **Team** page. Your organisation and role appear under the Lokra Cloud name in the left rail, such as `Acme Health · owner`. On the Team plan, the plan name follows, such as `Acme Health · owner · Team`.

## Sign in

Cloud offers **Continue with GitHub** and **Continue with Google**. Use whichever account the person who invited you expects: a GitHub username invite only matches that GitHub account, and an email invite only matches a Google account with that email. An invite link works with either. A GitHub account and a Google account are separate people in Cloud, even when they belong to the same person.

Cloud asks GitHub only to read your profile (the `read:user` scope), and asks Google for your email and profile, and only accepts Google accounts whose email Google has verified. It keeps your username or email, your name and your avatar.

## Roles

| What you can do | Owner | Approver | Viewer |
| --- | --- | --- | --- |
| See the Inbox, Agents, Activity, Exposure, Gates, Team and Billing pages | Yes | Yes | Yes |
| Export activity as CSV or JSON lines | Yes | Yes | Yes |
| Approve and deny writes | Yes | Yes | No |
| Pause and resume agents | Yes | Yes | No |
| Get phone alerts when a write is waiting | Yes | Yes | No |
| Create gate tokens and remove gates | Yes | No | No |
| Invite people, with any role, and cancel invites | Yes | No | No |
| Remove people and rename the organisation | Yes | No | No |
| Start a trial, upgrade and manage billing | Yes | No | No |

The Team page sums it up: owners manage the team, gates and billing, approvers decide on writes and pause agents, and viewers only watch.

Cloud checks the role on the server for every action, not only in the page. If someone tries anyway, Cloud refuses with a message such as:

| Action | Message |
| --- | --- |
| A viewer approves, denies, pauses or resumes | `your role can view but not approve or pause` |
| A non-owner creates a gate token | `only owners can add gates` |
| A non-owner removes a gate | `only owners can remove gates` |
| A non-owner invites someone or makes an invite link | `only owners can invite` |
| A non-owner removes someone | `only owners can remove people` |
| A non-owner renames the organisation | `only owners can rename the organisation` |
| A non-owner starts checkout | `only owners can change the plan` |
| A non-owner opens Manage billing | `only owners can manage billing` |

In the page, people without the role do not see those controls. Viewers see **view only** on each request. Approvers and viewers do not see **Connect a database** or **Remove gate** on the Gates page, or the invite and remove controls on the Team page. On the Billing page they see **Ask an owner to upgrade**.

### Choosing roles

- **Owner** for the people who run Lokra and pay for it. Keep this group small: owners can connect and remove gates, and removing a gate deletes its history in Cloud.
- **Approver** for anyone who should decide on writes and be woken by an alert, such as on-call engineers, data owners and the operations staff who approve changes.
- **Viewer** for people who need to see what agents do without acting on it, such as auditors and security reviewers.

Lokra charges nothing per person, so you can give each person the narrowest role that fits.

## Invite with a link

Only owners can invite. An invite link is the simplest way: you send it however you like, and it works with a GitHub or a Google account.

1. Open **Team**. On a phone, tap **More**, then **Team**.
2. Under **Send an invite link**, choose a role: **Approver** (the default), **Viewer** or **Owner**.
3. Optionally, note who it is for, such as `for Ravi in ops`. Only owners see the note.
4. Choose **Create link**, then **Copy**, and send it to the person.

The link is shown once. It works for one person, for 7 days, and appears under **Waiting to join** with its note and expiry until someone uses it. Anyone holding it can join with its role, so send it straight to the person rather than posting it in a shared channel. **Cancel** stops it working at once.

The person opens the link, sees which organisation invited them, who invited them and what their role lets them do, and signs in. If they already use Cloud, they confirm with **Join**. Either way they land in your organisation's Inbox. A link that was used, cancelled or has expired says so, and asks them to get a new one.

## Invite by name

If you know the person's GitHub username, or the email they sign in to Google with, you can invite them by name instead:

1. Under **Or invite by name**, type the GitHub username or the email. A leading `@` on a username is fine.
2. Choose a role and **Invite**.

The invite appears under **Waiting to join**, marked `joins when they sign in`. Cloud matches it to their GitHub username or Google email, ignoring upper and lower case, the next time they sign in, or the next time they open Cloud if they are already signed in. To change the role on a pending invite, invite the same name again with the new role. **Cancel** withdraws it.

## Belong to more than one organisation

Someone can belong to several organisations, for example their own and a client's. Joining through an invite link takes them straight to the new organisation. When someone belongs to more than one, a switcher appears under the Lokra Cloud name in the left rail, and **Your organisations** on the Team page lists them with a **Switch** button. Each browser remembers which organisation it last worked in.

## Remove people

Owners see **Remove** next to everyone else on the Team page. Removing someone takes away their access to the organisation at once and stops its phone alerts to them. It does not touch their own organisations, if they have any. You can invite them again later.

An organisation always keeps at least one owner. To hand it over, invite the new owner first, then ask them to remove you. Cloud refuses to remove the last owner with `an organisation needs at least one owner; make someone else an owner first`.

To change someone's role, remove them and invite them again with the new role.

## How people appear in the ledger

When someone decides in Cloud, the gate records it in its signed ledger under their GitHub username, or their Google email, followed by `(cloud)`, such as `dana (cloud)`. The same name appears on the Agents page for a paused agent (`paused by dana (cloud)`), in Cloud's Activity page (`by dana (cloud)`) and in the `decided_by` column of exports. See [Lokra Cloud](/docs/cloud#how-decisions-come-back).

A write that needs two people needs two different names. One person cannot approve it twice from Cloud. See [Two-person approvals](/docs/cloud-alerts#two-person-approvals).

## No per-seat pricing

Every plan includes unlimited people, agents and databases. In the words of the Billing page: more approvers and narrower agents make you safer, so Lokra never charges for them. Plans differ only in how much activity Cloud keeps and for how long. See [Plans and billing](/docs/cloud-billing).
