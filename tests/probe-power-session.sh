#!/bin/sh
# Run inside the QEMU Plasma session, as the live desktop user; read-only.
set -u
printf 'Kernel: '; uname -r
if [ -r /proc/config.gz ]; then zcat /proc/config.gz | grep -E '^CONFIG_USER_NS=|^# CONFIG_USER_NS' || :; fi
for config in /boot/config-"$(uname -r)" /lib/modules/"$(uname -r)"/build/.config; do
  if [ -r "$config" ]; then grep -E '^CONFIG_USER_NS=|^# CONFIG_USER_NS' "$config" || :; fi
done
systemctl show upower.service -p ActiveState -p Result -p ExecMainStatus
systemctl cat upower.service
loginctl show-session "${XDG_SESSION_ID:-self}" -p Active -p Remote -p Type -p Class -p State 2>&1 || :
for method in CanPowerOff CanReboot; do
  echo "org.freedesktop.login1.Manager.$method:"
  busctl call org.freedesktop.login1 /org/freedesktop/login1 org.freedesktop.login1.Manager "$method" 2>&1 || :
done
for action in org.freedesktop.login1.power-off org.freedesktop.login1.reboot; do
  echo "polkit $action (process $$):"
  pkcheck --action-id "$action" --process "$$"; echo "pkcheck status: $?"
done
