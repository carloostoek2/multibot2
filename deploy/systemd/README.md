# systemd user units (EC2 host)

Install path on the host:

```text
~/.config/systemd/user/multibot2-bot.service
```

Enable / reload (as the `ubuntu` user):

```bash
systemctl --user daemon-reload
systemctl --user enable --now multibot2-bot.service
```

## FreeVC on-demand starter

`freevc-ondemand.service` watches `~/freevc-colab/start_request` (the file the
bot touches when it needs the voice motor) and runs
`scripts/arrancar_freevc.sh` in the background. Install it as a user unit:

```bash
mkdir -p ~/.config/systemd/user
cp deploy/systemd/freevc-ondemand.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now freevc-ondemand.service
```

It needs the user session to keep running while logged out:

```bash
loginctl enable-linger ubuntu   # once, may need sudo
```

Logs go to `~/freevc-colab/ondemand.log` and the journal
(`journalctl --user -u freevc-ondemand`).

The launcher exposes the Colab server through Tailscale when
`~/freevc-colab/ts_authkey` exists (mode 600); otherwise it falls back to a
Cloudflare quick tunnel. The host itself must be joined to the same tailnet:

```bash
sudo tailscale up --hostname=multibot2-ec2
tailscale status
```

The Colab node is `freevc-colab` and the bot reaches it by MagicDNS
(`http://freevc-colab.<tailnet>.ts.net`), which the launcher writes to
`~/freevc-colab/url.txt`.

## Disk / temp dirs

`/tmp` on this host is a small tmpfs. The unit therefore sets both:

- `TEMP_DIR=%h/data/multibot2/tmp` — honored by `check_disk_space` and `TempManager`
- `TMPDIR=%h/data/multibot2/tmp` — honored by Python `tempfile` / stdlib

`ExecStartPre` creates the directory. Keep `TEMP_DIR` in `.env` aligned with the same path.
