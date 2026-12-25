#!/bin/sh
# guest.sh — runs INSIDE the emulated device during `make test-boot`.
#
# scripts/test-boot.py injects this file and one systemd unit into a scratch
# COPY of the image. It must never be part of an image that ships.
#
# It only records facts; scripts/boottest/judge.py decides what is a fault.
# Each probe writes report-<n>/<name> (output) and report-<n>/<name>.rc.

D=/zion-boottest
# Written by the harness: MAX_WAIT, SETTLE, ACTIONS, BOOT, and OPERATOR_WAIT if not 240 s,
# CPU_LINES=1, TRACE
. "$D/plan"

n=1
while [ -e "$D/report-$n" ]; do n=$((n + 1)); done
O="$D/report-$n"
mkdir -p "$O"

p() { # p <name> <command...>
    _name=$1; shift
    timeout "${PT:-60}" "$@" > "$O/$_name" 2>&1 < /dev/null
    echo $? > "$O/$_name.rc"
}
psh() { _n=$1; p "$_n" sh -c "$2"; }   # probe given as a shell snippet
up() { cut -d. -f1 /proc/uptime; }

DAEMONS="alarms backup faults hardware logmanager monitord networkd ota telemetry"
UNITS="instr-istate.service"
for d in $DAEMONS; do UNITS="$UNITS instr-$d.service"; done
UNITS="$UNITS webconfigd.service zion-ota-agent.service zion-apud.service chronyd.service"
export DAEMONS UNITS
PROPS=Id,LoadState,ActiveState,SubState,Result,NRestarts,ExecMainStatus

# --- wait for the boot to finish, then let the services settle ---------------
while :; do
    state=$(systemctl is-system-running 2>/dev/null)
    case "$state" in initializing|starting|"") ;; *) break ;; esac
    [ "$(up)" -ge "$MAX_WAIT" ] && break
    sleep 1
done
echo "$state $(up)" > "$O/boot_end"
p units_before systemctl show -p $PROPS $UNITS
sleep "$SETTLE"
# The health verdict may lag behind the services: wait for it, but not for ever.
t0=$(up)
until head -1 /run/zion/health 2>/dev/null | grep -q '^PASS' || [ $(($(up) - t0)) -ge 60 ]; do sleep 2; done
echo "$(($(up) - t0)) $(up)" > "$O/health_wait"

# --- system and services -----------------------------------------------------
p state systemctl is-system-running
p failed systemctl list-units --failed --no-legend --plain
p jobs systemctl list-jobs --no-legend
p units systemctl show -p $PROPS $UNITS
p unit_files systemctl list-unit-files --no-legend
p analyze systemd-analyze time
p blame systemd-analyze blame --no-pager
p critical_chain systemd-analyze critical-chain --no-pager
psh health 'cat /run/zion/health && echo "age=$(( $(date +%s) - $(stat -c %Y /run/zion/health) ))"'
p spokes istate_ctrl spokes
p os_release cat /etc/os-release
p cmdline cat /proc/cmdline

# --- disks and persistent data -----------------------------------------------
p mounts findmnt -rno TARGET,SOURCE,FSTYPE,OPTIONS
p lsblk lsblk -b -P -o NAME,TYPE,PTTYPE,PARTN,PARTLABEL,LABEL,FSTYPE,START,SIZE,MOUNTPOINT
p df df -B1 --output=target,size,avail / /home
psh perms 'stat -c "%n|%U|%G|%a|%F" /pst /pst/system /pst/factory /pst/state /pst/state/* \
    /pst/backup /pst/webconfig /pst/ssh /pst/machine-id /run/instrumentation /run/instrumentation/* /run/zion-net'
psh pst_files 'find /pst -xdev -type f -exec stat -c "%n|%U|%G|%a|%F" {} +'
psh groups 'for u in instr-istate $(for d in $DAEMONS; do echo instr-$d; done) webconfig; do echo "$u: $(id -nG $u)"; done'
psh machine_id 'cat /etc/machine-id; cat /pst/machine-id'
psh host_keys 'sha256sum /pst/ssh/*.pub'

# --- network -----------------------------------------------------------------
# ss is not in every image, so sockets and their owners are read from /proc.
for f in tcp tcp6 udp udp6; do cp /proc/net/$f "$O/net_$f"; done
# The owner is the systemd unit of the process, from its cgroup.
psh sockets 'ls -l /proc/[0-9]*/fd 2>/dev/null | awk "
    /^\/proc\// { split(\$0, a, \"/\"); f = \"/proc/\" a[3] \"/cgroup\"; unit = \"?\"
                 while ((getline l < f) > 0) { n = split(l, c, \"/\"); if (c[n] != \"\") unit = c[n] }; close(f) }
    match(\$0, /socket:\[[0-9]+\]/) { print substr(\$0, RSTART + 8, RLENGTH - 9), unit }"'
# Harmless extras on this scratch device, removed again at once.
cat > "$O/nft_input" <<'NFT'
table inet zion_boottest {
    chain input { type filter hook input priority 0; policy accept;
        ct state established,related accept
        tcp dport 9 reject with tcp reset
    }
    chain post { type nat hook postrouting priority 100; masquerade; }
}
NFT
psh nft "nft -f $O/nft_input && nft list ruleset && nft delete table inet zion_boottest"
psh wireguard 'ip link add zbt0 type wireguard && ip -br link show zbt0 && ip link del zbt0'
psh bond 'ip link add zbt1 type bond mode active-backup && ip -br link show zbt1 && ip link del zbt1'
psh vlan 'nic=$(ls -d /sys/class/net/*/device | head -1 | cut -d/ -f5)
    ip link add link $nic name zbt3 type vlan id 77 && ip -br link show zbt3 && ip link del zbt3'

# --- time, access, contents --------------------------------------------------
p timesyncd systemctl show -p LoadState,ActiveState systemd-timesyncd.service
p chronyd systemctl is-active chronyd.service
p chronyc chronyc -n tracking
psh chrony_conf 'grep -rhs "^sourcedir" /etc/chrony.conf /etc/chrony'
psh sshd_conf 'grep -ihs "^ *Include\|^ *AuthorizedKeysCommand" /etc/ssh/sshd_config /etc/ssh/sshd_config.d/*.conf'
# Only whether an account can be used, never the hash.
psh passwords 'awk -F: "{ s = (\$2 ~ /^[!*]/) ? \"locked\" : (\$2 == \"\" ? \"empty\" : \"set\"); print \$1, s }" /etc/shadow'
psh setup_code 'stat -c "%U|%G|%a" /pst/webconfig/setup-code && cat /pst/webconfig/setup-code'
psh debug_tools 'for t in gdbserver perf valgrind trace-cmd; do command -v $t; done; ls -d /usr/lib/*/ptest 2>/dev/null | head -5; true'

# --- the operator's part -------------------------------------------------------
# The harness now uses the web interface from outside (client.py). It answers
# "done <token>" on port 7777 of the emulated gateway when it is finished.
name0=$(cat /proc/sys/kernel/hostname)
if [ -n "${CPU_LINES:-}" ]; then
    # test-update: is the device slow, or does the emulator stop its CPUs? To the console,
    # because the harness needs it at once and after a power cut. No new process per line.
    bash -c 'n=$(grep -c "^cpu[0-9]" /proc/stat); exec 3<> <(:)
        while :; do
            read -r _ a b c d e f g h _ < /proc/stat; read -r up _ < /proc/uptime
            echo "ZION-CPU $up $n $a $b $c $d $e $f $g $h end" > /dev/console
            read -rt 2 -u 3
        done' 2>/dev/null &
    cpu_lines=$!
fi
if [ "${TRACE:-0}" != 0 ]; then
    # test-update --trace: who uses the CPUs, and what the threads of the update chain
    # wait for. In memory until the end, so that the trace does not wait for the card itself.
    # Every 20 s (TRACE=2, light, does nothing else, to see what the full trace costs):
    #   "C <uptime> cpu<n> <the counters of /proc/stat>"
    #   "A <uptime> <pid> <name> <user> <system> <the same of ended children>", 10 ms units
    # Every 2 s, in the light trace every 20 s:
    #   the kernel's own list of blocked tasks with their stacks (sysrq w, cheap and exact)
    #   "T <uptime> <pid>/task/<tid> <ns running> <ns waiting for a CPU> <times run>"
    # The T numbers only grow, so nothing between two samples is lost.
    pids=$(grep -lsE '/(webconfigd|instr-istate|instr-ota|zion-ota-agent|swupdate)\.service' /proc/[0-9]*/cgroup | cut -d/ -f3)
    files=$(for i in $pids; do echo "/proc/$i/task/[0-9]*/schedstat"; done)
    for i in $pids; do echo "P $i $(cat /proc/$i/comm)"; done > /run/zion-boottest-trace
    for u in instr-istate instr-ota zion-ota-agent webconfigd swupdate; do
        echo "U $u $(systemctl show -p Nice,CPUWeight,CPUQuotaPerSecUSec $u.service | tr '\n' ' ')" \
            "cpu.stat: $(tr '\n' ' ' < /sys/fs/cgroup/system.slice/$u.service/cpu.stat)"
    done >> /run/zion-boottest-trace 2>&1
    echo "U controllers: $(cat /sys/fs/cgroup/cgroup.controllers)" >> /run/zion-boottest-trace
    dmesg -n 1      # not to the slow serial console
    cat /dev/kmsg > /run/zion-boottest-kmsg 2>/dev/null &
    [ "$TRACE" = 1 ] && every=2 || every=20
    last=-20
    while :; do
        up0=$(cut -d" " -f1 /proc/uptime)
        if [ $((${up0%.*} - last)) -ge 20 ]; then
            last=${up0%.*}
            awk -v t="$up0" '/^cpu/ { print "C", t, $0 }' /proc/stat
            # grep, because awk stops at the first process that has just ended
            grep -hs . /proc/[0-9]*/stat | awk -v t="$up0" '{ n = $0; sub(/^[0-9]+ \(/, "", n); sub(/\)[^)]*$/, "", n); gsub(/ /, "_", n)
                p = $1; sub(/^.*\) /, ""); print "A", t, p, n, $12, $13, $14, $15 }'
            for i in $(grep -lsE '/(instr-monitord|zion-healthcheck|fancontrol)\.service' /proc/[0-9]*/cgroup | cut -d/ -f3); do
                echo "K $up0 $i $(tr '\0' ' ' < /proc/$i/cmdline)"
            done
        fi
        [ "$TRACE" = 1 ] && echo w > /proc/sysrq-trigger
        grep -s . $files | awk -v t="$up0" '{ f = substr($1, 7); n = f; sub("/schedstat:.*$", "", f); sub("^.*:", "", n); print "T", t, f, n, $2, $3 }'
        sleep $every
    done >> /run/zion-boottest-trace 2>/dev/null &
    trace=$!
    # The update restarts the device: save the trace then too.
    trap 'cat /run/zion-boottest-trace /run/zion-boottest-kmsg > "$O/trace"; sync; exit 0' TERM
fi
echo > /dev/console
echo "ZION-BOOT-TEST ready=$n" > /dev/console
t=0
until [ "$(timeout 5 bash -c 'read -r l < /dev/tcp/10.0.2.2/7777; echo "$l"' 2>/dev/null)" = "done $BOOT" ] || [ $t -ge "${OPERATOR_WAIT:-240}" ]; do
    sleep 2; t=$((t + 2))
done
echo $t > "$O/operator_wait"
[ -z "${cpu_lines:-}" ] || kill $cpu_lines
[ -z "${trace:-}" ] || { kill $trace; cat /run/zion-boottest-trace /run/zion-boottest-kmsg > "$O/trace"; }
p setup_code_after ls /pst/webconfig/setup-code

for action in $ACTIONS; do
    case "$action" in
    admin)
        # The operator changed the host name: give the device time to apply it.
        t=0
        while [ "$(cat /proc/sys/kernel/hostname)" = "$name0" ] && [ $t -lt 30 ]; do sleep 1; t=$((t + 1)); done
        ;;
    arm-slot-b)
        # An update without swupdate: the layer's own install scripts around the
        # root filesystem the harness already put into partition 3. pre-install.sh
        # wipes the start of it, so that is put back, in place of writing it all.
        PT=240; psh arm_slot_b "set -e
            slot=\$(findmnt -no SOURCE /); slot=\${slot%2}3
            dd if=\$slot of=$D/start bs=1M count=1 status=none
            bash $D/pre-install.sh preinst
            dd if=$D/start of=\$slot bs=1M count=1 conv=notrunc,fsync status=none
            to=/boot; [ ! -e /run/swupdate-boot ] || to=\$(readlink -f /run/swupdate-boot)
            [ \$to = /boot ] || cp /boot/Image /boot/system.dtb \$to/
            bash $D/post-install.sh postinst"
        PT=60
        ;;
    await-confirm)
        t=0
        while [ $t -lt 150 ] && ! grep -q '^confirmed=true' /boot/boot_state 2>/dev/null; do
            sleep 3; t=$((t + 3))
        done
        ;;
    esac
done
p hostname hostname
psh boot_state 'cat /boot/boot_state; ls /boot'
p units_after systemctl show -p $PROPS $UNITS

# --- commands of the production test cases (automated_test_and_validation_agent) ---
# Read-only. cmd_<i>.cmd holds the line as the case writes it, cmd_<i> what it printed.
# sshd -T wants the directory that sshd.socket makes; SSH is off, so lend it one.
rundir=; [ -d /run/sshd ] || { mkdir /run/sshd && rundir=/run/sshd; }
i=0
while IFS= read -r line; do
    i=$((i + 1))
    echo "$line" > "$O/cmd_$i.cmd"
    timeout 20 sh -c "$line" > "$O/cmd_$i" 2> "$O/cmd_$i.err" < /dev/null
    echo $? > "$O/cmd_$i.rc"
done <<'CASES'
sshd -T | grep -i permitrootlogin
sshd -T | grep -i maxauthtries
stat -c %a:%U:%G /var/log/instrumentation
istate_ctrl status --json
network_ctrl status --json
monitor_ctrl status --json
hardware_ctrl list-devices --json
fault_ctrl stats --json
alarm_ctrl list --json
log_ctrl sources --json
telemetry_ctrl list-metrics --json
ota_ctrl status --json
backup_ctrl list --json
systemctl show -p RestartUSec --value zion-apud.service
systemctl show -p WatchdogUSec --value zion-apud.service
zion-apuctl --raw version
test -e /dev/rpmsg_ctrl0
test -e /sys/class/remoteproc/remoteproc0/state
test -e /dev/disk/by-partlabel/boot
test -e /dev/disk/by-partlabel/rootfs-a
test -e /dev/disk/by-partlabel/rootfs-b
test -e /dev/disk/by-partlabel/home
CASES
[ -z "$rundir" ] || rmdir "$rundir"

# What logmanager must have stored by now: it reads every 2 s.
p journal_warnings journalctl -b -q --no-pager -o short --priority=warning
sleep 10
p stored_warnings tail -c 1000000 /pst/state/logs/journal-system.log

# Last, so that it covers everything above.
PT=90
p journal journalctl -b --no-pager -o json \
    --output-fields=MESSAGE,PRIORITY,SYSLOG_IDENTIFIER,_SYSTEMD_UNIT,UNIT

echo ok > "$O/complete"
sync
printf '\nZION-BOOT-TEST report=%s root=%s\n' "$n" "$(findmnt -no SOURCE /)" > /dev/console
systemctl poweroff
