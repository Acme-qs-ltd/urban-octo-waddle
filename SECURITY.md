# Security Policy

Author: Tommy Renyard

## Reporting a vulnerability

Please do not open a public issue. Contact the repository owner directly through GitHub and include steps to reproduce. Expect an acknowledgement within five working days.

## Secrets

Credentials live only in `.env` and the Google key file next to `bot.py`, both excluded by `.gitignore`. If a secret is ever committed, treat it as compromised: revoke and reissue it first, then remove it from the repository. Deleting the file in a later commit does not remove it from git history.
