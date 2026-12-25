# Trial board: Discord side

Paired with `stabilisite-backend`, which owns all trial data and rules, and
`stabilisite`, whose `/trials` pages are where board members and staff mostly
work. Stabilibot delivers the messages, lets Trial Board members into trial channels,
reports role changes and channel activity, and offers a few helper commands.
Both services are off by default.

## What a trialist sees

Everything happens in the private channel made when they applied:

1. A welcome when staff accept their application: the trial has started and
   when it ends.
2. "X from the Trial Board will be helping with your trial" each time a board member
   picks up their trial. That member can then write in the
   channel. Everyone else on the Trial Board can read it but not write.
3. They chat there, find a time, and play. Nothing is scheduled by the bot.
4. A nudge if the channel goes quiet for 3 days, and a last call 5 days before
   the trial ends. They are never told whether, when or by whom a vouch was given.
   If staff extend the trial, a ping with the new end date.
5. Staff's verdict, with a ping:
   - **Failed**: why, in staff's words, and that the trial has ended. They
     leave the clan (website rank and Discord roles) straight away. The channel
     stays open for 24 hours for closing words.
   - **Approved**: a welcome, and when they become a Quester (the end of the
     trial period). At that time they are promoted and told so, staff are
     pinged in the staff channel to set the in-game rank, and the channel
     stays open for 24 more hours.
6. After those 24 hours the bot saves the channel as an HTML transcript in the
   transcripts channel (`TICKET_TRANSCRIPT_CHANNEL_ID`, the same one tickets
   use) and deletes the channel. It is never deleted unless the transcript was
   posted first.

A trialist whose application predates this feature has no recorded channel;
they get the same messages by direct message instead, and there is nothing to
save or delete.

The backend makes the rank changes (through the bot's role endpoints, like
every other rank change); this module only posts and archives.

## What the board sees

A card per trial in the private queue channel, kept up to date, plus reminders:
a trial nobody has picked up after 2 days pings the trial board role there, and
one with no vouches a week in pings the members on it.
Vouches go only to the staff channel; a member can read their own back on the
website. See [the commands](trial-board-commands.md).

## Roles

- **Trial board**: anyone holding one of the Trial Board roles chosen in the
  website's settings. Giving or removing that role in Discord is the whole
  process. The bot tells the backend as it happens and sends the full list on
  startup and whenever the chosen roles change.
- **Staff**: anyone holding one of the staff roles chosen there. Separately,
  `cogs/staff_sync.py` makes holders of the `Staff` role admins on the website.

## Configure

1. Deploy the backend and let its migrations run. See its `docs/trial-board.md`.
2. Backend env: `TRIAL_BOARD_GUILD_ID` (the same server as the bot's
   `GUILD_ID`) and `TRIAL_BOARD_API_KEY`.
3. Bot env: `GUILD_ID`, `BACKEND_URL`, `BACKEND_API_KEY`, the same
   `TRIAL_BOARD_API_KEY`.
4. Channels: a private queue channel (staff and trial board roles) and a
   private staff channel (staff roles only). `@everyone` must not see either.
5. Permissions: View Channel, Send Messages, Embed Links and Read Message
   History in those channels and in trial channels, plus **Manage Permissions
   on the trial channels** so the Trial Board role can read them and members on a trial can write, and
   **Manage Channels** there so a finished trial's channel can be deleted.
   In the transcripts channel: Send Messages, Embed Links and Attach Files.
   Set `TICKET_TRANSCRIPT_CHANNEL_ID` (it falls back to `VERIFY_LOG_CHANNEL_ID`);
   with neither set, closing a channel fails and shows up for staff on the
   Trials page as a message that did not send, and the channel is kept.
6. Set `TRIAL_BOARD_ENABLED=true` on both services and restart.
7. On the website, a staff member opens Trials, then Settings, picks the two
   channels and the roles, and saves. The board is then running; there is
   nothing to resume, now or after later restarts.

The bot keeps no settings of its own. There is no config file: the channels,
roles and reminder timings are stored by the backend and handed to the bot on
every poll, so a change saved on the website applies within about 30 seconds
and survives redeploys. The bot's `/channels` and `/roles` HTTP endpoints give
the settings page names to choose from.

Staff run the board from the website's Trials page, not from Discord: that is
where they see problems, deal with messages that did not send, and can pause
everything in an emergency.

Channel checks fail closed: if a role or member who should not see the queue or
staff channel can, or the backend is set up for a different server, the bot sends
nothing and reports the reason to the backend, which shows it to staff on the
Trials page. It rechecks every 30 seconds and carries on by itself once fixed.

## Delivery and outages

The bot polls every 30 seconds for one message at a time. If the backend is
down nothing is sent and nothing is retried blindly. A send that may or may not
have landed is marked uncertain and blocks that trial's later messages until
staff check the channel and, on the Trials page, send it again or drop it. Before posting a quiet
reminder the bot reads the channel; if people did talk while it was offline it
reports that and drops the reminder.

## Tests

```sh
python -m pip install -r requirements.txt httpx==0.28.1
python -m unittest discover -s tests -v
python -m trial_board_bot.demo
```

These are offline. Before enabling for the clan, run through it once on a test
server: role add/remove, accept an application on the site, pick the trial up, check
the channel message and access, vouch, one of each reminder, and both verdicts
through to the transcript and the channel being deleted.
