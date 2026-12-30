# Private Storage, Backup & Restore

Pato keeps all runtime state outside the Git checkout in `$PATO_DATA_DIR` (default: `$XDG_DATA_HOME/pato` or `~/.local/share/pato`). The service refuses to start if `PATO_DATA_DIR` points inside the repository checkout.

## Layout

| Path | Contents | Mode |
| --- | --- | --- |
| `tokens.json` | Scoped client API tokens | `0600` |
| `state/epoch.json` | Monotonic `stop_epoch` counter | `0600` |
| `state/missions.json` | Mission history (active entries reconciled to `interrupted` on boot) | `0600` |
| `scripts/` | Private imported Performer scripts | `0700` dir |
| `stories/` | Private imported Storyteller stories | `0700` dir |
| `activities/` | Private imported Playground activities | `0700` dir |
| `media/` | Private local media assets | `0700` dir |
| `maps/` | Private Explorer occupancy maps & destination overlays (`pato.map.v1`) | `0700` dir |
| `state/explorer.json` | Last pose, active map & localization state (routes never replayed on boot) | `0600` |
| `state/companion.json` | Recovery lockout flag & bounded recovery history (`pato.companion_state.v1`) | `0600` |

## Verified Backup

```bash
PATO_DATA_DIR=/path/to/pato-data python3 -m pato backup ~/pato-backup.tar.gz
```

Every archive contains a `manifest.json` (`pato.backup.v1`) with SHA-256 checksums for every file.

For private encrypted off-machine backups:

```bash
gpg --symmetric --cipher-algo AES256 ~/pato-backup.tar.gz
rm ~/pato-backup.tar.gz
```

## Verified Restore

```bash
PATO_DATA_DIR=/path/to/pato-data python3 -m pato restore ~/pato-backup.tar.gz
```

Restore validates archive safety (rejecting absolute paths, `..`, symlinks, undeclared files, and SHA-256 mismatches) before replacing data directories.
