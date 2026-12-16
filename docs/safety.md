# Safety

**Your backup is only read.** Every drill restores into a new temporary folder, under `sandbox_root` if you set it.

**The folder is deleted afterwards**, including when a drill fails, times out or is stopped. If it can't be deleted, the
result says so and gives its path. `keep_sandbox` and `keep_on_failure` turn deletion off.

**Restored data is real data.** While a drill runs, a decrypted copy is on disk. Put `sandbox_root` on an encrypted disk if
that matters to you.

**A restore needs free space** as large as the data restored. Use `include` to drill part of a repository.

**The drill file runs shell commands as you.** Treat it like a crontab and only run ones you trust.

**Archives can't write outside the folder.** Tar extraction uses Python's `data` filter, and zip entries are validated.
Check paths can't leave the restored tree.

**Timeouts kill everything the check started**, containers included.

## Docker

With `sandbox = "docker"`, `command` checks run in a container with the restored tree at `/restore` and networking off. The
container runs as the image's default user unless `docker_user` is set.

On a Mac, Docker sees only folders shared with its virtual machine. Colima shares just your home folder, so set
`sandbox_root` to a folder inside it, or the container will see an empty `/restore`.
