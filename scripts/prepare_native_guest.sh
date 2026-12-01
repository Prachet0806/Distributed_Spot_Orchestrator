#!/usr/bin/env bash
# Local disposable guest setup; never run on the WSL host or an active worker.
set -euo pipefail
case "$(systemd-detect-virt)" in kvm|qemu) ;; *) echo 'requires disposable KVM guest' >&2; exit 1;; esac
modprobe quota_v2
python3 - <<'PY'
from pathlib import Path
path = Path('/etc/fstab')
rows = path.read_text().splitlines()
found = False
for index, row in enumerate(rows):
    fields = row.split()
    if len(fields) >= 4 and not row.startswith('#') and fields[1] == '/':
        if fields[2] != 'ext4':
            raise RuntimeError('qualification root must be ext4')
        options = fields[3].split(',')
        if 'usrquota' not in options:
            options.append('usrquota')
        fields[3] = ','.join(options)
        rows[index] = '\t'.join(fields)
        found = True
if not found:
    raise RuntimeError('root fstab entry missing')
path.write_text('\n'.join(rows) + '\n')
PY
mount -o remount,usrquota /
if ! quotaon -p / 2>/dev/null | grep -q 'user quota.* is on'; then
    quotacheck -cum /
    quotaon -u /
fi
sync
