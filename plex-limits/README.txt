Web page

Open http://your-server:8680 (or click WebUI on the container in Unraid). It lists every Tautulli user with today's minutes and what they are watching, and refreshes itself every 10 seconds. Changes save as you make them and apply right away, no restart needed.

Limits: turns all limits of that user on or off, including allowed hours. The numbers are kept while it is off.
Daily minutes: the limit per day.
Weekend minutes: a different limit for Saturday and Sunday. Leave it empty to use the daily limit.

Set WEB_PASSWORD in the container settings, or anyone on your network can change the limits. The page is plain HTTP, so put it behind your own HTTPS proxy if you open it from outside.

The page edits config.yml and keeps your comments. allowed_hours and the messages can only be changed in the file itself.

Already running an older version? Unraid does not add new settings to an existing container. Edit the container and add a Port (container port 8080, host port 8680) and three Variables (keys TAUTULLI_URL, TAUTULLI_APIKEY and WEB_PASSWORD), and in the advanced view set WebUI to http://[IP]:[PORT:8080]/

How it works (only used on Unraid that has Tautulli and Plex with Plex Pass)

Every 15 seconds it calls get_activity. For each user it adds time to a local SQLite ledger while they’re playing or buffering. Paused time doesn’t count, and two simultaneous streams count once.
Each poll (every 5 minutes for users without limits) it also checks that user’s Tautulli history for today, so a restart or downtime can’t lose watch time. One side effect: after two overlapping streams end, the history total counts both, so time can jump ahead of the ledger.
Once a user is over their daily limit, or outside their allowed hours, it calls terminate_session with a message the player displays. If they hit play again, the new stream is killed on the next poll, usually within 15 seconds.
The config supports daily_minutes, an optional weekend_minutes, and an optional allowed_hours curfew window. It hot-reloads when you edit the file, and the counter resets at midnight in your configured timezone.

To set it up

Set TAUTULLI_URL (for example http://192.168.1.10:8181) and TAUTULLI_APIKEY (Tautulli: Settings → Web Interface) in the container settings. A tautulli: section in config.yml still works, but the container settings win.
Start the container and set the limits on the web page. config.yml is created if it is missing. To write it yourself, start from config.example.yml.
Run python screentime.py --list-users to see user IDs and which are managed (restricted). Use a user ID, username or friendly name as the key under users:.
Run it with --dry-run first to see what it would stop.
For Docker, which suits your Unraid box, use the included Dockerfile and docker-compose.yml. Mount a config folder (so edits reload) and a data folder.

Caveats

Stopping streams through Tautulli needs Plex Pass on the server, as far as I know.
Enforcement lives entirely in this script, so if it or Tautulli is down, nothing is stopped. Precision is the poll interval.
It only covers streaming. Downloads or sync, or a kid switching to an unlimited profile on the same device, aren’t covered.
If you want a harder lock, the next step would be removing the user’s library access through the Plex API once the limit is hit. I left that out because it’s more invasive.

Check that --list-users shows your managed users the way you expect, Tautulli labels them on your setup. Today’s minutes are on the web page. --usage and the container log show them too.
