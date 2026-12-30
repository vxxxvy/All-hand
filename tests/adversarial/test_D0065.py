"""D-0065: the positive secret-scan test draws a random fake AWS key id and expects gitleaks to report it. gitleaks
ignores a match whose Shannon entropy is under 3.0 (aws-access-token), and about 1 random key in 4500 is (11 of 50 000
measured with gitleaks 8.30.1, e.g. AKIAAWWBVSSSSSSAQMBE), so CI's `test` job failed at random (run 52674253559 on
db0ffd12: «{'github-pat'}», the AWS key missing). The fake must always be above the threshold."""
import math

from tests import test_secret_scan as t


def _h(s):
    return -sum(s.count(c) / len(s) * math.log2(s.count(c) / len(s)) for c in set(s))


def test_the_fake_aws_key_is_always_above_the_gitleaks_entropy_threshold(monkeypatch):
    draws = iter("AWWBVSSSSSSAQMBE" + "QWERTYUIOPASDFGH")  # the first 16 draws give a key gitleaks 8.30.1 missed
    monkeypatch.setattr(t.secrets, "choice", lambda alphabet: next(draws))
    key = t._fake_aws_key_id()
    assert _h(key) >= 3.0, key
