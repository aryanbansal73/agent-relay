# 0004. Serve the dashboard as static files with no build step

- Status: Accepted
- Date: 2026-12-19

## Context

The owner needs a browser view of tasks, devices, costs and approvals, and a phone page for passkey approvals. The hub is a small Python service run from a checkout, and its security model assumes a short dependency list. The dashboard shows data from workers and agents, which is untrusted.

## Decision

Serve plain HTML, CSS and vanilla JavaScript from `relay/dashboard/` on the owner listener. There is no bundler, framework or third-party package. Pages send a strict Content-Security-Policy (`default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'`), so there is no inline script or style. All hub data is rendered with `textContent` and DOM construction, never `innerHTML`. A test checks that the scripts contain none of the HTML-injecting APIs.

Authentication is either the owner bearer token (CLI, never with an `Origin` header) or a session cookie (`HttpOnly`, `SameSite=Strict`, 12 hours) obtained with a one-time login code. Session requests that change state need an `X-CSRF-Token`, and any `Origin` must be the hub's own. Approving a restricted task needs a passkey even from a session.

## Consequences

- No supply chain beyond the Python packages the hub already uses, and nothing to build or cache.
- The UI is plain and hand-written: more code per view than a framework, no component reuse, no type checking.
- The CSP makes later features that need inline script or external fonts and images a deliberate decision.
