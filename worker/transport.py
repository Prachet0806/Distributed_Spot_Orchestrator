# worker/transport.py — worker control channel (ADR-019 trust split).
"""Two transports, one interface. Emulated transport runs commands locally
(tests, lab). SSH transport verifies host keys unless the explicit
`EMU_TRUST_MODE=true` escape hatch is set — and CI must assert the AWS
path never enables it.
"""

import os
import subprocess
from abc import ABC, abstractmethod



def emu_trust_mode() -> bool:
    return os.getenv("EMU_TRUST_MODE", "").lower() in ("1", "true", "yes")


class WorkerTransport(ABC):
    @abstractmethod
    def run_command(self, command: str, timeout: float = 60.0) -> dict:
        """Run a shell command. Returns {returncode, stdout, stderr}."""

    @abstractmethod
    def close(self):
        """Release underlying resources."""


class EmulatedWorkerTransport(WorkerTransport):
    """Local subprocess transport for emulation and unit tests."""

    def run_command(self, command: str, timeout: float = 60.0) -> dict:
        proc = subprocess.run(
            command, shell=True, capture_output=True, text=True, timeout=timeout
        )
        return {
            "returncode": proc.returncode,
            "stdout": proc.stdout,
            "stderr": proc.stderr,
        }

    def close(self):
        return None


class SSHWorkerTransport(WorkerTransport):
    """SSH transport for real workers (passwordless sudo assumed)."""

    def __init__(
        self,
        host: str,
        ssh_client=None,
        emu_trust: bool = False,
        known_hosts_path: str = None,
        strict_host_keys: bool = False,
    ):
        self.host = host
        self._ssh = ssh_client
        # Trust must be explicit and never cross into AWS deployments silently.
        self.emu_trust = emu_trust or emu_trust_mode()
        # Track D2: pinned known_hosts + strict refusal of first-connect TOFU.
        self.known_hosts_path = known_hosts_path
        self.strict_host_keys = strict_host_keys

    def _client(self):
        if self._ssh is None:
            from orchestrator.utils import SSHClient

            kwargs = {}
            if self.known_hosts_path is not None:
                kwargs["known_hosts_path"] = self.known_hosts_path
            if self.strict_host_keys:
                kwargs["strict"] = True
            self._ssh = SSHClient(self.host, **kwargs)
            self._ssh.connect()
        return self._ssh

    def run_command(self, command: str, timeout: float = 60.0) -> dict:
        client = self._client()
        result = client.run_command(command, check=False, timeout_override=timeout)
        return {
            "returncode": getattr(result, "returncode", 0),
            "stdout": getattr(result, "stdout", ""),
            "stderr": getattr(result, "stderr", ""),
        }

    def _sftp(self):
        ssh = self._connect()
        return ssh, ssh.open_sftp()

    def _connect(self):
        import paramiko

        client = self._client()
        if not os.path.isfile(client.known_hosts_path):
            raise RuntimeError("file transfer requires pinned known_hosts")
        ssh = paramiko.SSHClient()
        ssh.load_host_keys(client.known_hosts_path)
        ssh.set_missing_host_key_policy(paramiko.RejectPolicy())
        ssh.connect(
            client.host,
            port=client.port,
            username=client.user,
            key_filename=client.key_path,
            timeout=client.timeout,
            banner_timeout=client.timeout,
            auth_timeout=client.timeout,
        )
        return ssh

    def fetch_directory(self, remote, local):
        """Copy a remote directory as one tar stream over an exec channel.

        Paramiko SFTP prefetch stalled 17% of 64 MiB checkpoint pulls for
        17-28 s (CP4 VM, 2026-12-10); a tar stream took 1.5-1.9 s with none.
        Only directories and regular files with relative, non-escaping names
        are accepted; anything else aborts the copy.
        """
        import shlex
        import stat
        import tarfile
        from pathlib import Path, PurePosixPath

        destination = Path(local)
        destination.mkdir(parents=True, exist_ok=False)
        ssh = self._connect()
        try:
            _stdin, stdout, stderr = ssh.exec_command(
                f"tar -C {shlex.quote(remote)} -cf - ."
            )
            modes = []
            with tarfile.open(fileobj=stdout, mode="r|") as archive:
                for member in archive:
                    parts = PurePosixPath(member.name).parts
                    if parts[:1] == (".",):
                        parts = parts[1:]
                    if not parts:  # the directory itself
                        modes.append((destination, member.mode))
                        continue
                    if PurePosixPath(member.name).is_absolute() or any(
                        part in {"..", ""} or "\\" in part for part in parts
                    ):
                        raise RuntimeError("unsafe remote file name")
                    target = destination.joinpath(*parts)
                    if member.isdir():
                        target.mkdir(exist_ok=False)
                        modes.append((target, member.mode))
                    elif member.isfile():
                        with archive.extractfile(member) as source, target.open("xb") as out:
                            while chunk := source.read(1024 * 1024):
                                out.write(chunk)
                        target.chmod(stat.S_IMODE(member.mode))
                    else:
                        raise RuntimeError("checkpoint contains an unsupported file type")
            status = stdout.channel.recv_exit_status()
            if status != 0:
                raise RuntimeError(
                    f"remote tar failed ({status}): {stderr.read().decode(errors='replace')[-500:]}"
                )
            for directory, mode in reversed(modes):  # children before parents
                directory.chmod(stat.S_IMODE(mode))
        finally:
            ssh.close()

    def send_directory(self, local, remote):
        import posixpath
        import stat
        from pathlib import Path

        ssh, sftp = self._sftp()

        def send(source, destination):
            sftp.mkdir(destination)
            for path in source.iterdir():
                if path.is_symlink():
                    raise RuntimeError("checkpoint cannot contain links")
                dst = posixpath.join(destination, path.name)
                if path.is_dir():
                    send(path, dst)
                elif path.is_file():
                    sftp.put(str(path), dst)
                    sftp.chmod(dst, stat.S_IMODE(path.stat().st_mode))
                else:
                    raise RuntimeError("unsupported local file type")
            sftp.chmod(destination, stat.S_IMODE(source.stat().st_mode))

        try:
            send(Path(local), remote)
        finally:
            sftp.close()
            ssh.close()

    def send_file(self, local, remote):
        ssh, sftp = self._sftp()
        try:
            sftp.put(str(local), remote)
        finally:
            sftp.close()
            ssh.close()

    def fetch_file(self, remote, local):
        import stat

        ssh, sftp = self._sftp()
        try:
            if not stat.S_ISREG(sftp.lstat(remote).st_mode):
                raise ValueError("result must be a regular file")
            sftp.get(remote, str(local))
        finally:
            sftp.close()
            ssh.close()

    def close(self):
        try:
            if self._ssh is not None:
                self._ssh.close()
        except Exception:
            pass
