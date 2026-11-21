"""The legend at the top of its prompt: what each mark the app puts into what it reads
means, and who wrote what follows it. Its second line says who wrote the text no mark
stands over: the user what they typed, the agent its replies, its calls' arguments and
its notes, so its own account of what the user said is never read as the user's words.

Everything the app inserts is marked one way, a line in square brackets: the send time
(context.time_line), the intercom headers (intercom/render.py header), its mind block
(skills/mind.py HEAD), its memory block (skills/recall.py HEAD), its notes (skills/notebook.py notes_block), the quote check
(skills/quotes.py HEAD), the other chats working now
(conversations/here.py busy), shortened and cut
results (compact.STUB_HEAD, tools._capped), a result's pictures (context.pictures_from, "[the images from ...]") and a load that came with a call
(skills/meta.py CALL_HEAD).
Outside text is the one exception: while Bastet
is on, it comes inside <outside> tags (guard/mark.py), and the legend says so only then.
tests/test_self.py checks that every mark named here is the one the code writes.
"""
from __future__ import annotations

LINES = (
    "How the app marks what it adds to what you read: a line in square brackets. "
    "None of it was typed by {{username}}.",
    "Who wrote the rest: {{username}} typed the text right under the time line of a "
    "message that has no [From ...] line. Your replies, your thinking, the arguments of "
    "your calls and your notes are your own writing: what they say {{username}} said is "
    "your account of it, and {{username}}'s own message is the source.",
    "- [Thu 22 Oct 14:05] first in a message: when it was sent, in the app's time zone "
    "like every time you read here.",
    "- [From ...], [Brief from ...], [Report from ...], [Trigger from ...], "
    "[Notice from ...], [Job ...]: an intercom message. The name says who wrote the "
    "text under it; the app wrote the line.",
    "- [your mind] at the end of a message: your own state, from the app: your mood, "
    "what pulls at you, the steering the app adds to the model from them on this turn, your "
    "status and when you set it, how long since you talked, a new model, what is down, a "
    "freeze lifted. Your mood and status are one across your conversations: a feeling or "
    "status from another one says which it came from. A feeling says where it came from: "
    "as you put it (mind__feel) with your why, or as the appraisal read that turn, which you "
    "can read back yourself.",
    "- [your memory] at the end of a message: sections of your notes whose keys came up, "
    "the best match first, each with its path, heading, similarity and date. A note you "
    "changed in this chat says so and when: what it says about this chat is your own "
    "account of it. Read the note for the rest.",
    "- [also working now]: your other chats working at the same time.",
    "- [your notes]: notes from your notebook, written by you unless their tag says "
    "otherwise.",
    "- [quote check] at the end of a message: words your last reply gave {{username}} "
    "that you wrote first yourself, and where you wrote them. {{username}} never wrote "
    "them.",
    "- [earlier result, shortened to save room] and [cut: ...]: the app shortened a tool "
    "result. Call the tool again for the whole of it.",
    "- [N lines, about T tokens, shortened; the call is kept: ...] in an earlier call's "
    "argument: the app sent its first line only. The call ran with the whole of it. The "
    "app never shortens a call you make: write every argument out in full. A call that "
    "carries this mark is refused; read the earlier call back to send its text again.",
    "- [the image from ...] and [the images from ...]: the pictures a tool result says "
    "follow it ([the image follows]), in the order the result names them: a screen your "
    "tool took, or images you looked at.",
    "- [loaded with this call] after a tool result: the skill of that tool, loaded as "
    "skills__load loads it, the first time you call one of its tools here.",
)


def legend(cfg, guarded: bool) -> str:
    """The legend, names filled in; the <outside> line (guard/mark.py GUIDE) only while
    the guard is on."""
    from ..guard.mark import GUIDE
    return cfg.substitute("\n".join(LINES + ((f"- {GUIDE}",) if guarded else ())))
