"""The organization's OpenID Connect provider: discovery, its keys, the code exchange, and the ID token checks.

Needs the server extra: it uses pyjwt[crypto] (docs/sso-plan.md, S2a).

The server is the provider's confidential client, with the client ID and
secret the organization registered. Nothing here belongs to anyone else.

Checks, as the plan lists them under "At every sign-in":

- discovery: the document's issuer equals the configured issuer exactly;
- the ID token: RS256 or ES256 only, against the provider's JWKS (cached,
  fetched again once for an unknown kid, at most once a minute); iss
  exactly; the client ID in aud; azp equal to the client ID whenever it is
  there, and required when aud names more than one client; exp, and iat not
  in the future, within LEEWAY; and the nonce.

members.admit applies the rest: email_verified, the domain, membership, the
person name and the role.

Okta zero-touch (S5): verify_id_jag checks an ID-JAG, an assertion the same
provider signed for a client to trade at the token endpoint, against the
same keys: typ oauth-id-jag+jwt (or with application/ in front); iss; a
sub; aud equal to this server's issuer alone; resource, when there is one,
naming its /mcp; client_id equal to the client that presents it; exp, and no more than ID_JAG_MAX_SECONDS ahead; iat; and
a jti, whose single use the token endpoint enforces.
"""

import base64
import hmac
import json
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

import jwt

from agent_memory_server.settings import url_problems

ALGORITHMS = ("RS256", "ES256")
KEY_TYPES = {"RS256": "RSA", "ES256": "EC"}
LEEWAY = 120
# An unknown kid fetches the JWKS again at most this often, so a stream of
# made-up kids can't make the server hammer the provider.
REFETCH_EVERY = 60
# Discovery is fetched again after a day, so a provider that moves an
# endpoint is followed without a restart.
CONFIGURATION_TTL = 86400
TIMEOUT = 10
MAX_BYTES = 1 << 20
REQUIRED_CLAIMS = ("iss", "aud", "sub", "exp", "iat")
ID_JAG_TYPE = "oauth-id-jag+jwt"
ID_JAG_CLAIMS = ("iss", "aud", "sub", "exp", "iat", "jti", "client_id")
# An ID-JAG is for an exchange right away: one that lasts longer is refused.
ID_JAG_MAX_SECONDS = 600
MAX_JTI = 255


class ProviderError(Exception):
    """The provider can't be reached or answered something unusable. Not the person's fault."""


class InvalidToken(Exception):
    """An ID token that fails a check. reason is a short code for the audit log."""

    def __init__(self, reason, message, clock_note=""):
        super().__init__(message)
        self.reason = reason
        # For the log, on a token refused for its times alone: how far the
        # server's clock is from the token's iat, which points at clock skew.
        self.clock_note = clock_note


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Refuse redirects: urllib would send the Authorization header (the client secret) on to wherever one points."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def fetch_json(url, data=None, headers=None):
    """GET url, or POST data (bytes), and parse the JSON answer. A redirect is an error. Raises ProviderError."""
    request = urllib.request.Request(url, data=data, headers={"Accept": "application/json", **(headers or {})})
    try:
        with _OPENER.open(request, timeout=TIMEOUT) as response:
            body = response.read(MAX_BYTES + 1)
    except urllib.error.HTTPError as error:
        try:
            detail = error.read(2048).decode("utf-8", "replace").strip()
        except OSError:
            detail = "(the connection closed before the body)"
        raise ProviderError(f"{url} answered {error.code}: {detail[:300]}") from None
    except (urllib.error.URLError, OSError) as error:
        raise ProviderError(f"could not reach {url}: {getattr(error, 'reason', error)}") from None
    if len(body) > MAX_BYTES:
        raise ProviderError(f"{url} answered more than {MAX_BYTES} bytes")
    try:
        return json.loads(body)
    except ValueError:
        raise ProviderError(f"{url} did not answer JSON") from None


def _number(claims, name, what="the ID token"):
    value = claims.get(name)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise InvalidToken("claims", f"{what}'s {name} is not a number")
    return value


class Provider:
    """One provider, as AGENT_MEMORY_OIDC_ISSUER and AGENT_MEMORY_OIDC_CLIENT_ID name it.

    fetch and clock are for tests: fetch(url, data=None, headers=None)
    returns parsed JSON or raises ProviderError; clock() returns Unix seconds.
    """

    def __init__(self, issuer, client_id, fetch=fetch_json, clock=time.time):
        self.issuer = issuer
        self.client_id = client_id
        self._fetch = fetch
        self._clock = clock
        self._lock = threading.RLock()
        self._configuration = None
        self._configuration_at = None
        self._keys = {}
        self._keys_at = None

    def configuration(self):
        """The discovery document, checked, cached for a day."""
        with self._lock:
            fresh = self._configuration_at is not None and self._clock() - self._configuration_at < CONFIGURATION_TTL
            if not fresh:
                url = self.issuer.rstrip("/") + "/.well-known/openid-configuration"
                document = self._fetch(url)
                self._configuration = self._checked(document)
                self._configuration_at = self._clock()
                self._keys_at = None
            return self._configuration

    def _checked(self, document):
        if not isinstance(document, dict):
            raise ProviderError("the provider's discovery document is not a JSON object")
        if document.get("issuer") != self.issuer:
            raise ProviderError(
                f"the provider's discovery document names the issuer {document.get('issuer')!r}, "
                f"not {self.issuer!r}; AGENT_MEMORY_OIDC_ISSUER must match it exactly"
            )
        for name in ("authorization_endpoint", "token_endpoint", "jwks_uri"):
            value = document.get(name)
            if not isinstance(value, str):
                raise ProviderError(f"the provider's discovery document has no {name}")
            problems = url_problems(name, value, path_ok=True)
            if problems:
                raise ProviderError(f"the provider's discovery document: {problems[0]}")
        return document

    def _load_keys(self):
        jwks = self._fetch(self.configuration()["jwks_uri"])
        found = {}
        for data in jwks.get("keys", []) if isinstance(jwks, dict) else []:
            if not isinstance(data, dict) or data.get("kty") not in ("RSA", "EC"):
                continue
            if data.get("use", "sig") != "sig" or data.get("alg", "RS256" if data["kty"] == "RSA" else "ES256") not in ALGORITHMS:
                continue
            try:
                found[data.get("kid")] = (data["kty"], data.get("alg"), jwt.PyJWK(data))
            except (jwt.PyJWTError, KeyError, ValueError, TypeError):
                continue
        self._keys = found
        self._keys_at = self._clock()

    def _key(self, kid):
        with self._lock:
            if self._keys_at is None:
                self._load_keys()
            if kid not in self._keys and self._clock() - self._keys_at >= REFETCH_EVERY:
                self._load_keys()
            if kid in self._keys:
                return self._keys[kid]
            if kid is None and len(self._keys) == 1:
                return next(iter(self._keys.values()))
        raise InvalidToken("kid", f"the provider has no signing key {kid!r}")

    def _verified(self, token, audience, required, what, aud_words):
        """The claims of a JWT this provider signed, for audience: the signature, alg, iss, aud and times.

        what names the token in messages ("the ID token", "the assertion").
        """
        if not isinstance(token, str) or not token:
            raise InvalidToken("missing", f"{what} wasn't sent")
        try:
            header = jwt.get_unverified_header(token)
        except jwt.PyJWTError:
            raise InvalidToken("malformed", f"{what} is not a JWT") from None
        algorithm = header.get("alg")
        if algorithm not in ALGORITHMS:
            raise InvalidToken("alg", f"{what} is signed with {algorithm!r}; only RS256 and ES256 are accepted")
        key_type, key_algorithm, key = self._key(header.get("kid"))
        if KEY_TYPES[algorithm] != key_type or key_algorithm not in (None, algorithm):
            raise InvalidToken("alg", f"{what}'s {algorithm} doesn't match its key")
        try:
            claims = jwt.decode(
                token,
                key.key,
                algorithms=[algorithm],
                audience=audience,
                issuer=self.issuer,
                options={
                    "require": list(required),
                    "verify_exp": False,
                    "verify_iat": False,
                    "verify_nbf": False,
                },
            )
        except jwt.InvalidSignatureError:
            raise InvalidToken("signature", f"{what}'s signature doesn't verify") from None
        except jwt.InvalidAudienceError:
            raise InvalidToken("aud", f"{what} is for {aud_words} (aud)") from None
        except jwt.InvalidIssuerError:
            raise InvalidToken("iss", f"{what} is from another issuer (iss)") from None
        except jwt.MissingRequiredClaimError as error:
            raise InvalidToken("claims", f"{what} has no {error.claim}") from None
        except jwt.PyJWTError as error:
            raise InvalidToken("invalid", f"{what} can't be used: {error}") from None
        now = self._clock()
        note = f" (the server's clock reads {now - _number(claims, 'iat', what):+.0f} s from the token's iat)"
        if now > _number(claims, "exp", what) + LEEWAY:
            raise InvalidToken("expired", f"{what} has expired", note)
        if _number(claims, "iat", what) > now + LEEWAY:
            raise InvalidToken("iat", f"{what} was issued in the future; check the server's clock", note)
        if "nbf" in claims and _number(claims, "nbf", what) > now + LEEWAY:
            raise InvalidToken("nbf", f"{what} is not valid yet", note)
        return header, claims

    def verify_id_token(self, token, nonce):
        """The ID token's claims, after every check. Raises InvalidToken, or ProviderError."""
        if not isinstance(token, str) or not token:
            raise InvalidToken("missing", "the provider sent no ID token")
        _, claims = self._verified(token, self.client_id, REQUIRED_CLAIMS, "the ID token", "another client")
        audiences = [claims["aud"]] if isinstance(claims["aud"], str) else list(claims["aud"])
        azp = claims.get("azp")
        if azp is not None and azp != self.client_id:
            raise InvalidToken("azp", "the ID token was issued to another client (azp)")
        if len(audiences) > 1 and azp is None:
            raise InvalidToken("azp", "the ID token names several audiences and no azp")
        sent = claims.get("nonce")
        if (
            not isinstance(nonce, str)
            or not nonce
            or not isinstance(sent, str)
            or not hmac.compare_digest(sent.encode("utf-8"), nonce.encode("utf-8"))
        ):
            raise InvalidToken("nonce", "the ID token's nonce doesn't match this sign-in")
        return claims

    def verify_id_jag(self, token, audience, resource, client_id):
        """An ID-JAG's claims, after every check but the jti's single use. Raises InvalidToken, or ProviderError.

        audience is this server's issuer, resource its /mcp, and client_id the
        client that presented the assertion and authenticated.
        """
        what = "the assertion"
        if not isinstance(token, str) or not token:
            raise InvalidToken("missing", "no assertion was sent")
        try:
            typ = jwt.get_unverified_header(token).get("typ")
        except jwt.PyJWTError:
            raise InvalidToken("malformed", f"{what} is not a JWT") from None
        # RFC 7515 4.1.9: a typ without a slash is short for application/ and it.
        if not isinstance(typ, str) or typ.lower() not in (ID_JAG_TYPE, "application/" + ID_JAG_TYPE):
            raise InvalidToken("typ", f"{what}'s typ is {typ!r}, not {ID_JAG_TYPE}")
        _, claims = self._verified(token, audience, ID_JAG_CLAIMS, what, "another server")
        if claims["aud"] != audience and claims["aud"] != [audience]:
            raise InvalidToken("aud", f"{what} names other audiences beside this server (aud)")
        if not isinstance(claims["sub"], str) or not claims["sub"]:
            raise InvalidToken("sub", f"{what} has no sub")
        if claims["client_id"] != client_id:
            raise InvalidToken("client_id", f"{what} was issued to another client (client_id)")
        # Optional in the draft, one or a list; the token is for /mcp either way.
        named = claims.get("resource", resource)
        named = named if isinstance(named, list) else [named]
        if not any(isinstance(item, str) and item.rstrip("/") == resource.rstrip("/") for item in named):
            raise InvalidToken("resource", f"{what} is for another resource; this server's is {resource}")
        if _number(claims, "exp", what) > self._clock() + ID_JAG_MAX_SECONDS + LEEWAY:
            raise InvalidToken("exp", f"{what} lasts longer than {ID_JAG_MAX_SECONDS // 60} minutes")
        jti = claims["jti"]
        if not isinstance(jti, str) or not jti or len(jti) > MAX_JTI:
            raise InvalidToken("jti", f"{what}'s jti must be text of at most {MAX_JTI} characters")
        scope = claims.get("scope")
        if scope is not None and not isinstance(scope, str):
            raise InvalidToken("scope", f"{what}'s scope isn't text")
        return claims

    def exchange_code(self, code, redirect_uri, verifier, client_secret):
        """Trade an authorization code for the provider's tokens. Returns the token response.

        The client authenticates with client_secret_basic, or client_secret_post
        when the provider lists only that.
        """
        configuration = self.configuration()
        fields = {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": redirect_uri,
            "code_verifier": verifier,
        }
        headers = {"Content-Type": "application/x-www-form-urlencoded"}
        methods = configuration.get("token_endpoint_auth_methods_supported") or ["client_secret_basic"]
        if "client_secret_basic" in methods or "client_secret_post" not in methods:
            pair = f"{urllib.parse.quote(self.client_id, safe='')}:{urllib.parse.quote(client_secret, safe='')}"
            headers["Authorization"] = "Basic " + base64.b64encode(pair.encode("utf-8")).decode("ascii")
        else:
            fields.update(client_id=self.client_id, client_secret=client_secret)
        answer = self._fetch(
            configuration["token_endpoint"], data=urllib.parse.urlencode(fields).encode("ascii"), headers=headers
        )
        if not isinstance(answer, dict) or not isinstance(answer.get("id_token"), str):
            raise ProviderError("the provider's token endpoint sent no ID token")
        return answer
