---
title: Beta and limits
description: Lokra Cloud is free during its beta. What it includes, what counts as an agent action, and what happens at the monthly limit.
---

Lokra Cloud is free while it is in beta. There is no card to enter and nothing to cancel. The open-source gate is free whatever you do, and it keeps working on its own if you never use Cloud.

## What the beta includes

| | Lokra Cloud beta |
| --- | --- |
| Price | Free |
| Agent actions a month | 25,000 |
| History | 7 days |
| People, agents and databases | Unlimited |
| Approvals, pauses and alerts from your phone | Yes |

Need more history or a higher limit? Email hello@lokra.dev and tell us what you need.

If paid plans arrive later, owners will hear at least 30 days before anything changes, and nothing will be charged unless an owner chooses a plan. See the [terms](/terms).

## The Billing page

Open **Billing**, or on a phone tap **More**, then **Billing**. Everyone in the organisation can see it. It shows:

- **Agent actions this month**, as a count out of 25,000, with a bar and the day the count resets.
- **History**, and how many **People**, **Agents** and **Databases** your organisation has.

## What counts as an agent action

An agent action is one entry in a gate's signed ledger that Cloud copies: a read, a proposed, approved or executed write, a refused query, a stopped request, or a pause.

- Cloud counts actions per organisation, across all of its gates, per calendar month in UTC.
- An entry counts once. If a gate sends the same entry again, for example after a dropped connection, it does not count twice.
- Decisions made in Cloud are not actions in themselves. The entries they cause on the gate, such as `write_approved` or `agent_paused`, are.
- When you connect a gate for the first time, it sends the entries already in its ledger, and those count too.

The Activity page's filters show the kinds of entry Cloud copies. See [Activity and export](/docs/cloud-activity#filters).

## What happens over the limit

Nothing stops. Approvals, pauses and syncing keep working, and every gate keeps its full ledger. What changes:

- Cloud stops copying new ledger entries until the month resets.
- Agents, pending writes, decisions and phone alerts keep syncing, because they do not depend on ledger entries. You can still approve, deny, pause and resume.
- The Billing page shows how many entries were not copied, with **Your gates still have every one in their own ledgers.**
- The Activity page shows a notice that Cloud has copied this month's actions.

The entries Cloud did not copy are still on each gate. Read them there with `lokra log`, `lokra report` or `lokra evidence`. See [Audit ledger](/docs/audit).

## History

Cloud keeps 7 days of activity. Older entries are deleted at the daily clean-up, at 03:17 UTC. Export what you need to keep; see [Export](/docs/cloud-activity#export). Each gate's own ledger keeps everything for as long as you like.
