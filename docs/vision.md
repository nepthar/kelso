# A small cloud you own

Imagine you run a plumbing business. Your crew can pull up the schedule
on their phones from any job site. The person at the office can move an
appointment and everyone sees the change. The whole thing runs on a little
computer you already own.

One Friday you ask a coding agent to change the schedule.

> When we have to order a part, put the job on a list called “Waiting for
> parts.” When the part comes in, remind the person who ordered it to book
> a return visit.

You try it out, change your mind about who gets the reminder, and by Monday
the crew is using it. You've never written a line of code.

**Kelso's goal is to make it practical for ordinary people to own and change
the software they depend on, while keeping the convenience of doing things
together online.**

## Run software like it's 1997

One of the best ideas in the hacker culture of the ’90s was that if
someone made something useful, you could get a copy, take it apart, make
it work your way and pass it on. There was a pretty big assumption in
there about how good you were at programming.

A coding agent can now do a lot of that work. The plumber knows exactly
what happens to a job when a part is on back order. That's the expertise
that ought to count when designing the schedule.

There's still a fair distance between “it works on my laptop” and “my
crew uses it every day.” That's the part Kelso takes on.

## Two ways to share an app

**Send a link.** Everyone on the crew needs the same schedule. They should
be able to open it wherever they work, sign in and get on with the job.
You decide who gets in. You also decide which apps stay on your home or
office network.

**Send a copy.** A friend who runs an electrical business wants that
parts list too. Give her the app. She can run it on her own machine,
with her own accounts and an empty schedule. If she adds a handy way
to track returns, she can send it back.

Sometimes the useful thing to share is just a small addition to a big
program. Kelso's [Jellyfin bundle](../apps/net.klso.jellyfin.klso.md)
uses the existing Jellyfin image and adds a short script so a browser
can go straight from the household's sign-in to the right Jellyfin
account. The next household can reuse that work.

## Small enough to call upstairs

One person can look after a computer for a whole household or a small
business. Someone else can spend an afternoon making an app and call
upstairs, “Can you put this on the server for me?” Five minutes of help
can be a perfectly good way to publish software.

The operator should be free to go away for the weekend. People still
need to open their apps, and the backups still need to run.

## Room to change your mind

It's easier to experiment on Friday if you know how to get Thursday's
schedule back. Kelso normally backs up an app before updating it. You
can [restore it to a point in time](install.md#restore-one-app), bringing
the app, its settings and its backed-up data back together. Changes made
since then disappear from the live app.

You hold the recovery phrase. You can keep the files, move to another
machine and decide which changes to take next. That includes deciding
what to do if the person who made the software stops working on it.
