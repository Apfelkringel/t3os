#!/usr/bin/env bash
# Writes the t3os ISO to a USB disk and checks every byte. Erases the whole
# disk. It refuses any disk that is not external USB, and it asks before it
# erases. A USB backup disk is also an external USB disk, so read the question.
#   stick/flash.sh disk14     macOS (a whole disk from `diskutil list external`)
#   stick/flash.sh sdb        Linux (a whole disk from `lsblk`)
#   stick/flash.sh sdb 'SanDisk Ultra 28.6G'
#                             no question, but the disk must still be that one.
#                             For an agent, after the user said yes to that disk.
# Raw disk writes need root, and macOS only allows them from a terminal app,
# so run it in Terminal (or similar), not from an agent's background shell.
# Writes progress ("writing: 34% of 4.1 GB", then "checking: ...") and the result
# ("wrote and verified ..." or "failed: ...") to stick/.cache/flash.status so an agent
# can follow it.
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
status=$here/.cache/flash.status
disk=${1:?usage: flash.sh diskN (macOS) or sdX (Linux)}
mkdir -p "$here/.cache"
# The shell keeps the lock until the last writer of flash.status exits.
exec 9>>"$here/.cache/flash.lock"
python3 -I -c '
import fcntl, sys
try:
    fcntl.flock(9, fcntl.LOCK_EX | fcntl.LOCK_NB)
except BlockingIOError:
    sys.exit("Another flash is in progress. See .cache/flash.status.")
'
echo "started $disk $(date +%T)" >"$status"
trap 'echo "failed: line $LINENO, exit $?" >"$status"' ERR
# The file comes first: a closed terminal cannot show the message.
fail() { echo "failed: $*" >"$status"; echo "$*" >&2; exit 1; }
trap 'fail "stopped before it finished"' INT TERM HUP
isos=("$here"/.cache/t3os-*.iso)
[[ -n ${ISO:-} || ${#isos[@]} == 1 ]] || fail "more than one ISO in .cache. Set ISO to the one to write"
iso=${ISO:-${isos[0]}}
[[ -f $iso && -s $iso ]] || fail "no ISO at $iso; run stick/build.sh first"
# A build can replace the ISO while the user reads the question.
exec 3<"$iso"
[[ -n ${ISO:-} || ! -e $here/.cache/building ]] || fail "the last build has not finished. Run stick/build.sh again or set ISO"
image=$(python3 -I -c 'import os; s = os.fstat(0); print(s.st_size, s.st_mtime_ns)' <&3)
read -r size modified <<<"$image"
((size > 0)) || fail "empty ISO at $iso"
# Disk names move when a drive is plugged in again, so compare what the disk is.
expected=${2:-}
confirm() { # <model and size>
  local words answer
  read -r -a words <<<"$1"
  echo "Everything on $disk will be erased: ${words[*]}"
  if [[ -n $expected ]]; then
    [[ ${words[*]} == "$expected" ]] || fail "$disk is '${words[*]}', not '$expected'"
  elif [[ -t 0 ]]; then
    read -r -p "Type erase to continue: " answer || answer= # a closed terminal is not a yes
    [[ $answer == erase ]] || fail "stopped, nothing was written"
  else
    fail "not confirmed. Ask the user, then run: flash.sh $disk '${words[*]}'"
  fi
}
fits() { # <bytes on the disk>
  [[ $1 =~ ^[0-9]+$ ]] || fail "cannot read the size of $disk"
  ((10#$1 >= size)) || fail "$disk is too small for the installer. Use a drive of 8 GB or more. Nothing was written"
}
broken="write or check stopped. See the error above, and try another USB port or another drive"

# Turns dd progress into a percentage here and in the status file. Other lines,
# such as cmp errors, pass through to the terminal.
progress() { # <size of the ISO>
  local phase=writing chunk line text end=
  while IFS= read -r -d $'\r' chunk || [[ -n $chunk ]]; do
    while IFS= read -r line; do
      if [[ $line =~ ^[[:space:]]*([0-9]+)\ bytes ]]; then
        text="$phase: $((BASH_REMATCH[1] * 100 / $1))% of $(($1 / 1000000000)).$(($1 / 100000000 % 10)) GB"
        echo "$text" >"$status"
        printf '\r%s ' "$text" || return 1 # the terminal is closed. This stops dd too
        end=$'\n'
      elif [[ $line == "t3os: checking" ]]; then
        phase=checking
        printf '%s' "$end"
        end=
      elif [[ -n $line && $line != *" records "* ]]; then
        printf '%s%s\n' "$end" "$line"
        end=
      fi
    done <<<"$chunk"
  done
  printf '%s' "$end"
}

# What the disk is, to compare before the write. While somebody types a password, another
# drive can get the same name.
mac_identity() {
  grep -E '(Media Name|Protocol|Device Location|Disk Size|Disk / Partition UUID|Device Tree Path):'
}
linux_identity() {
  lsblk -dno TRAN,TYPE,SERIAL,MODEL,SIZE "/dev/$disk" || return 1
  cat "/sys/block/$disk/diskseq" 2>/dev/null || true # a new number each time a drive is plugged in
}

if [[ $(uname -s) == Darwin ]]; then
  [[ $disk =~ ^disk[0-9]+$ ]] || fail "give a whole disk like disk14"
  info=$(diskutil info "$disk")
  grep -Eq 'Device Location: +External' <<<"$info" || fail "$disk is not external"
  grep -Eq 'Protocol: +USB' <<<"$info" || fail "$disk is not USB"
  before=$(mac_identity <<<"$info")
  diskutil list "$disk"
  fits "$(sed -nE 's/^ *Disk Size:.*\(([0-9]+) Bytes\).*/\1/p' <<<"$info")"
  confirm "$(sed -nE 's/^ *(Device \/ Media Name|Disk Size): *([^(]*).*/\2/p' <<<"$info" | tr '\n' ' ')"
  sudo -v
  diskutil unmountDisk "/dev/$disk"
  after=$(diskutil info "$disk" | mac_identity) || fail "cannot check $disk again"
  [[ $after == "$before" ]] || fail "$disk changed before writing started; nothing was written"
  dev=/dev/$disk
  output=/dev/r$disk
else
  (LC_ALL=C; [[ $disk =~ ^[a-z]+$ ]]) && [[ -b /dev/$disk ]] || fail "give a whole disk like sdb"
  dev=/dev/$disk
  before=$(linux_identity)
  read -r tran kind _ <<<"$before"
  [[ $tran == usb && $kind == disk ]] || fail "$dev is not a USB disk"
  lsblk -o NAME,SIZE,LABEL,MOUNTPOINTS "$dev"
  capacity=$(lsblk -bdno SIZE "$dev") || fail "cannot read the size of $dev"
  fits "$capacity"
  model=$(lsblk -dno MODEL,SIZE "$dev") || fail "cannot identify $dev"
  confirm "$model"
  # sudo-rs, the sudo of Ubuntu 26.04, wants a terminal for -v even without a password.
  sudo -n true 2>/dev/null || sudo -v

  # Inspect the entire tree before unmounting anything. Refuse swap,
  # multiple mounts, and holders such as active LVM or encrypted volumes.
  mounts=()
  tree=$(lsblk -lnpo NAME,TYPE,MOUNTPOINTS "$dev")
  [[ -n $tree ]] || fail "cannot inspect $dev"
  while read -r part type mount; do
    [[ $type == disk || $type == part ]] || fail "$dev is in use ($part)"
    case "$mount" in
      "") ;;
      /media/*|/run/media/*|/mnt/*|/mnt) mounts+=("$part") ;;
      /*) fail "refusing to erase $dev with $part mounted at $mount" ;;
      *) fail "$part is in use ($mount)" ;;
    esac
  done <<<"$tree"
  for part in "${mounts[@]}"; do
    sudo umount "$part" || fail "cannot unmount $part"
  done
  # Check again after sudo and unmounts, including whole-disk filesystems.
  check=$(lsblk -lnpo NAME,TYPE,MOUNTPOINTS "$dev")
  [[ -n $check ]] || fail "cannot verify $dev"
  while read -r part type mount; do
    [[ ( $type == disk || $type == part ) && -z $mount ]] || fail "$dev is still in use"
  done <<<"$check"
  after=$(linux_identity) || fail "cannot check $dev again"
  [[ $after == "$before" ]] || fail "$dev changed before writing started; nothing was written"
  output=$dev
fi

# One sudo for both passes. A slow drive outlasts the password cache.
writer=$(cat <<'PYTHON'
import os, subprocess, sys
dev, output, size, modified = sys.argv[1:]
linux = dev == output
os.environ["LC_ALL"] = "C"  # progress reads English

def check_image():
    image = os.fstat(0)
    if (image.st_size, image.st_mtime_ns) != (int(size), int(modified)):
        sys.exit("The ISO changed. Build it again.")

check_image()
os.lseek(0, 0, os.SEEK_SET)
# O_EXCL refuses a disk mounted even in another namespace on Linux.
fd = os.open(output, os.O_WRONLY | (os.O_EXCL if linux else 0))
dd = ["dd" if linux else "/bin/dd", "bs=4M" if linux else "bs=4m", "status=progress"]
subprocess.run(dd + (["oflag=direct", "conv=fsync"] if linux else []), stdout=fd, check=True)
if os.lseek(0, 0, os.SEEK_CUR) != int(size):
    sys.exit("The write did not read the entire ISO")
check_image()
if linux:
    # Ubuntu 26.04 can ignore oflag=direct. Drop the cached copy before comparing.
    subprocess.run(["blockdev", "--flushbufs", dev], check=True)
else:
    os.close(fd)
    os.sync()
print("t3os: checking", flush=True)
os.lseek(0, 0, os.SEEK_SET)
# cmp shows no progress, so a second dd feeds it.
feed = subprocess.Popen(dd, stdout=subprocess.PIPE)
same = subprocess.run(["cmp", "-n", size, "-", dev], stdin=feed.stdout).returncode == 0
feed.stdout.close()
if feed.wait() or not same:
    sys.exit(1)
check_image()
PYTHON
)
sudo python3 -I -c "$writer" "$dev" "$output" "$size" "$modified" <&3 2>&1 | progress "$size" || fail "$broken"
if [[ $output != "$dev" ]]; then
  diskutil eject "$dev" || true
else
  sudo eject "/dev/$disk" 2>/dev/null || true
fi
echo "wrote and verified $iso on $disk" | tee "$status"
