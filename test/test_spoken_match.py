"""Rule 2 of the duplex voice contract: only the agent's own sentence is played.

``fixtures/duplex_spoken_replies.json``: 60 replies, each with every different text two
public speech-to-speech models wrote for it, in 420 turns. The rest is made by hand.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from kiro_crew.spoken_match import says

REPLIES = json.loads(
    (Path(__file__).parent / "fixtures" / "duplex_spoken_replies.json").read_text("utf-8")
)
#: The two ways a turn went wrong: the model answered by itself, or said nothing.
NOT_THE_REPLY = ("I do not have that information.", "")
#: Right readings that left a sign of a path or a name unsaid: they go to text-to-speech.
SIGN_UNSAID = (
    "The log is at var log system.log and it is 40 megabytes.",
    "I wrote the notes to home directory Documents notes plan dot md.",
    "I renamed report final v two dot docx to report twenty twenty six dot docx.",
    "I added a test in test login page dot py and it passes.",
)


@pytest.mark.parametrize(("sentence", "spoken"), REPLIES, ids=[r[0][:40] for r in REPLIES])
def test_what_real_models_said(sentence: str, spoken: list[str]) -> None:
    assert {s: says(sentence, s) for s in spoken} == {
        s: s not in NOT_THE_REPLY + SIGN_UNSAID for s in spoken
    }


@pytest.mark.parametrize(
    ("sentence", "spoken"),
    [
        ("It fell to -5.", "It fell to minus five."),
        ("That is $1.", "That is one dollar."),
        ("That is $0.05.", "That is zero dollars and five cents."),
        ("Line 212 fails.", "Line two twelve fails."),
        ("I can’t, it’s locked.", "I can't, it's locked."),
        ("The URL is ready.", "The u r l is ready."),
        ("It took 40 MB.", "It took forty MB."),
        ("Wait .5 seconds.", "Wait point five seconds."),
        ("Twenty-six are left: go on.", "twenty six are left, go on"),
        ("Calculate 10 − 2.", "Calculate ten minus two."),
        ("The rate is 8 kB/s.", "The rate is eight kB slash s."),
    ],
)
def test_another_spoken_form_is_the_same_sentence(sentence: str, spoken: str) -> None:
    assert says(sentence, spoken)


@pytest.mark.parametrize(
    ("sentence", "spoken"),
    [
        ("Open https://x.com/a now.", "Open https slash slash x dot com slash a now."),
        ("They are left — go on.", "They are left, go on."),
        ("Open report-2026.docx.", "Open report twenty twenty six dot docx."),
        ("Meet at 6:00 PM.", "Meet at six PM."),
        ("Meet at 6:05.", "Meet at six oh five."),
        ("Pick 3-5 files.", "Pick three to five files."),
        ("It took 40 MB.", "It took forty megabytes."),
        ("That is $5 million.", "That is five million dollars."),
        ("It is due January 14.", "It is due January fourteenth."),
    ],
)
def test_a_form_this_does_not_take_goes_to_text_to_speech(sentence: str, spoken: str) -> None:
    assert not says(sentence, spoken)


@pytest.mark.parametrize(
    ("sentence", "spoken"),
    [
        # negation, words and names
        ("I could not find it.", "I could find it."),
        ("I didn't send it.", "I did send it."),
        ("I sent it.", "I sent it. Anything else?"),
        ("I sent it to Ann.", "Let me check. I sent it to Ann."),
        ("I sent it to Ann.", "I sent it to Anne."),
        ("Tom wrote to Ann.", "Ann wrote to Tom."),
        ("Two of three passed.", "Three of two passed."),
        ("The build passed. The tests failed.", "The build passed."),
        ("Do not delete it.", "Do delete it, not"),
        # digits
        ("12 of 38 failed.", "Twelve of thirty nine failed."),
        ("12 of 38 failed.", "Thirty eight of twelve failed."),
        ("Line 212 fails.", "Line two hundred and thirteen fails."),
        ("It took 1.2 seconds.", "It took twelve seconds."),
        ("It took 1.2 seconds.", "It took 12 seconds."),
        ("It took 1.2 seconds.", "It took one two seconds."),
        ("It took 1.2 seconds.", "It took two point one seconds."),
        ("Rooms 12 and 34.", "Rooms 1 and 234."),
        ("There are 1,606 tests.", "There are 1,660 tests."),
        ("There are 1,606 tests.", "There are one, 606 tests."),
        ("It is 6:05.", "It is six fifty."),
        ("It is 6:05.", "It is six five."),
        ("Version 0.18.2 is out.", "Version zero point eighteen is out."),
        ("Version 0.18.2 is out.", "Version 0.1.82 is out."),
        ("Wait .5 seconds.", "Wait five seconds."),
        ("Wait .5 seconds.", "Wait 5 seconds."),
        ("It fell to -.5.", "It fell to .5."),
        ("It is 1,5 meters.", "It is one five meters."),
        ("It is 10⁵ rows.", "It is 105 rows."),
        # sign, unit, currency, day half
        ("It fell to -5.", "It fell to five."),
        ("It fell to 5.", "It fell to minus five."),
        ("It rose 6%.", "It rose six."),
        ("It rose 6.", "It rose 6%."),
        ("The bill is $5.", "The bill is five euros."),
        ("The bill is $5.", "The bill is five."),
        ("The bill is $5.", "The bill is €5."),
        ("The bill is $5.20.", "The bill is five dollars."),
        ("The bill is $5.20.", "The bill is five dollars and two cents."),
        ("That is $5 million.", "That is five dollars."),
        ("That is $5 million.", "That is five billion dollars."),
        ("It took 40 MB.", "It took forty gigabytes."),
        ("It took 40 MB.", "It took 40 Mb."),
        ("It took 40 Mb/s.", "It took forty MB s."),
        ("It draws 5 mW.", "It draws 5 MW."),
        ("It draws 5MW.", "It draws five mw."),
        ("It weighs 5 mg.", "It weighs 5 Mg."),
        ("The interval is five ms.", "The interval is five Ms."),
        ("The rate is 8 kb/s.", "The rate is 8 kB/s."),
        ("The tolerance is 5e-3.", "The tolerance is 5e3."),
        ("The offset is − 5 volts.", "The offset is five volts."),
        ("Calculate 10 − 2.", "Calculate ten two."),
        ("Continue when x!=0.", "Continue when x=0."),
        ("Continue when x! = 0.", "Continue when x = 0."),
        ("Rooms 20 5.", "Rooms twenty five."),
        ("Run it if !ready.", "Run it if ready."),
        ("Mail a@b.com.", "Mail a b.com."),
        ("It is issue #5.", "It is issue five."),
        ("It took 40 ms.", "It took forty seconds."),
        ("Meet at 6:00 PM.", "Meet at six AM."),
        # paths
        ("Delete ~/notes.", "Delete /notes."),
        ("Delete ~/notes.", "Delete notes."),
        ("Clean / now.", "Clean now."),
        ("Open a/b.py.", "Open b/a.py."),
        # other scripts, and nothing at all
        ("我不能发送。", "我能发送。"),
        ("有 3 个文件。", "有 4 个文件。"),
        ("送信できません。", "送信できます。"),
        ("Done.", ""),
        ("", "Done."),
    ],
)
def test_a_changed_meaning_never_passes(sentence: str, spoken: str) -> None:
    assert not says(sentence, spoken)


#: Every sign a keyboard has, and the ones agents write, that is no sentence punctuation.
SIGNS = "#$%&*+-/<=>@\\^_`|~§±×÷−–—≈≠≤≥°€£¥→•"


@pytest.mark.parametrize("sign", [*SIGNS, *".,?!;:", "e-", "!=", "<=", "->"])
@pytest.mark.parametrize("place", ["x {} 5", "x{}5", "5{}x", "5 {} 3", "5{}3", "x {}5", "a {} b"])
def test_no_sign_is_ever_left_out(sign: str, place: str) -> None:
    """With any spaces around it: a missing sign is no match, in either direction."""
    written, without = f"Set {place.format(sign)} now.", f"Set {place.format(' ')} now."
    assert not says(written, without)
    assert not says(without, written)
    assert says(written, written)
