# Trial board commands

Helper commands for people who would rather stay in Discord. Everything here
can also be done on the website's Trials page. Replies are private to you.
Trialists do not need any of them.

Commands name the trialist, not a trial number.

## Trial board members

Anyone holding the trial board role.

| Command | What it does |
|---|---|
| `/trial join trialist:@Player` | Pick up their trial. They are told in their channel and you can write in it. Several members can join the same trial. |
| `/trial leave trialist:@Player` | Step back. You can still read their channel but not write in it, and they are told. |
| `/trial vouch trialist:@Player recommendation:recommend notes:...` | Tell staff how it went. `recommendation` is `recommend`, `more_time` or `concern`; `notes` is 5–1800 characters on communication, effort, participation and fit. Staff only. One per member per trial. |
| `/trial list` | Open trials: time left, who from the Trial Board is on each, vouches. |
| `/trial status trialist:@Player` | One trial's card. |

Spontaneous trial? Skip `/trial join`: play, then `/trial vouch`. Vouching does
not put you on their trial, and the trialist is never told about it. The whole
Trial Board can read every trial channel; join to write in one.

## Trialists

| Command | What it does |
|---|---|
| `/trial status` | Your own trial: when it ends and who from the Trial Board is on it. |

## Staff

Anyone holding a configured staff role.

| Command | What it does |
|---|---|
| `/trial start trialist:@Player channel:#their-channel` | Start a trial by hand. Normally not needed: accepting the application on the website starts it. Use it for members accepted before this was enabled. |
| `/trial extend trialist:@Player days:7` | Give an open trial 1–60 more days, before or after its end date has passed. Days are added to the end date, or to today if that has passed. They are told the new date in their channel. Not possible once there is a verdict. |
| `/trial close trialist:@Player outcome:accepted` | Give the verdict; the trial ends at once. `accepted`: they are welcomed, become a Quester when the trial period ends, and staff are pinged then to set the in-game rank. `declined` needs `reason:` (5–1000 characters, shown to the trialist): they are told why and leave the clan. Either way the channel stays open 24 hours after that, then is saved to the transcripts channel and deleted. `withdrawn` only records the outcome. |
| `/trial undo trialist:@Player` | Take back a verdict given by mistake: an approval before the promotion has happened, or a withdrawal. The trial opens again as it was; if the trialist was already told the verdict, they are told it was a mistake. A failed trial cannot be undone. |

Running the board itself is done on the website's Trials page: pausing and
resuming, a problem the bot has found with its channels, and messages that did
not send. There are no `/board` commands.

Adding or removing board members is done by giving or taking away the trial
board role. There is no command for it.
