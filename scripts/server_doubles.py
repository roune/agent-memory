"""Test doubles for the server: a deterministic embedder and an in-memory Qdrant.

Not shipped in the package. FakeQdrant is a transport for
agent_memory_server.qdrant.Qdrant, so the client's own requests are what the
tests check, and no test needs Docker or a model.
"""

import hashlib
import json
from urllib.parse import urlsplit

from agent_memory_server.qdrant import QdrantUnavailable


class HashEmbedder:
    """Same text, same vector. dimension and model can be changed to test a switch."""

    provider = "hash"
    distance = "Cosine"

    def __init__(self, dimension=8, model="test/hash", revision="1"):
        self.dimension = dimension
        self.model = model
        self.revision = revision
        self.loads = 0
        self.embedded = []

    def load(self):
        self.loads += 1

    def _vector(self, text):
        digest = hashlib.sha256(text.encode()).digest()
        return [digest[index % len(digest)] / 255.0 for index in range(self.dimension)]

    def embed_documents(self, texts):
        texts = list(texts)
        self.embedded.extend(texts)
        return [self._vector(text) for text in texts]

    def embed_query(self, text):
        return self._vector("query: " + text)


def _cosine(left, right):
    dot = sum(a * b for a, b in zip(left, right))
    norm = (sum(a * a for a in left) * sum(b * b for b in right)) ** 0.5
    return dot / norm if norm else 0.0


def _matches(payload, query_filter):
    """Qdrant's `must` of keyword matches: supports match.value and match.any."""
    for condition in (query_filter or {}).get("must", []):
        value = payload.get(condition["key"])
        match = condition["match"]
        if "any" in match:
            allowed = match["any"]
            if isinstance(value, list):
                if not any(item in allowed for item in value):
                    return False
            elif value not in allowed:
                return False
        else:
            wanted = match["value"]
            if value != wanted and not (isinstance(value, list) and wanted in value):
                return False
    return True


def _pick(payload, query):
    chosen = query.get("with_payload", False)
    if chosen is True:
        return payload
    if isinstance(chosen, list):
        return {key: payload[key] for key in chosen if key in payload}
    return {}


class FakeQdrant:
    """The Qdrant endpoints the server calls, in memory. Set down=True to make it unreachable."""

    def __init__(self):
        self.collections = {}
        self.down = False
        self.requests = []

    def __call__(self, method, url, body, headers, timeout):
        if self.down:
            raise QdrantUnavailable("Qdrant is not reachable: connection refused")
        parts = urlsplit(url)
        path = parts.path
        data = json.loads(body) if body else None
        self.requests.append((method, path, data))
        segments = [segment for segment in path.split("/") if segment]
        if path == "/readyz":
            return 200, b"all shards are ready"
        if segments == ["collections"] and method == "GET":
            names = [{"name": name} for name in sorted(self.collections)]
            return self._ok({"collections": names})
        if len(segments) >= 2 and segments[0] == "collections":
            name = segments[1]
            rest = segments[2:]
            found = self.collections.get(name)
            if not rest:
                if method == "GET":
                    if found is None:
                        return 404, b'{"status":{"error":"Not found"}}'
                    return self._ok(
                        {
                            "config": {"params": {"vectors": found["vectors"]}, "metadata": found["metadata"]},
                            "payload_schema": {field: {"data_type": kind} for field, kind in found["indexes"].items()},
                            "points_count": len(found["points"]),
                        }
                    )
                if method == "PUT":
                    if found is not None:
                        return 409, b'{"status":{"error":"already exists"}}'
                    self.collections[name] = {
                        "vectors": data["vectors"],
                        "metadata": data.get("metadata") or {},
                        "indexes": {},
                        "points": {},
                    }
                    return self._ok(True)
                if method == "DELETE":
                    if found is None:
                        return 404, b'{"status":{"error":"Not found"}}'
                    del self.collections[name]
                    return self._ok(True)
            if found is None:
                return 404, b'{"status":{"error":"Not found"}}'
            if rest == ["index"] and method == "PUT":
                found["indexes"][data["field_name"]] = data["field_schema"]
                return self._ok({"status": "completed"})
            if rest == ["points"] and method == "PUT":
                for point in data["points"]:
                    if len(point["vector"]) != found["vectors"]["size"]:
                        return 400, b'{"status":{"error":"Wrong input: Vector dimension error"}}'
                    found["points"][point["id"]] = point
                return self._ok({"status": "completed"})
            if rest == ["points", "delete"] and method == "POST":
                for pid in (data or {}).get("points") or []:
                    found["points"].pop(pid, None)
                flt = (data or {}).get("filter")
                if flt is not None:
                    remove = [pid for pid, pt in found["points"].items() if _matches(pt["payload"], flt)]
                    for pid in remove:
                        del found["points"][pid]
                return self._ok({"status": "completed"})
            if rest == ["points", "count"] and method == "POST":
                return self._ok({"count": len(found["points"])})
            if rest == ["points", "query"] and method == "POST":
                if len(data["query"]) != found["vectors"]["size"]:
                    return 400, b'{"status":{"error":"Wrong input: Vector dimension error"}}'
                hits = [
                    {"id": point["id"], "score": _cosine(data["query"], point["vector"]), "payload": _pick(point["payload"], data)}
                    for point in found["points"].values()
                    if _matches(point["payload"], data.get("filter"))
                ]
                hits.sort(key=lambda hit: hit["score"], reverse=True)
                return self._ok({"points": hits[: data.get("limit", 10)]})
        return 404, b'{"status":{"error":"no such endpoint in FakeQdrant"}}'

    @staticmethod
    def _ok(result):
        return 200, json.dumps({"result": result, "status": "ok"}).encode()

    def payloads(self, name):
        return {point["payload"]["document_id"]: point["payload"] for point in self.collections[name]["points"].values()}


ISSUER = "https://idp.acme.test"
CLIENT_ID = "agent-memory-test"
CLIENT_SECRET = "s3cret-from-the-provider"


def active_member(store, person, role="member", team="Platform", email=None, sub=None):
    """Invite a member and sign them in once, so their sign-in tokens work. Standard library only."""
    from agent_memory_server import members

    email = email or f"{person}@acme.test"
    members.invite(store, email, person, role, team)
    return members.admit(store, {"sub": sub or f"sub-{person}", "email": email, "email_verified": True}, ISSUER)


class FakeProvider:
    """An OpenID provider in process: discovery, JWKS and a token endpoint, as Provider's fetch.

    Signs with an RSA and an EC key generated per instance. Needs pyjwt[crypto].
    """

    def __init__(self, issuer=ISSUER, client_id=CLIENT_ID, client_secret=CLIENT_SECRET):
        import jwt
        from cryptography.hazmat.primitives.asymmetric import ec, rsa

        self.jwt = jwt
        self.issuer = issuer
        self.client_id = client_id
        self.client_secret = client_secret
        self.private = {
            "k1": (rsa.generate_private_key(public_exponent=65537, key_size=2048), "RS256"),
            "e1": (ec.generate_private_key(ec.SECP256R1()), "ES256"),
        }
        self.published = ["k1", "e1"]
        self.discovery_issuer = issuer
        # More discovery fields, for a test.
        self.extra_discovery = {}
        self.auth_methods = ["client_secret_basic", "client_secret_post"]
        self.fetched = []
        self.codes = {}
        self.token_requests = []
        self.authorize_requests = []

    def add_key(self, kid, algorithm="RS256"):
        from cryptography.hazmat.primitives.asymmetric import ec, rsa

        key = rsa.generate_private_key(public_exponent=65537, key_size=2048) if algorithm == "RS256" else ec.generate_private_key(ec.SECP256R1())
        self.private[kid] = (key, algorithm)
        return kid

    def _jwk(self, kid):
        key, algorithm = self.private[kid]
        maker = self.jwt.algorithms.RSAAlgorithm if algorithm == "RS256" else self.jwt.algorithms.ECAlgorithm
        jwk = maker.to_jwk(key.public_key(), as_dict=True)
        return {**jwk, "kid": kid, "use": "sig", "alg": algorithm}

    def fetch(self, url, data=None, headers=None):
        from agent_memory_server.oidc import ProviderError

        self.fetched.append(url)
        if url == self.issuer.rstrip("/") + "/.well-known/openid-configuration":
            return {
                "issuer": self.discovery_issuer,
                "authorization_endpoint": f"{self.issuer}/authorize",
                "token_endpoint": f"{self.issuer}/token",
                "jwks_uri": f"{self.issuer}/jwks",
                "token_endpoint_auth_methods_supported": list(self.auth_methods),
                "id_token_signing_alg_values_supported": ["RS256", "ES256"],
                **self.extra_discovery,
            }
        if url == f"{self.issuer}/jwks":
            return {"keys": [self._jwk(kid) for kid in self.published]}
        if url == f"{self.issuer}/token":
            return self._token(data, headers or {})
        raise ProviderError(f"{url} answered 404")

    def _token(self, data, headers):
        import base64
        from urllib.parse import parse_qs, unquote

        from agent_memory_server.oidc import ProviderError

        fields = {name: values[0] for name, values in parse_qs(data.decode("ascii")).items()}
        self.token_requests.append((fields, headers))
        if "Authorization" in headers:
            pair = base64.b64decode(headers["Authorization"].removeprefix("Basic ")).decode("utf-8")
            client_id, _, secret = pair.partition(":")
            client_id, secret = unquote(client_id), unquote(secret)
        else:
            client_id, secret = fields.get("client_id"), fields.get("client_secret")
        if (client_id, secret) != (self.client_id, self.client_secret):
            raise ProviderError(f"{self.issuer}/token answered 401: invalid_client")
        grant = self.codes.pop(fields.get("code"), None)
        verifier = fields.get("code_verifier") or ""
        if grant is not None and "challenge" in grant:
            digest = __import__("hashlib").sha256(verifier.encode("ascii")).digest()
            proved = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii") == grant["challenge"]
        else:
            proved = grant is not None and grant["verifier"] == verifier
        if grant is None or not proved or grant["redirect_uri"] != fields.get("redirect_uri"):
            raise ProviderError(f"{self.issuer}/token answered 400: invalid_grant")
        return {"access_token": "provider-access", "token_type": "Bearer", "id_token": grant["id_token"]}

    def authorize(self, url, iss=True, **claims):
        """Play the provider's /authorize for the server's redirect URL: sign in, and answer the callback URL.

        claims change the ID token (its nonce is the one the server sent).
        iss=False leaves iss off the answer; a string sends that iss.
        """
        from urllib.parse import parse_qs, urlencode, urlsplit

        parts = urlsplit(url)
        assert f"{parts.scheme}://{parts.netloc}{parts.path}" == f"{self.issuer}/authorize", url
        query = {name: values[0] for name, values in parse_qs(parts.query).items()}
        assert query["client_id"] == self.client_id and query["code_challenge_method"] == "S256", query
        self.authorize_requests.append(query)
        code = f"provider-code-{len(self.authorize_requests)}"
        self.codes[code] = {
            "challenge": query["code_challenge"],
            "redirect_uri": query["redirect_uri"],
            "id_token": self.id_token(**{"nonce": query["nonce"], **claims}),
        }
        answer = {"code": code, "state": query["state"]}
        if iss:
            answer["iss"] = self.issuer if iss is True else iss
        return query["redirect_uri"] + "?" + urlencode(answer)

    def grant(self, code, verifier, redirect_uri, id_token):
        """Make code redeemable once for id_token, as the provider's /authorize would."""
        self.codes[code] = {"verifier": verifier, "redirect_uri": redirect_uri, "id_token": id_token}

    def id_token(self, kid="k1", algorithm=None, signing_key=None, headers=None, **claims):
        """A signed ID token. Claims default to a valid one for alice@acme.test with nonce n-1; None drops a claim."""
        import time

        now = int(time.time())
        body = {
            "iss": self.issuer,
            "aud": self.client_id,
            "sub": "sub-alice",
            "email": "alice@acme.test",
            "email_verified": True,
            "iat": now,
            "exp": now + 300,
            "nonce": "n-1",
        }
        body.update(claims)
        body = {name: value for name, value in body.items() if value is not None}
        key, own_algorithm = self.private.get(kid, (None, "RS256"))
        return self.jwt.encode(
            body,
            signing_key if signing_key is not None else key,
            algorithm=algorithm or own_algorithm,
            headers={"kid": kid, **(headers or {})},
        )
