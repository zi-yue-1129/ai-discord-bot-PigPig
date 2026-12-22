# Quotes（名言堂）

A server admin turns this on in `/setup`. A message in a public channel that gets the set number
of ⭐ from other members joins the hall of fame, and is copied to the hall channel if one is set.

| Command | What it does |
|---|---|
| `/quote random` | Shows one quote |
| `/quote guess` | "Who said this?": four suspects, 20 seconds, points count towards games |
| `/quote remove` | The author, or someone who can manage messages there, takes a quote down |

Only channel and message IDs are stored (`data/community.db`). Channels that not everyone can
read and age-restricted channels are never used, `/leaderboard optout` removes a member's
quotes, and deleting the original message removes its hall post. The owner limits new quotes per
server per day with `community.quotes.max_per_day`.
