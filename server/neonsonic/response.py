"""Subsonic responses: one data tree serialized as JSON, JSONP, or XML."""

import json
import re
from xml.etree import ElementTree

from starlette.responses import Response

API_VERSION = "1.16.1"
XML_NAMESPACE = "http://subsonic.org/restapi"
CALLBACK = re.compile(r"[A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*)*")
# Characters XML 1.0 cannot represent, even escaped.
INVALID_XML = re.compile("[^\t\n\r\x20-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]")


class ApiError(Exception):
    GENERIC = 0
    MISSING_PARAMETER = 10
    CLIENT_TOO_OLD = 20
    SERVER_TOO_OLD = 30
    WRONG_CREDENTIALS = 40
    NOT_AUTHORIZED = 50
    NOT_FOUND = 70

    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def ok(payload: dict, params: dict) -> Response:
    return _render({"status": "ok", "version": API_VERSION, **payload}, params)


def failed(error: ApiError, params: dict) -> Response:
    details = {"code": error.code, "message": error.message}
    return _render({"status": "failed", "version": API_VERSION, "error": details}, params)


def _render(body: dict, params: dict) -> Response:
    """In the tree, scalars become XML attributes and None is left out.

    Dictionaries become child elements and lists become repeated elements.
    """
    wanted = params.get("f", "xml")
    callback = params.get("callback", "")
    if wanted == "json" or (wanted == "jsonp" and CALLBACK.fullmatch(callback)):
        text = json.dumps({"subsonic-response": _without_none(body)}, ensure_ascii=False)
        # Lone surrogates cannot be encoded as UTF-8.
        data = text.encode("utf-8", "replace")
        if wanted == "json":
            return Response(data, media_type="application/json")
        return Response(callback.encode() + b"(" + data + b");",
                        media_type="application/javascript")
    root = ElementTree.Element("subsonic-response", xmlns=XML_NAMESPACE)
    _fill(root, body)
    data = ElementTree.tostring(root, encoding="utf-8", xml_declaration=True)
    return Response(data, media_type="text/xml")


def _without_none(value):
    if isinstance(value, dict):
        return {key: _without_none(item) for key, item in value.items() if item is not None}
    if isinstance(value, list):
        return [_without_none(item) for item in value]
    return value


def _fill(element: ElementTree.Element, values: dict) -> None:
    for key, value in values.items():
        if value is None:
            continue
        for item in value if isinstance(value, list) else [value]:
            if isinstance(item, dict):
                _fill(ElementTree.SubElement(element, key), item)
            elif isinstance(value, list):
                ElementTree.SubElement(element, key).text = _text(item)
            elif key == "value":
                element.text = _text(item)
            else:
                element.set(key, _text(item))


def _text(value) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    return INVALID_XML.sub("\ufffd", str(value))
