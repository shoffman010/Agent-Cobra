# Safety

## Current status

Agent-Cobra is an early prototype. Security controls are still being
implemented and verified.

## Planned controls

- Validate tool arguments in application code before execution.
- Limit repository and tool access to what each task requires.
- Require explicit approval before destructive actions or publishing changes.
- Keep credentials out of prompts, logs, and committed files.

## Local configuration

Store local configuration and credentials in `.env`, which is excluded
from Git. Keep only safe defaults and placeholders in `.env.example`.

## Verification

Document implemented controls and their checks here as they are added.