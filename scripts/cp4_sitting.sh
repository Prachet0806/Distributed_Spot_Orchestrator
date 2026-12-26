#!/usr/bin/env bash
# Run one CP4 test inside the local lab VM.
# From Windows, in the repo folder:
#   wsl.exe -d Ubuntu-22.04 -u root -- bash scripts/cp4_sitting.sh start TEST
#   ... cp4_sitting.sh status    ... cp4_sitting.sh stop
# TEST is one of:
#   64mib, cpu  25 paired migrations; can be stopped and resumed between pairs
#   dispatch    ten jobs, two interrupted at once, ten rounds; one go
#   soak        24 hours of repeated migrations; one go
# start  boots the VM, starts or resumes the test, then follows it. Keep the
#        window open: it keeps WSL alive and Windows awake.
# stop   ends the test and shuts the VM down. A stopped dispatch or soak starts
#        over next time; its partial results are kept beside the new ones.
set -euo pipefail

VM="${CP4_VM:-/var/tmp/spot-native-cp4-s16}"
KERNEL=5.15.0-203-generic
UNIT=cp4-sitting
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

guest() {
  ssh -i "$VM/key" -p 22230 -o BatchMode=yes -o ConnectTimeout=5 -o ServerAliveInterval=15 \
    -o UserKnownHostsFile="$VM/known_hosts" -o StrictHostKeyChecking=yes root@127.0.0.1 "$@"
}

vm_running() { [ -f "$VM/qemu.pid" ] && [ "$(ps -o comm= -p "$(cat "$VM/qemu.pid")")" = qemu-system-x86 ]; }

wait_for_guest() {
  for _ in $(seq 1 60); do
    if guest true 2>/dev/null; then return; fi
    sleep 3
  done
  echo "the VM did not come up; see $VM/serial.log" >&2
  exit 1
}

boot() {
  if ! vm_running; then
    rm -f "$VM/qemu.pid"
    python3 -c 'import sys; from pathlib import Path; sys.path.insert(0, sys.argv[1]); from native_vm import start_vm; start_vm(Path(sys.argv[2]), 22230)' \
      "$REPO/scripts" "$VM"
  fi
  wait_for_guest
  if [ "$(guest uname -r)" != "$KERNEL" ]; then
    echo "switching the VM to kernel $KERNEL"
    guest "grub-reboot 'Advanced options for Ubuntu>Ubuntu, with Linux $KERNEL' && systemctl --no-block reboot"
    sleep 15
    wait_for_guest
    [ "$(guest uname -r)" = "$KERNEL" ] || { echo "the VM is not on kernel $KERNEL" >&2; exit 1; }
  fi
  guest 'quotaon -p / | grep -q "user quota on / .* is on" || quotaon -u /'
}

# Sets SOURCE, RUN (output folder), RESULT (its report) and COMMAND.
select_test() {
  RESULT=benchmark.json
  local pairs="scripts/benchmark_linux.py --resume --hardened-cli --pairs 25"
  case "$1" in
    64mib) SOURCE=source-long RUN=long-64mib/resident64-240s
           COMMAND="$pairs --ticks 8000 --work-per-tick 10000 --resident-mib 64" ;;
    cpu) SOURCE=source-cpu RUN=payback-cpu/cpu-heavy-3000
         COMMAND="$pairs --ticks 3000 --work-per-tick 75000 --resident-mib 0" ;;
    dispatch) SOURCE=source-dispatch RUN=native-dispatch/ten-rounds RESULT=dispatch.json
              COMMAND="scripts/qualify_native_dispatch.py --rounds 10" ;;
    soak) SOURCE=source-soak RUN=native-soak/24h RESULT=soak.json
          COMMAND="scripts/qualify_native_soak.py" ;;
    *) echo "unknown test '$1': use 64mib, cpu, dispatch or soak" >&2; exit 2 ;;
  esac
  SOURCE=/root/cp4-s16/$SOURCE RUN=/root/cp4-s16/evidence/$RUN
}

current_test() { guest 'cat /root/cp4-s16/current-test 2>/dev/null || echo 64mib'; }

status() {
  guest "python3 - '$RUN' '$RESULT'; echo \"unit: \$(systemctl is-active $UNIT)\"" <<'PY'
import json, sys
from datetime import datetime
from pathlib import Path
run = Path(sys.argv[1])
try:
    r = json.loads((run / sys.argv[2]).read_text())
except FileNotFoundError:
    sys.exit("no results yet")
if sys.argv[2] == "benchmark.json":
    print(f"{r['sample_count']}/{r['requested_pairs']} pairs, sitting {r['sittings']}, approved {r['approved_pairs']}, "
          f"deferred {r['must_defer_pairs']}, payback {r['payback_rate']}, CP4 profile passed: {r['cp4_profile_passed']}")
    for p in r["pairs"][-1:]:
        print(f"last pair: +{p['added_seconds']:.1f} s, {p['overhead_vs_remaining']:.1%} of the work left")
elif sys.argv[2] == "dispatch.json":
    s = r["samples"]
    print(f"{len(s) // 2}/{r['scheduled_rounds']} rounds, slowest dispatch {max(s, default=0):.2f} s "
          f"(limits: P95 5 s, max 10 s), passed: {r['passed']}")
else:
    times = [datetime.fromisoformat(json.loads(line)["observed_at"]) for line in open(run / "metrics.jsonl")]
    gap = max(((b - a).total_seconds() for a, b in zip(times, times[1:])), default=0)
    print(f"{r['cycles']} migrations over {(times[-1] - times[0]).total_seconds() / 3600:.1f} of 24 h, "
          f"passed: {r['passed']}")
    print(f"longest gap between samples: {gap:.0f} s" + ("  <- the PC slept or stalled" if gap > 120 else ""))
if r.get("failure"):
    print("FAILED:", r["failure"][:300])
PY
}

start() {
  select_test "$1"
  boot
  if guest "systemctl is-active -q $UNIT"; then
    [ "$(current_test)" = "$1" ] || { echo "$(current_test) is running; stop it first" >&2; exit 1; }
    echo "already running"
  elif guest "grep -q '\"passed\": true' $RUN/$RESULT 2>/dev/null"; then
    status
    echo "$1 has already passed"
    return
  else
    guest "echo $1 > /root/cp4-s16/current-test"
    # Only the paired tests can resume; anything else starts over.
    if [ "$RESULT" != benchmark.json ]; then
      guest "if [ -e $RUN ]; then n=$RUN-stopped-\$(date +%Y%m%d-%H%M%S); mv $RUN \$n; mv $RUN.log \$n.log; fi"
    fi
    # Code is copied only for a new run, so every sitting measures the same code.
    if ! guest "test -e $RUN/$RESULT"; then
      guest "rm -rf $SOURCE && mkdir -p $SOURCE"
      git -c safe.directory='*' -C "$REPO" ls-files -z -co --exclude-standard -- . ':!docs' ':!lab-results' \
        | (cd "$REPO" && perl -0ne 'chomp; print "$_\0" if -e') \
        | tar -C "$REPO" --null -T - -czf - | guest "tar -xzf - -C $SOURCE"
      guest "find $SOURCE -name '*.py' -o -name '*.sh' | xargs sed -i 's/\r\$//'"
    fi
    # KillMode=mixed: a stop ends the test first, so the lab dying with it
    # is not recorded as a failure.
    guest "mkdir -p \$(dirname $RUN); systemctl reset-failed $UNIT 2>/dev/null; \
      systemd-run -q --unit=$UNIT --property=KillMode=mixed --property=TimeoutStopSec=20 \
      --property=StandardOutput=append:$RUN.log --property=StandardError=append:$RUN.log \
      --working-directory=$SOURCE --setenv=AWS_EC2_METADATA_DISABLED=true \
      --setenv=SPOT_LAB_BACKEND_ID=moto-5.2.4-loopback --setenv=HOME=/root \
      /root/project/.venv-native/bin/python $COMMAND --output $RUN"
    sleep 5
  fi
  # Idle sleep would distort the pair being measured; closing the lid still sleeps.
  powershell.exe -NoProfile -Command "Add-Type -Name P -Namespace W -MemberDefinition '[DllImport(\"kernel32.dll\")] public static extern uint SetThreadExecutionState(uint f);'; [void][W.P]::SetThreadExecutionState([uint32]'0x80000001'); Start-Sleep 86400" </dev/null >/dev/null 2>&1 &
  awake=$!
  trap 'kill $awake 2>/dev/null || true' EXIT
  while guest "systemctl is-active -q $UNIT"; do
    date +%H:%M
    status || true
    sleep 300
  done
  status || true
  guest "tail -3 $RUN.log | cut -c1-400"
}

stop() {
  vm_running || { echo "the VM is already off"; return; }
  select_test "$(current_test)"
  guest "systemctl stop $UNIT 2>/dev/null || true"
  status || true
  guest 'systemctl --no-block poweroff' || true  # the VM may drop the connection first
  for _ in $(seq 1 60); do
    vm_running || { echo "stopped; safe to turn the PC off"; return; }
    sleep 2
  done
  echo "the VM is still shutting down" >&2
  exit 1
}

case "${1:-}" in
  start) start "${2:-}" ;;
  status) if vm_running; then select_test "$(current_test)"; status; else echo "the VM is off"; fi ;;
  stop) stop ;;
  *) echo "usage: $0 start 64mib|cpu|dispatch|soak, or status, or stop" >&2; exit 2 ;;
esac
