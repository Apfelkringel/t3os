#!/bin/bash
# Sourced by t3os-firstboot. Only allocate from the volume group that holds /.
# Leave other disks alone, even when the user chose ERASE. Another disk can have an
# ubuntu-vg of its own, from an older Ubuntu or t3os. The installer then calls the
# new group ubuntu-vg-1.
storage_layout() {
  local root
  root=$(findmnt -nro SOURCE /)
  [[ -n $root ]] || return 1
  vg=$(lvs --noheadings -o vg_name "$root" | tr -d ' ')
  [[ $vg =~ ^[[:alnum:]_+.][[:alnum:]_+.-]*$ ]] || return 1
  # A failed lookup of a single volume looks just like a missing volume.
  volumes=$(lvs --noheadings -o lv_name "$vg" | awk 'NF { printf "%s ", $1 }')
  [[ -n $volumes ]]
}
has_volume() { [[ " $volumes " == *" $1 "* ]]; }

vg_gib() {
  vgs --noheadings --nosuffix --units b -o "$1" "$vg" | awk '{print int($1 / 1073741824)}'
}
root_gib() { df -B1 --output=size / | awk 'END {print int($1 / 1073741824)}'; }

make_swap() {
  local ram disk size root bytes type=
  ram=$(awk '/^MemTotal/ { print int($2 / 1048576 + 0.99) }' /proc/meminfo)
  disk=$(vg_gib vg_size)
  size=$((ram > 32 ? ram : 32))
  # On a small disk, /home needs the space more. The doctor has the same rule.
  ((size <= disk / 8)) || size=$((disk / 8))
  # The installer gives half of a small disk to /, and up to 100 GiB of a larger one. t3os uses
  # less than 20. So swap goes there as a file if that leaves 40 GiB, and /home gets its space.
  root=$(root_gib)
  if ((size < 32 && root - size >= 40)) && ! has_volume swap; then
    swap=/swap.img
    if [[ -e $swap ]]; then
      type=$(wipefs --no-act --noheadings --output TYPE "$swap")
    fi
    if [[ $type == swap ]]; then
      bytes=$(stat -c %s "$swap")
      [[ $bytes =~ ^[1-9][0-9]*$ ]] || return 1
      in_root=$(((bytes + 1073741823) / 1073741824))
    else
      [[ -z $type ]] || return 1
      in_root=$size
      fallocate -l "${size}g" $swap
      chmod 600 $swap
      mkswap -L swap $swap
    fi
    return
  fi
  swap=/dev/$vg/swap
  has_volume swap || lvcreate -y -n swap -L "${size}g" "$vg"
  type=$(wipefs --no-act --noheadings --output TYPE "$swap")
  [[ -z $type || $type == swap ]] || return 1
  [[ $type == swap ]] || mkswap -L swap "$swap"
}

# On a retry the LV can already exist, even if the next mkfs or mount failed.
make_data_volumes() {
  local size free
  has_volume home && return 0
  free=$(vg_gib vg_free)
  # T3 Code's data gets a quarter of the space, 32 to 128 GiB, so a full /home
  # cannot stop its database. A small disk has one volume.
  # What a swap file saves in the volume group is for /home, so it does not count here.
  if ((free - ${in_root:-0} >= 64)) && ! has_volume t3; then
    size=$((free / 4))
    ((size >= 32)) || size=32
    ((size <= 128)) || size=128
    lvcreate -y -n t3 -L "${size}g" "$vg"
    volumes+=" t3"
  fi
  lvcreate -y -n home -l 100%FREE "$vg"
}

storage_entry() {
  local source=$1 target=$2 type=$3 opts=$4 present
  present=$(awk -v source="$source" -v target="$target" -v type="$type" '
    !NF || $1 ~ /^#/ { next }
    NF < 4 || $4 ~ /^#/ { exit 1 }
    (type == "swap" ? $1 == source : $2 == target) {
      if (seen++ || $1 != source || $2 != target || $3 != type) exit 1
      if (type == "none" && $4 !~ /(^|,)bind(,|$)/) exit 1
      print "yes"
    }' /etc/fstab) || {
    echo "t3os: check /etc/fstab before mounting $source at $target" >&2
    return 1
  }
  [[ -n $present ]] || printf '\n%s %s %s %s 0 0\n' "$source" "$target" "$type" "$opts" >>/etc/fstab
}

check_mount() {
  local source=$1 target=$2 actual
  if [[ -d $source ]]; then
    actual=$target # A bind mount exposes the same directory.
  else
    actual=$(findmnt -nro SOURCE --mountpoint "$target") || actual=
  fi
  if ! mountpoint -q "$target" || [[ ! $source -ef $actual ]]; then
    echo "t3os: expected $source at $target" >&2
    return 1
  fi
}

# nofail keeps SSH available for repairs. Order the mounts before the
# lingering user manager, which starts T3 Code without waiting for a login.
mount_storage() {
  local source=$1 target=$2 type=$3 opts=$4
  # An unmounted directory belongs to root. A missing mount must not
  # silently start a second database.
  [[ -d $target ]] || mkdir -m 700 "$target"
  if mountpoint -q "$target"; then check_mount "$source" "$target" || return 1; fi
  storage_entry "$source" "$target" "$type" "$opts,nofail,x-systemd.before=user@$uid.service" || return 1
  mountpoint -q "$target" || mount "$target" || return 1
  check_mount "$source" "$target"
}

# On a later boot, nofail in fstab can leave the recovery copy of /home visible.
check_storage() {
  local vg volumes d
  storage_layout
  check_mount "/dev/$vg/home" /home
  if has_volume t3 || [[ -e ${state:?}/t3.formatted ]]; then
    check_mount "/dev/$vg/t3" /var/lib/t3
    for d in userdata runtime; do
      check_mount "/var/lib/t3/$d" "/home/${user:?}/.t3/$d"
    done
  fi
}

make_xfs() {
  local dev=/dev/$vg/$1 stamp=${state:?}/$1.formatted type
  type=$(wipefs --no-act --noheadings --output TYPE "$dev")
  if mountpoint -q "$2"; then
    check_mount "$dev" "$2"
    [[ $type == xfs ]] || return 1
  elif [[ $type == xfs ]]; then
    [[ ! -e $stamp ]] || return 0
    # mkfs can leave a signature before it finishes. Check without writing.
    xfs_repair -n "$dev"
  elif [[ -z $type && ! -e $stamp ]]; then
    mkfs.xfs -m reflink=1 -L "$1" "$dev"
  else
    echo "t3os: unexpected file system on $dev, refusing to format" >&2
    return 1
  fi
  sync
  touch "$stamp"
}

copy_home() (
  tmp=$(mktemp -d)
  trap 'rmdir "$tmp"' EXIT
  mount "/dev/$vg/home" "$tmp"
  trap 'umount "$tmp" && rmdir "$tmp"' EXIT
  # rsync publishes complete files by rename. A retry leaves newer files alone.
  rsync -aHAX --ignore-existing /home/. "$tmp/"
  umount "$tmp"
  trap - EXIT
  rmdir "$tmp"
)

storage() {
  local vg volumes home=/home/${user:?} d uid swap in_root
  storage_layout
  uid=$(id -u "$user")
  make_swap
  make_data_volumes
  storage_entry "$swap" none swap sw

  # /home is one XFS volume with no mounts between repos, worktrees and package
  # caches, because hard links do not work across mounts. The copy that stays
  # on the root volume keeps SSH working if this mount fails.
  make_xfs home /home
  if ! mountpoint -q /home; then
    copy_home
  fi
  mount_storage "/dev/$vg/home" /home xfs noatime

  # T3 Code makes its update backups with reflinks, so the database and the
  # backups (runtime/db-backup) share this volume.
  if has_volume t3; then
    make_xfs t3 /var/lib/t3
    mount_storage "/dev/$vg/t3" /var/lib/t3 xfs noatime
    install -d -m 700 -o "$user" -g "$user" "$home/.t3"
    for d in userdata runtime; do
      # Never hide data. Only an empty folder can be from an interrupted setup.
      mountpoint -q "$home/.t3/$d" || [[ ! -e $home/.t3/$d ]] || rmdir "$home/.t3/$d"
      install -d -m 700 -o "$user" -g "$user" "/var/lib/t3/$d"
      mount_storage "/var/lib/t3/$d" "$home/.t3/$d" none bind,x-systemd.requires=/var/lib/t3
    done
  fi
  systemctl daemon-reload
  swapon -a
}
