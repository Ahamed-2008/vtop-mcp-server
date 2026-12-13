"""Prevent login credentials from being reintroduced into tracked captures."""
import json
import re
from pathlib import Path

import pytest


@pytest.mark.parametrize('path', sorted((Path(__file__).resolve().parents[1] / 'captures').glob('*/raw_exchanges.json')), ids=lambda p: p.parent.name)
def test_captured_login_credentials_are_redacted(path):
    for entry in json.loads(path.read_text()):
        request = entry.get('request', {})
        if request.get('method') != 'POST' or request.get('path') != '/vtop/login':
            continue
        body = request.get('body')
        if not isinstance(body, dict):
            continue
        for field in ('username', 'password'):
            value = body.get(field)
            if value and not re.search(r'redacted|masked|sanitized', str(value), re.I):
                # Deliberately omit the credential from failure output.
                pytest.fail(f'Unredacted {field} in {path.parent.name}')
