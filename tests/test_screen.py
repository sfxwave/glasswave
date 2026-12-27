import io

import pytest
from PIL import Image, ImageDraw, ImageFont

from glasswave import screen
from glasswave.screen import Box, Line, match, merge

LINES = [Line("Wi-Fi", .2, .1), Line("Share", .5, .5), Line("Share Wi-Fi Password", .5, .7), Line("ettings app", .5, .9)]


def test_whole_line_wins_over_part():
    assert match("share", LINES) == [LINES[1]]


def test_part_of_a_line():
    assert match("password", LINES) == [LINES[2]]


def test_ignores_case_and_punctuation():
    assert match("WIFI", LINES) == [LINES[0]]


def test_dropped_first_letter():
    assert match("Settings app", LINES) == [LINES[3]]


def test_nothing_matches_nothing():
    assert match("Cancel", LINES) == [] and match("!!", LINES) == [] and match("", LINES) == []


def test_other_alphabets_can_match():
    assert match("настройки", [Line("Настройки", .5, .5)])


@pytest.mark.skipif(not screen.available(), reason="Tesseract is not installed")
def test_reads_text_and_every_button_colour():
    im = Image.new("RGB", (1206, 2622), "white")
    d = ImageDraw.Draw(im)
    font = ImageFont.load_default(54)
    want = {"Notifications": 200, "Delete Account": 400}
    d.text((100, 200), "Notifications", font=font, fill="black", anchor="lm")
    d.text((100, 400), "Delete Account", font=font, fill=(255, 59, 48), anchor="lm")
    for i, (word, colour) in enumerate((("Continue", (0, 122, 255)), ("Allow", (52, 199, 89)), ("Remove", (255, 59, 48)), ("Install", "black"))):
        y = want[word] = 800 + i * 300
        d.rounded_rectangle((100, y - 80, 1106, y + 80), 40, fill=colour)
        d.text((603, y), word, font=font, fill="white", anchor="mm")
    buf = io.BytesIO()
    im.save(buf, "PNG")
    lines = screen.read(buf.getvalue())
    for text, y in want.items():
        m = match(text, lines)
        assert len(m) == 1, (text, lines)
        assert abs(m[0].y - y / 2622) < .015


def test_two_readings_of_one_button_are_one_place():
    full, part = Box("Start the first lesson", .2, .5, .8, .52), Box("the first lesson", .4, .5, .8, .52)
    assert merge([part, full]) == [full]
    other = Box("Start the first lesson", .2, .7, .8, .72)
    assert len(merge([full, other])) == 2
