import pytest

from tobbyinbox import web_access


@pytest.fixture(autouse=True)
def forget_wrong_guesses():
    """Tests share one address, so the wrong guesses of one must not delay the next."""
    yield
    web_access.page_guesses.clear()
    web_access.script_guesses.clear()
