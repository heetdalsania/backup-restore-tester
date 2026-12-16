# Safety

**Your backup is only read.** Restic runs with `--no-lock`, so a drill writes nothing to the repository and works on a read-only one.
Borg takes a short lock while it reads and releases it, even when a drill times out. Every drill restores into a new temporary folder, under `sandbox_root` if you set it.

**The folder is deleted afterwards**, including when a drill fails, times out or is stopped. If it can't be deleted, the
result says so and gives its path. `keep_sandbox` and `keep_on_failure` turn deletion off.

**Restored data is real data.** While a drill runs, a decrypted copy is on disk. Put `sandbox_root` on an encrypted disk if
that matters to you.

**A restore can't fill the disk.** It needs as much free space as the data restored. A drill stops, and fails, before free space falls
below `min_free_gb` (1 GB unless you change it). Use `include` to drill part of a repository.

**Don't prune during a drill.** Without a lock, restic can remove data that a drill is still reading. The drill would fail, and the backup
would not be harmed.

**The drill file runs shell commands as you.** Treat it like a crontab and only run ones you trust.

**Archives can't write outside the folder.** Tar extraction uses Python's `data` filter, and zip entries are validated.
Check paths can't leave the restored tree.

**Timeouts stop everything the drill started**, containers included. Programs get 5 seconds to clean up first.

## Docker

With `sandbox = "docker"`, `command` checks run in a container with the restored tree at `/restore` and networking off. The
container runs as the image's default user unless `docker_user` is set.

On a Mac, Docker sees only folders shared with its virtual machine. Colima shares just your home folder, so set
`sandbox_root` to a folder inside it, or the container will see an empty `/restore`.
