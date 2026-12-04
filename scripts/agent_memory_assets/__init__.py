"""Files the installed CLI carries, so it needs no clone.

`agent-memory setup` writes a compose.yaml for a person who installed the CLI
with uv or pipx and has no checkout. The wheel can only hold files inside a
package, and the root compose.yaml sits outside every package, so this folder
holds a copy. scripts/release-check fails unless the copy is byte-for-byte the
root file and pins the same image version.

The pin's pattern lives here too, because both read it: release-check, to
check a release, and setup, to learn which version a compose.yaml runs.

The review page's files live here as well, served by `agent-memory review` at
/assets/<name>: Pico CSS, vendored unedited with its MIT licence, our own
review.css over it, and the page script. PICO_SHA256 pins Pico: a test and
release-check fail when the file differs, so every override goes in
review.css. An upgrade is a PR of its own that replaces the file, its licence,
this pin and the AGENTS.md line (docs/review-ui-plan.md).
"""

import hashlib
import re
from importlib import resources

COMPOSE = "compose.yaml"
IMAGE = "ghcr.io/roune/agent-memory-server"
# image: ${AGENT_MEMORY_IMAGE:-ghcr.io/roune/agent-memory-server:0.1.0}
PIN = re.compile(r"^\s*image:\s*\$\{AGENT_MEMORY_IMAGE:-" + re.escape(IMAGE) + r":([^}\s]+)\}\s*$", re.MULTILINE)

PICO = "pico.jade.min.css"
PICO_LICENSE = "pico.LICENSE.md"
PICO_VERSION = "2.1.1"
# The same file in npm's @picocss/pico 2.1.1 tarball and on jsDelivr.
PICO_SHA256 = "dc3885c4785f04e3bd458469eec0d18bc071c2b1f1d2fd735e83d00dfe9571b3"
# Every file the review page may serve, and its type. Nothing else is served.
REVIEW_ASSETS = {
    PICO: "text/css; charset=utf-8",
    "review.css": "text/css; charset=utf-8",
    "review.js": "text/javascript; charset=utf-8",
    PICO_LICENSE: "text/markdown; charset=utf-8",
}


def compose_bytes():
    # Bytes, not text: setup writes and hashes exactly these, and decoding can change newlines.
    return resources.files(__package__).joinpath(COMPOSE).read_bytes()


def compose_text():
    return compose_bytes().decode("utf-8")


def pins(text):
    """The versions a compose file pins the server image at, in file order."""
    return PIN.findall(text)


def asset_bytes(name):
    """One of REVIEW_ASSETS, as packaged. KeyError for any other name: no name becomes a path."""
    if name not in REVIEW_ASSETS:
        raise KeyError(name)
    return resources.files(__package__).joinpath(name).read_bytes()


def asset_version(name):
    """The first 12 hex digits of the file's SHA-256, for ?v= in the page's links.

    The content, not the CLI version: an edit to review.css in a clone reaches the
    browser at once, while the long Cache-Control keeps an unchanged file cached.
    """
    return hashlib.sha256(asset_bytes(name)).hexdigest()[:12]
