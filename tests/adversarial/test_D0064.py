"""D-0064: extract_code took any 4-8 digits within reach of a code keyword, and the Latin keywords matched inside
other words: "pin" in "shipping"/"shopping", "code" in "barcode". A sign-up mail of a shop ("Free shipping on orders
over 5000") yielded 5000 instead of the real code, though the docstring promises that numbers elsewhere in the mail
are not a code. The wrong code is the one AGOS offers for the challenge, and the mail is then spent."""
import pytest

from app import mail_otp


@pytest.mark.parametrize("text", [
    "Free shipping on orders over 5000 SAR\nYour verification code is 482913",
    "Welcome! Scan the barcode 77881234 at the counter.\nYour code: 482913",
    "Happy shopping 2026!\n482913 is your login code",
    "Spinning up your account (step 1234 of 9999)\nOTP: 482913",
])
def test_digits_after_a_keyword_inside_another_word_are_not_the_code(text):
    assert mail_otp.extract_code(text) == "482913"


@pytest.mark.parametrize("text,want", [
    ("Your verification code is 482913", "482913"), ("PIN: 7342", "7342"), ("Your codes: 551204", "551204"),
    ("482913 هو رمز التحقق", "482913"), ("<p>Your <b>OTP</b> is <span>551204</span></p>", "551204"),
    ("Shipping 4599 to you soon", None),
])
def test_real_keywords_still_work(text, want):
    assert mail_otp.extract_code(text) == want
