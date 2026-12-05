# Security policy

## Reporting a vulnerability

Please report security issues privately through GitHub's
[private vulnerability reporting](https://github.com/getcompounding/headroom/security/advisories/new)
(the **Security** tab, **Report a vulnerability**). Don't open a public issue. Include the
version or commit, what you found and how to reproduce it, with any tokens, account ids
or raw provider output removed.

## Threat model

The web service binds `127.0.0.1` only and has no authentication; remote access is meant
only through your own tailnet (`tailscale serve`, never `funnel`). See
[Privacy and security](docs/privacy.md) for what Headroom reads, stores and sends.
