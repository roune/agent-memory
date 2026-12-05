"""The server's few HTML pages and their headers (docs/sso-plan.md, "Rules for the browser pages"). Needs Starlette.

Every page sends a strict Content-Security-Policy, Referrer-Policy:
same-origin and no-store, and has no script. Every value goes through
html.escape.

- Pages send same-origin, not no-referrer: a browser sends Origin: null on a
  form POST from a no-referrer page, and the forms' POSTs must carry this
  server's origin. Redirects send no-referrer.
- form-action is 'self'. A form whose answer leaves this server answers with
  forward(): a page that moves on by meta refresh. Chrome checks form-action
  on every redirect after a form POST, which would block a provider that
  redirects through another origin, and can't name an [::1] redirect.
"""

import html
from urllib.parse import urlsplit

from starlette.responses import HTMLResponse, RedirectResponse

STYLE = (
    "body{font:16px/1.5 system-ui,sans-serif;max-width:36rem;margin:3rem auto;padding:0 1rem;color:#1d2125}"
    "h1{font-size:1.4rem}code,.code{font-family:ui-monospace,monospace}"
    ".code{display:block;padding:.75rem;background:#f1f3f5;border-radius:.4rem;word-break:break-all;user-select:all}"
    "button{font:inherit;padding:.5rem 1.1rem;margin-right:.5rem;border-radius:.4rem;border:1px solid #5c6670;background:#fff}"
    "button.primary{background:#1d2125;color:#fff;border-color:#1d2125}.note{color:#5c6670;font-size:.9rem}"
)
# The stylesheet is served by the app at this path, since the policy refuses inline styles.
STYLE_PATH = "/oauth/style.css"


def escape(value):
    return html.escape(str(value), quote=True)


def origin(url):
    """scheme://host[:port] of a URL, for form-action."""
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}"


def security_headers():
    return {
        "Content-Security-Policy": (
            "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; object-src 'none'; form-action 'self'"
        ),
        "Referrer-Policy": "same-origin",
        "Cache-Control": "no-store",
        "X-Content-Type-Options": "nosniff",
    }


def page(title, body, status=200, headers=None, head=""):
    """An HTML page. body is HTML the caller built with escape()."""
    document = (
        "<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">"
        f"{head}<title>{escape(title)}</title><link rel=\"stylesheet\" href=\"{STYLE_PATH}\"></head>"
        f"<body><main><h1>{escape(title)}</h1>{body}</main></body></html>"
    )
    return HTMLResponse(document, status_code=status, headers={**security_headers(), **(headers or {})})


def forward(url, title="One moment", note="Going on to your sign-in.", headers=None):
    """The answer to a form whose next step is another origin: a page that goes there by meta refresh.

    It isn't a redirect, so the form's form-action doesn't cover where it
    goes next. The link is there for a browser that doesn't refresh.
    """
    body = f'<p>{escape(note)}</p><p><a href="{escape(url)}">Continue</a></p>'
    response = page(title, body, headers=headers, head=f'<meta http-equiv="refresh" content="0;url={escape(url)}">')
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


def redirect(url, headers=None):
    """A 302 that leaks nothing in Referer and isn't cached."""
    return RedirectResponse(
        url, status_code=302, headers={"Referrer-Policy": "no-referrer", "Cache-Control": "no-store", **(headers or {})}
    )
