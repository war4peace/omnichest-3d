"""What a redirect left for the page it names
(omnichest3d/webui/notices.py), read without taking it: the tests' way to
ask what a press said, now that it is no longer in the address."""

from __future__ import annotations

from omnichest3d.webui import notices


def said_by(response) -> dict[str, str]:
    """`response` a 303 from a test client asked not to follow it: what
    its page will say when it is loaded, or {} when nothing."""
    token = response.cookies.get(notices.COOKIE)
    if not token:
        return {}
    left = notices._WAITING._said.get(token)
    return {} if left is None else dict(left[2])


def visit(client, url: str, **said: object):
    """GET `url` as the page a redirect saying `said` lands on: what a
    test used to write as `url?busy=...`."""
    path = url.split("?", 1)[0].split("#", 1)[0]
    token = notices._WAITING.leave(path, {key: str(value) for key, value in said.items()})
    client.cookies.set(notices.COOKIE, token, path=path)
    return client.get(url)
