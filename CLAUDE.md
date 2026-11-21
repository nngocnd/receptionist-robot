# CLAUDE.md

## Secrets

- **Never read `.env`** (or any `.env.*` file other than `.env.example`): no Read, cat, grep, sed, or scripts that load and print it. It contains the user's real API keys.
- To find out which variables exist, read `.env.example`. If you need to know whether a key is set or valid, ask the user to check, or run the program and read its error.
- Never print, log, or commit secret values.
