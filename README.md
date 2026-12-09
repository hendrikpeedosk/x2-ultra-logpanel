# x2-ultra-logpanel

**Roco logs**: a small live log web panel for the **AgiBot X2 Ultra** humanoid robot.

It shows all logs from the robot's development computer in your browser, live: the system journal, ROS 2 logs, AgiBot (`~/.aima`) logs, `/var/log` and any folder you add. You can search them (text or regex), filter by level, show or hide each source, pause the stream and download what you see.

- One Python file, no installation (Python 3.7+, standard library only)
- Runs as the normal user, no `sudo` needed (the X2 sandbox doesn't allow it)
- Read-only: it never changes anything on the robot
- Low CPU and disk priority, limits on lines/second, files, folders and browser tabs
- Password protected

## Quick start

1. Connect your laptop to the robot's SDK Ethernet port and set your laptop to IP `10.0.1.2`, mask `255.255.255.0`.
2. Copy the file to the robot:
   ```
   ssh agi@10.0.1.41 "mkdir -p ~/roco"
   scp logpanel.py agi@10.0.1.41:~/roco/
   ```
3. Start it on the robot:
   ```
   ssh agi@10.0.1.41
   python3 ~/roco/logpanel.py
   ```
4. Open **http://10.0.1.41:8090/?token=x2ultra** in your browser.
5. Stop it with Ctrl+C.

To keep it running after you close SSH:
```
nohup python3 ~/roco/logpanel.py > ~/roco/panel.out 2>&1 &
pkill -f roco/logpanel.py      # to stop it
```

## Password

The default password is `x2ultra`. **Change it** in the `PASSWORD` setting at the top of `logpanel.py`, or start the panel with `--token yourpassword`.

## Options

| Option | What it does |
|---|---|
| `--add "/folder/**/*.log"` | also show these log files (repeatable) |
| `--port 8091` | use another port (default 8090) |
| `--token secret` | password for the page |
| `--no-journal` | don't show the systemd journal |
| `--max-rate 2000` | max lines per second |

Run `python3 logpanel.py --help` for all options.

## Missing logs?

Find where logs are written, then add that folder:
```
find / -xdev -name "*.log" -mmin -30 2>/dev/null | head -30
python3 ~/roco/logpanel.py --add "/that/folder/**/*.log"
```
If the journal only shows your own messages, the user needs to be in the `systemd-journal` group (ask AgiBot support).

> SSH username and password for the robot come from AgiBot technical support. Start the panel for the first time while the robot is sitting or on its stand.
