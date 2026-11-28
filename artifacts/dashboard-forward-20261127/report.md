# Dashboard local forwarding — 2026-11-27

- Robot: `192.168.137.169`
- Remote Dashboard: `127.0.0.1:8080`, PID 19628
- Local URL: `http://127.0.0.1:8080`
- Local SSH tunnel PID at creation: 36480
- Verification: `/` returned HTTP 200 and `/api/health` returned `status=ok`

The tunnel binds only to local loopback and uses SSH keepalives. To stop it on
this workstation, terminate PID 36480 after verifying it is the `ssh.exe` process
whose command line contains `127.0.0.1:8080:127.0.0.1:8080`.

The robot Dashboard startup script now allows a configurable health-check window
with a 60-second default. The previous remote script is preserved at:

`/userdata/developer/dashboard/scripts/run.sh.before-startup-timeout-20261127`

## Post-reboot recovery

After the physical reboot, the robot returned with approximately 2.5 GiB
available memory. Dashboard restarted as PID 5195 and a verified local SSH
forward is running as PID 32644. The local page returned HTTP 200 and
`/api/health` returned `status=ok`. The audio timing source was also available;
all 10 events in the verification snapshot had valid capture timing.
