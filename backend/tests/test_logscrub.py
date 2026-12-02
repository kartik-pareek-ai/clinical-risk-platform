import logging

from app.security.logscrub import PhiScrubFilter, scrub


def test_scrubs_ssn_email_phone():
    out = scrub("patient ssn 123-45-6789 email a@b.com phone 555-123-4567")
    assert "123-45-6789" not in out
    assert "a@b.com" not in out
    assert "555-123-4567" not in out
    assert "[REDACTED" in out


def test_scrubs_bearer_and_jwt():
    out = scrub("Authorization: Bearer abcdef1234567890")
    assert "abcdef1234567890" not in out
    out2 = scrub("token eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U")
    assert "eyJhbGciOiJIUzI1NiJ9" not in out2


def test_scrubs_secret_keyvalues():
    out = scrub('password="supersecret123" api_key: abcdef12345')
    assert "supersecret123" not in out
    assert "abcdef12345" not in out


def test_filter_on_log_record():
    f = PhiScrubFilter()
    record = logging.LogRecord("t", logging.INFO, __file__, 1,
                               "ssn %s", ("123-45-6789",), None)
    assert f.filter(record)
    assert "123-45-6789" not in str(record.msg) + str(record.args)


def test_clean_text_unchanged():
    assert scrub("score=0.87 band=high") == "score=0.87 band=high"
