# Trial board commands

Helper commands for people who would rather stay in Discord. Everything here
can also be done on the website's Trials page. Replies are private to you.
Trialists do not need any of them.

Commands name the trialist, not a trial number.

## Trial board members

Anyone holding the trial board role.

| Command | What it does |
|---|---|
| `/trial join trialist:@Player` | Volunteer for their trial. They are told in their channel and you are added to it. Several members can join the same trial. |
| `/trial leave trialist:@Player` | Step back. You are removed from their channel and they are told. |
| `/trial vouch trialist:@Player recommendation:recommend notes:...` | Tell staff how it went. `recommendation` is `recommend`, `more_time` or `concern`; `notes` is 5–1800 characters on communication, effort, participation and fit. Staff only. One per member per trial. |
| `/trial list` | Open trials: time left, volunteers, vouches. |
| `/trial status trialist:@Player` | One trial's card. |

Spontaneous trial? Skip `/trial join`: play, then `/trial vouch`. Vouching counts
you as one of their volunteers.

## Trialists

| Command | What it does |
|---|---|
| `/trial status` | Your own trial: when it ends and who your volunteers are. |

## Staff

Anyone holding a configured staff role.

| Command | What it does |
|---|---|
| `/trial start trialist:@Player channel:#their-channel` | Start a trial by hand. Normally not needed: accepting the application on the website starts it. Use it for members accepted before this was enabled. |
| `/trial close trialist:@Player outcome:accepted` | Record `accepted`, `declined` or `withdrawn`. Does not change ranks or roles, and does not message the trialist. |
| `/board status` | Whether the board is paused, and any messages that failed to send. |
| `/board pause` / `/board resume` | Stop or restart trial actions and outgoing messages. Nothing is lost while paused. |
| `/board recover delivery:45 action:found message_id:...` | A message is marked uncertain when the bot cannot tell whether it sent. Check the channel for footer `Trial N · delivery J`. If it is there, use `found` with its message ID; if it is not, use `action:retry`. |

Adding or removing board members is done by giving or taking away the trial
board role. There is no command for it.
