"""Best-effort Teams notification. Never print the webhook or response body."""
import json
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def send(path, event, digest, detail):
    try:
        url = Path(path).read_text().strip()
        if urlsplit(url).scheme != 'https' or not urlsplit(url).hostname:
            return False
        color = 'Good' if event in ('DEPLOYED', 'ROLLBACK_OK') else 'Attention'
        card = {'type': 'message', 'attachments': [{
            'contentType': 'application/vnd.microsoft.card.adaptive', 'contentUrl': None,
            'content': {'$schema': 'http://adaptivecards.io/schemas/adaptive-card.json',
                        'type': 'AdaptiveCard', 'version': '1.2', 'body': [
                            {'type': 'TextBlock', 'text': 'Bremen | Deployment Service', 'weight': 'Bolder', 'size': 'Large'},
                            {'type': 'TextBlock', 'text': event, 'color': color, 'wrap': True},
                            {'type': 'FactSet', 'facts': [{'title': 'Digest', 'value': digest}, {'title': 'Detail', 'value': detail}]}]}}]}
        request = Request(url, data=json.dumps(card).encode(), headers={'Content-Type': 'application/json'})
        with build_opener(NoRedirect()).open(request, timeout=15) as response:
            return 200 <= response.status < 300
    except Exception:  # noqa: BLE001 -- best-effort notification must not disrupt deployment
        return False
