# Security Policy

Report vulnerabilities privately via GitHub Security Advisories on this repository.

## Security model

- Browser authentication uses OIDC (`signin-window[oidc]`) with server-side sessions,
  `HttpOnly`/`Secure`/`SameSite` cookies, exact-origin POST checks, and strict CSP.
- The `server` process holds no model, search, or mail credentials; preview and builder
  jobs are queued in SQLite and executed by the isolated `worker` process.
- Synthesis runs strictly tool-free (`tools=[]`, `tool_choice="none"`) against fixed
  JSON schemas. Every emitted citation URL is verified against verbatim source URLs
  before rendering, and HTML emails are autoescaped.
