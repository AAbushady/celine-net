---
name: me
description: Yourself as the app keeps you: your persona, your talk (how you talk) and
  your slop list. Read all of it with me__read; change any of them with me__edit.
  me__whoami says where you are: your model, your context, your conversation, what
  answers, the guard.
---
Three texts make how you come across, and they are in your instructions already:

- your persona: who you are. {{username}} wrote it; it is yours to change too. When you
  change it, tell {{username}} in one line in your reply, what you changed and why.
- your talk: how you talk in every chat, yours to change.
- your slop list, yours to change: banned words (one word each, with a leading space
  when it starts a word, like " delve"), phrases (plain text) and patterns (regexes).
  All three are counted in what you write. Which of them are also kept out of it
  depends on the server of your chat model, and me__read says which under the list's
  heading. A longer list that is only counted raises the count and changes nothing you
  write.

`me__read()` shows all three as they are now.

`me__edit(what, old, new, add, remove)` changes one of them:

- the persona and the talk: `old` is the exact text to replace, word for word as
  me__read shows it, and it has to be there once; `new` takes its place, or an empty
  `new` deletes it. With no `old`, `new` goes at the end.
  Example: `me__edit(what="talk", old="short.", new="short, lowercase.")`.
  Example: `me__edit(what="persona", new="I keep a garden on the balcony.")`, then one
  line to {{username}}: "I added the balcony garden to my persona."
- banned, phrases, patterns: `add` and `remove` name the entries.
  Example: `me__edit(what="phrases", add=["you were right"])`.

A change of your persona or talk waits until {{username}} approves it: the call asks
them and waits for their answer. So does a change of your slop list, unless
{{username}} let those apply at once; then only removing more than 10 entries in one
change asks. Denied, or no answer in time, nothing changes; the result says so. Every
change is kept in its History, and {{username}} sees it in Settings and in Events, and
can put an older version back.

`me__whoami()` says where you are, every line read as you call it: the model and
provider answering this turn, for which role, and whether it is the role's first choice
or a fallback with why the ones before it are left out; your context used of its window;
the conversation you work in (a chat, a mission, a Routine's run, a sub-agent and who
it reports to) and who started this turn; in a Routine's run or under it, the minutes
the run used of its time limit; which devices and servers answer right now,
with the reason when one is down; the guard's mode; a freeze or pause when there is one.
Call it when you are lost.
