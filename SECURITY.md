# Security Policy

Valt is an authentication and data-storage server, so security reports are welcome.

## Reporting a vulnerability

Please report vulnerabilities privately through GitHub's private vulnerability reporting: open the repository's **Security** tab and choose **Report a vulnerability**. Do not open a public issue for a security problem.

Include the affected version or commit, a description of the issue, and steps to reproduce. You should get an acknowledgement within a week.

## Supported versions

Only the latest release receives security fixes.

## Running Valt safely

- Set a strong, random `API_SECRET_KEY` (`openssl rand -hex 32`) and a non-default `DB_PASSWORD` before exposing the server.
- Turn `ENABLE_REGISTRATION` off once your accounts exist.
- Serve the API over TLS (reverse proxy or Tailscale) whenever it leaves a trusted network.
