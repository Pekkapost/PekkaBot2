---
name: deploy-bot
description: Update the live PekkaBot2 on its VM to the latest main and restart it
disable-model-invocation: true
---

# Deploy PekkaBot2

Update the live bot to the latest `main` on GitHub. The person typing `/deploy-bot` is the go-ahead for one deploy of what is on `main`. Open pull requests and local changes are not included.

This only works on the person's own PC, on their home network, where `ssh pekkabot-vm` is set up. In a cloud session, say so and stop.

## Rules

- Never print `config/BotConstants.py` or anything in `data/`, on either machine. `data/` on the VM is the live copy, so never overwrite or delete it.
- On the VM, sudo works only for starting, stopping and restarting the bot services. If something else needs sudo, give the person the command to run. Never look for a password.
- Never start the bot on the PC, not even to test. The VM copy uses the same account.

## Steps

1. Check the connection: `ssh -o BatchMode=yes -o ConnectTimeout=10 pekkabot-vm true`. If it fails, stop and say the VM can't be reached.

2. See what would change:

   ```bash
   ssh -o BatchMode=yes pekkabot-vm 'cd ~/PekkaBot2 && git fetch -q origin main && git status --short --branch && git rev-parse --short HEAD && git log --oneline HEAD..origin/main && git diff --stat HEAD..origin/main'
   ```

   - No new commits: say the bot is already up to date and stop, without a restart.
   - Not on `main`, or tracked files changed on the VM: stop and show the person.
   - Note the current commit. It is the one to go back to.

3. Pull: `ssh -o BatchMode=yes pekkabot-vm 'cd ~/PekkaBot2 && git pull --ff-only origin main'`

4. Only if `config/requirements.txt` changed: find the Python the service uses with `systemctl show pekkabot2 -p ExecStart --value`, then install with that same Python: `<python> -m pip install -r config/requirements.txt`. If that fails, go back (below) before restarting.

5. Restart: `ssh -o BatchMode=yes pekkabot-vm 'sudo -n systemctl restart pekkabot2'`

6. Wait about 15 seconds, then check it:

   ```bash
   ssh -o BatchMode=yes pekkabot-vm 'systemctl is-active pekkabot2; systemctl show pekkabot2 -p NRestarts -p ActiveEnterTimestamp; cd ~/PekkaBot2 && git rev-parse --short HEAD && tail -n 30 output.log'
   ```

   It is healthy when the service is `active`, `NRestarts` isn't climbing on a second look, and `output.log` has no traceback from after the restart. Each line starts with its time, and older launches stay in the log.

7. Tell the person the old and new commit, what changed in plain words, and whether the bot is healthy. If commands were added or renamed, mention that Discord may show the old list until they press Ctrl+R.

## Going back

If the bot isn't healthy, put the old commit back and restart:

```bash
ssh -o BatchMode=yes pekkabot-vm 'cd ~/PekkaBot2 && git reset --keep <old commit> && sudo -n systemctl restart pekkabot2'
```

Check it again as in step 6, then tell the person what failed. `git reset --keep` leaves the ignored `data/` and `config/BotConstants.py` alone.
