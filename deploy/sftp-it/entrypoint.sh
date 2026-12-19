#!/bin/sh
# Same contract as atmoz/sftp for one user:  <user>::<uid>:<gid>:<dir>
# Public keys are read from /home/<user>/.ssh/keys/*.pub; /etc/ssh/sshd_config is supplied by the caller.
set -eu
IFS=: read -r user _pass uid gid dir <<SPEC
$1
SPEC
addgroup -g "$gid" "$user"
adduser -D -H -h "/home/$user" -u "$uid" -G "$user" -s /sbin/nologin "$user"
sed -i "s/^$user:!/$user:*/" /etc/shadow   # key-only account, not locked (sshd refuses a locked one)
mkdir -p "/home/$user/.ssh" "/home/$user/$dir"
chown root:root "/home/$user" && chmod 755 "/home/$user"   # ChrootDirectory must be root-owned
cat "/home/$user/.ssh/keys/"*.pub > "/home/$user/.ssh/authorized_keys"
chmod 644 "/home/$user/.ssh/authorized_keys"
chown "$uid:$gid" "/home/$user/$dir"
[ -f /etc/ssh/ssh_host_ed25519_key ] || ssh-keygen -q -t ed25519 -N '' -f /etc/ssh/ssh_host_ed25519_key
exec /usr/sbin/sshd -D -e -f /etc/ssh/sshd_config
