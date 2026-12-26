# PekkaBot2

Discord bot in Python 3.11 and discord.py: role menus, auto-roles and quizzes. `README.md` covers setup and every command. Read the matching section of `DESIGN.md` before writing code; it is the style guide.

This is a separate bot from PekkaBot (Java), with its own Discord account and repo.

## Rules

- **Never run the bot to test it** (`python Connection.py`). The live copy runs on a VM with the same account, and two copies would both answer.
- **Keep the token private.** Don't open, print, copy or commit `config/BotConstants.py`. The README lists its fields.
- **Leave `data/` alone.** It holds live member data. The code that loads and saves it shows its format. When that format changes, keep old files loading.
- **Quiz answers are private.** Members must never see what someone else picked. Admins can, through `/quiz results`.
- **Commands are admin-only** unless the person asks otherwise. `/scorecard` is the one exception. `QUIZ_ADMIN_IDS` in the private config also lets listed users run `/quiz`; keep the ids out of this repo.
- This repo is public. Keep IP addresses, usernames and server details out of it.

## Working here

- Run `ruff check .` before committing. A hook also checks each edited file, but only in sessions started in this folder, not in cloud project threads. Install it with `pip install ruff`.
- Don't run `ruff format` on existing files. The code isn't formatted with it, so it would bury the real change.
- Run the tests with `python -m unittest discover tests`. They don't connect to Discord, so say what you couldn't test.
- Update the README when a command or its behavior changes.
- `/deploy-bot` puts `main` on the VM. Only the person starts it.
