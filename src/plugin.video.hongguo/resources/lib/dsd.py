# SPDX-License-Identifier: GPL-3.0-only
"""帝果 (dsd) HTML parsing helpers, ported from provider_dsd_*.go.

Kept in its own module because the MacCMS route parsing, the card/cover
extraction and the aaencode decoder are each substantial and are easier to
test in isolation than inline in sources.py.
"""
import base64
import html as html_module
import json
import re
from html.parser import HTMLParser
from urllib.parse import unquote, urljoin, urlsplit, urlunsplit

# provider_dsd_catalog.go:22 / provider_dsd_playback.go:19-23
BACKGROUND_URL = re.compile(r'url\(\s*["\']?([^"\')]+)', re.I)
PLAYER_ASSIGNMENT = re.compile(r'\bplayer_[a-zA-Z0-9_]+\s*=\s*')
VIDEO_DIRECTORY = re.compile(r'^/video[0-9]*/')
POSTER_FILENAME = re.compile(r'/1\.(?:jpg|jpeg|png|webp)$', re.I)
SCRIPT_BLOCK = re.compile(r'<script\b[^>]*>(.*?)</script>', re.S | re.I)
VPATH_ASSIGNMENT = re.compile(r"""\bvar\s+vPath\s*=\s*["']([^"']+)["']""")
NUMERIC_ID = re.compile(r'^[1-9][0-9]{0,17}$')
MAX_INT = 1000000


class _Node(object):
    """A tiny DOM node: tag, attributes, children (nodes and text)."""

    __slots__ = ('tag', 'attrs', 'children', 'parent')

    def __init__(self, tag, attrs, parent=None):
        self.tag = tag
        self.attrs = dict(attrs)
        self.children = []
        self.parent = parent

    def walk(self):
        yield self
        for child in self.children:
            if isinstance(child, _Node):
                yield from child.walk()

    def text(self):
        return ' '.join(''.join(
            child.text() if isinstance(child, _Node) else child
            for child in self.children).split())

    def find_all(self, predicate):
        return [node for node in self.walk() if node is not self and predicate(node)]

    def first(self, predicate):
        return next((node for node in self.walk() if node is not self and predicate(node)), None)

    def classes(self):
        return set((self.attrs.get('class') or '').split())

    def has_class(self, name):
        return name in self.classes()


class _DOMParser(HTMLParser):
    """Builds a node tree; tolerant of unclosed tags the way a browser is."""

    VOID = {'area', 'base', 'br', 'col', 'embed', 'hr', 'img', 'input',
            'link', 'meta', 'param', 'source', 'track', 'wbr'}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root = _Node('#root', [])
        self.stack = [self.root]

    def handle_starttag(self, tag, attrs):
        node = _Node(tag, attrs, self.stack[-1])
        self.stack[-1].children.append(node)
        if tag not in self.VOID:
            self.stack.append(node)

    def handle_startendtag(self, tag, attrs):
        node = _Node(tag, attrs, self.stack[-1])
        self.stack[-1].children.append(node)

    def handle_endtag(self, tag):
        for index in range(len(self.stack) - 1, 0, -1):
            if self.stack[index].tag == tag:
                del self.stack[index:]
                return

    def handle_data(self, data):
        self.stack[-1].children.append(data)


def parse_dom(body):
    parser = _DOMParser()
    try:
        parser.feed(body)
    except (ValueError, AssertionError):
        pass
    return parser.root


# ---------------------------------------------------------------------------
# URL / route handling
# ---------------------------------------------------------------------------

def _origin(value):
    try:
        parsed = urlsplit(value)
    except ValueError:
        return ''
    if not parsed.scheme or not parsed.hostname or parsed.username is not None:
        return ''
    return '{}://{}'.format(parsed.scheme, parsed.netloc)


def resolve_url(page_url, reference):
    """Resolve ``reference`` against ``page_url`` and reject a cross-origin hop."""
    reference = (reference or '').strip()
    if not reference:
        return ''
    absolute = urljoin(page_url, reference)
    parsed = urlsplit(absolute)
    if parsed.scheme not in ('http', 'https') or not parsed.hostname:
        return ''
    if parsed.username is not None or parsed.password is not None:
        return ''
    if _origin(page_url) and _origin(absolute) != _origin(page_url):
        return ''
    return absolute


def route_parameters(page_url, reference):
    """Port of dsdRouteParameters: (action, params) for a MacCMS link.

    Accepts /index.php/vod/<action>/<k>/<v>/... and rejects anything whose
    origin differs from the page it was found on.
    """
    absolute = resolve_url(page_url, reference)
    if not absolute:
        return '', {}
    parsed = urlsplit(absolute)
    path = parsed.path
    if path.startswith('/index.php'):
        path = path[len('/index.php'):]
    if path.endswith('.html'):
        path = path[:-len('.html')]
    parts = [part for part in path.split('/') if part]
    if len(parts) < 2 or len(parts) % 2 != 0 or parts[0] != 'vod':
        return '', {}
    if parts[1] not in ('type', 'show', 'search', 'play', 'detail'):
        return '', {}
    params = {}
    index = 2
    while index + 1 < len(parts):
        params.setdefault(parts[index], parts[index + 1])
        index += 2
    for key, values in _query_pairs(parsed.query):
        if key not in params and len(values) == 1:
            params[key] = values[0]
    return parts[1], params


def _query_pairs(query):
    pairs = []
    for chunk in (query or '').split('&'):
        if not chunk:
            continue
        key, _, value = chunk.partition('=')
        pairs.append((unquote(key), [unquote(value)]))
    return pairs


def numeric_id(value):
    return bool(NUMERIC_ID.fullmatch((value or '').strip()))


def positive_int(value, maximum=MAX_INT):
    text = str(value).strip()
    if not text.isdigit():
        return 0
    number = int(text)
    return number if 1 <= number <= maximum else 0


# ---------------------------------------------------------------------------
# cover extraction
# ---------------------------------------------------------------------------

def card_cover(card, page_url):
    """Port of dsdCardCover: data-src/data-original, then CSS background, then src."""
    if card is None:
        return ''
    for image in card.find_all(lambda node: node.tag == 'img'):
        for attr in ('data-src', 'data-original'):
            value = cover_address(image.attrs.get(attr), page_url)
            if value:
                return value
    targets = [card] + card.find_all(
        lambda node: bool(node.classes() & {'img-bg', 'surface-img', 'openVip', 'video-before-ad'}))
    for node in targets:
        match = BACKGROUND_URL.search(node.attrs.get('style') or '')
        if match:
            value = cover_address(match.group(1).strip(), page_url)
            if value:
                return value
    for image in card.find_all(lambda node: node.tag == 'img'):
        source = (image.attrs.get('src') or '').strip()
        if source.startswith('/video') or '/upload' in source:
            value = cover_address(source, page_url)
            if value:
                return value
    return ''


def cover_address(value, page_url):
    """Port of providerCoverAddress: accept an absolute or resolvable URL only."""
    if not isinstance(value, str):
        return ''
    value = value.strip()
    if not value:
        return ''
    absolute = resolve_url(page_url, value)
    if not absolute:
        return ''
    parsed = urlsplit(absolute)
    if parsed.scheme not in ('http', 'https') or not parsed.hostname:
        return ''
    if parsed.username is not None or parsed.password is not None:
        return ''
    return absolute


def media_address(page_url, address):
    """Port of resolveProviderURL: unescape, fix protocol-relative, force https."""
    text = html_module.unescape(str(address or '')).strip()
    if not text:
        return ''
    text = text.replace('\\/', '/')
    if text.startswith('//'):
        text = 'https:' + text
    if text.lower().startswith('http://'):
        text = 'https://' + text[len('http://'):]
    if text.lower().startswith('https://'):
        parsed = urlsplit(text)
        if not parsed.hostname or parsed.username is not None:
            return ''
        return text
    absolute = urljoin(page_url, text)
    if absolute.lower().startswith('http://'):
        absolute = 'https://' + absolute[len('http://'):]
    parsed = urlsplit(absolute)
    if parsed.scheme != 'https' or not parsed.hostname or parsed.username is not None:
        return ''
    return absolute


def is_media_url(value):
    try:
        parsed = urlsplit(value)
    except ValueError:
        return False
    if parsed.scheme not in ('http', 'https') or not parsed.hostname:
        return False
    if parsed.username is not None or parsed.password is not None:
        return False
    return parsed.path.lower().endswith(('.m3u8', '.mp4'))


def decode_issued_address(address, encrypt):
    """Port of dsdIssuedMedia's encrypt handling."""
    mode = str(encrypt if encrypt is not None else '').strip()
    if mode in ('', '0'):
        return address
    if mode == '1':
        return unquote(address)
    if mode == '2':
        raw = None
        for decoder in (base64.b64decode, base64.b64decode):
            try:
                raw = decoder(address)
                break
            except Exception:  # noqa: BLE001
                continue
        if raw is None:
            try:
                padded = address + '=' * (-len(address) % 4)
                raw = base64.b64decode(padded)
            except Exception as exc:  # noqa: BLE001
                raise ValueError('帝果播放地址编码无效') from exc
        return unquote(raw.decode('utf-8', 'replace'))
    raise ValueError('帝果播放地址编码已变化')


def poster_stream(cover, page_url):
    """Port of dsdMediaFromPagePath: poster /video*/.../1.jpg -> /1000k/index.m3u8."""
    if not cover:
        return ''
    parsed = urlsplit(cover)
    if not parsed.hostname or parsed.username is not None:
        return ''
    if _origin(cover) != _origin(page_url):
        return ''
    if not VIDEO_DIRECTORY.match(parsed.path):
        return ''
    if not POSTER_FILENAME.search(parsed.path):
        return ''
    directory = parsed.path.rsplit('/', 1)[0]
    rewritten = urlunsplit((parsed.scheme, parsed.netloc,
                            directory + '/1000k/index.m3u8', '', ''))
    return rewritten


# ---------------------------------------------------------------------------
# aaencode decoder (port of decodeDSDAaencode)
# ---------------------------------------------------------------------------

_AA_MARKER = "(ﾟДﾟ) ['_'] ( (ﾟДﾟ) ['_']"
_AA_TAIL = "+ (ﾟДﾟ)[ﾟoﾟ]"
_AA_TOKEN = "(ﾟДﾟ)[ﾟεﾟ]+"
_AA_REPLACEMENTS = (("(c^_^o)", "0"), ("(ﾟΘﾟ)", "1"),
                    ("(o^_^o)", "3"), ("(ﾟｰﾟ)", "4"))
_AA_EXPR_CHARS = set("0123456789()+-*/% \t\r\n")


def _split_top_level(token):
    """Split on '+' at parenthesis depth 0."""
    parts, depth, current = [], 0, []
    for char in token:
        if char == '(':
            depth += 1
        elif char == ')':
            depth = max(0, depth - 1)
        elif char == '+' and depth == 0:
            parts.append(''.join(current))
            current = []
            continue
        current.append(char)
    parts.append(''.join(current))
    return parts


class _Expression(object):
    """Recursive-descent integer arithmetic, matching dsdEvaluateDigitExpression."""

    def __init__(self, text):
        self.text = text
        self.pos = 0
        self.depth = 0

    def parse(self):
        if len(self.text) > 4096:
            return None
        if any(char not in _AA_EXPR_CHARS for char in self.text):
            return None
        try:
            value = self._expression()
        except (ValueError, ZeroDivisionError):
            return None
        self._skip()
        if self.pos != len(self.text):
            return None
        return value

    def _skip(self):
        while self.pos < len(self.text) and self.text[self.pos] in ' \t\r\n':
            self.pos += 1

    def _expression(self):
        value = self._term()
        while True:
            self._skip()
            if self.pos >= len(self.text):
                return value
            char = self.text[self.pos]
            if char == '+':
                self.pos += 1
                value += self._term()
            elif char == '-':
                self.pos += 1
                value -= self._term()
            else:
                return value

    def _term(self):
        value = self._factor()
        while True:
            self._skip()
            if self.pos >= len(self.text):
                return value
            char = self.text[self.pos]
            if char == '*':
                self.pos += 1
                value *= self._factor()
            elif char == '/':
                self.pos += 1
                divisor = self._factor()
                if divisor == 0 or value % divisor != 0:
                    raise ValueError('inexact division')
                value //= divisor
            elif char == '%':
                self.pos += 1
                divisor = self._factor()
                if divisor == 0:
                    raise ValueError('modulo zero')
                value %= divisor
            else:
                return value

    def _factor(self):
        self._skip()
        sign = 1
        while self.pos < len(self.text) and self.text[self.pos] in '+-':
            if self.text[self.pos] == '-':
                sign = -sign
            self.pos += 1
            self._skip()
        value = self._primary()
        return sign * value

    def _primary(self):
        self._skip()
        if self.pos >= len(self.text):
            raise ValueError('unexpected end')
        if self.text[self.pos] == '(':
            self.depth += 1
            if self.depth > 32:
                raise ValueError('too deep')
            self.pos += 1
            value = self._expression()
            self._skip()
            if self.pos >= len(self.text) or self.text[self.pos] != ')':
                raise ValueError('missing )')
            self.pos += 1
            self.depth -= 1
            return value
        start = self.pos
        while self.pos < len(self.text) and self.text[self.pos].isdigit():
            self.pos += 1
        if start == self.pos:
            raise ValueError('expected digit')
        return int(self.text[start:self.pos])


def aa_digit(part):
    """Port of dsdAaDigit: one arithmetic group to its digit string."""
    part = part.strip()
    if not part:
        return ''
    if '(oﾟｰﾟo)' in part:
        return 'u'
    if '(ﾟДﾟ).ﾟΘﾟﾉ' in part:
        return 'b'
    for old, new in _AA_REPLACEMENTS:
        part = part.replace(old, new)
    value = _Expression(part).parse()
    if value is None:
        return ''
    return str(value)


def decode_aaencode(raw):
    """Port of decodeDSDAaencode: the vplayer script back to its plain text."""
    if len(raw) > 1 << 20:
        return ''
    start = raw.find(_AA_MARKER)
    if start < 0:
        return ''
    body = raw[start:]
    end = body.rfind(_AA_TAIL)
    if end < 0:
        return ''
    tokens = body[:end].split(_AA_TOKEN)
    decoded = []
    size = 0
    for token in tokens[1:]:
        digits = []
        for part in _split_top_level(token):
            digits.append(aa_digit(part))
        value = ''.join(digits)
        if value.startswith('u') and len(value) == 5:
            try:
                decoded.append(chr(int(value[1:], 16)))
            except ValueError:
                return ''
        elif value and all(char in '01234567' for char in value):
            try:
                decoded.append(chr(int(value, 8)))
            except ValueError:
                return ''
        size += 1
        if size > 64 << 10:
            return ''
    return ''.join(decoded)


def signed_path_from_vplayer(body):
    """Find the first script containing (ﾟДﾟ) whose decoded text has vPath."""
    for match in SCRIPT_BLOCK.finditer(body or ''):
        script = match.group(1)
        if '(ﾟДﾟ)' not in script:
            continue
        decoded = decode_aaencode(script)
        if not decoded:
            continue
        found = VPATH_ASSIGNMENT.search(decoded)
        if found:
            return found.group(1).strip()
    return ''


def vplayer_media_path(address):
    """Port of dsdVplayerMediaPath: path+query only, origin dropped."""
    parsed = urlsplit(address)
    if parsed.scheme and parsed.hostname:
        path = parsed.path or '/'
        return path + (('?' + parsed.query) if parsed.query else '')
    return address


def parse_player(body):
    """Port of parseDSDPlayer: the first player_xxx = {...} with id and url.

    Returns (player, found).  ``found`` distinguishes "no assignment at all"
    from "an assignment that did not decode", which the caller treats as a
    hard error.
    """
    found_any = False
    for match in SCRIPT_BLOCK.finditer(body or ''):
        script = match.group(1)
        if not script.strip():
            continue
        for assignment in list(PLAYER_ASSIGNMENT.finditer(script))[:8]:
            found_any = True
            tail = script[assignment.end():]
            value, _ = _raw_json(tail)
            if value is None:
                return None, True, '帝果播放器参数格式无效'
            if isinstance(value, dict) and value.get('id') is not None \
                    and value.get('url') is not None:
                return value, True, ''
    return None, found_any, ''


def _raw_json(text):
    """Decode the first JSON value in ``text``; (value, consumed)."""
    decoder = json.JSONDecoder()
    stripped = text.lstrip()
    offset = len(text) - len(stripped)
    try:
        value, end = decoder.raw_decode(stripped)
    except ValueError:
        return None, 0
    return value, offset + end
