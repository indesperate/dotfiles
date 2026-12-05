# Personal dotfiles

Managed with [mise](https://mise.jdx.dev/).

## Setup

Preserve any existing `~/.config/mise` and move it aside first.

```sh
mise bootstrap --from https://github.com/indesperate/dotfiles.git --from-dir ~/.dotfiles --config-dir mise --skip dotfiles
```

Set machine-local values in `~/.config/mise/config.local.toml` (Git-ignored):

```toml
[vars]
git_name = "Your Name"
git_email = "you@example.com"
```

## Apply

Preview: `mise dot diff` · Apply: `mise dot apply` — from any directory.
To apply just one entry, pass its destination path to `mise dot apply`.

Where applicable, deployment respects `$XDG_CONFIG_HOME` on Linux and `%APPDATA%` or `%LOCALAPPDATA%` on Windows.

Update and apply:

```sh
git -C ~/.dotfiles pull --ff-only && mise dot apply
```
